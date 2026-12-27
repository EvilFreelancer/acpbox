"""FastAPI app: one ACP process per uvicorn worker (lifespan), OpenAI-compatible routes."""

import asyncio
import inspect
import logging
import os
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncGenerator

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from acpbox.acp_stdio import AcpRunner, AcpStdioError
from acpbox.agents import create_adapter
from acpbox.config import Config
from acpbox.request_logger import HTTP_BODY_LIMIT, RequestLogger, current_request_id
from acpbox.routes import agent_config, chat, models, responses

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

_BODYLESS_METHODS = frozenset({"GET", "HEAD", "DELETE", "OPTIONS"})
_HEADER_CAPTURE_LIMIT = 16 * 1024


def _decode_asgi_headers(raw_headers: Sequence[tuple[bytes, bytes]]) -> tuple[dict[str, str], bool]:
    """Capture a bounded prefix of whole header pairs without altering the wire headers."""
    headers: dict[str, list[str]] = {}
    remaining = _HEADER_CAPTURE_LIMIT
    truncated = False
    for raw_name, raw_value in raw_headers:
        remaining -= len(raw_name) + len(raw_value) + 32
        if remaining < 0:
            truncated = True
            break
        name = raw_name.decode("latin-1").lower()
        headers.setdefault(name, []).append(raw_value.decode("latin-1"))
    return {name: ", ".join(values) for name, values in headers.items()}, truncated


def _capture_body(buffer: bytearray, message: dict[str, Any]) -> bool:
    body = message.get("body", b"")
    remaining = HTTP_BODY_LIMIT - len(buffer)
    buffer.extend(memoryview(body)[:remaining])
    return len(body) > remaining


class RequestLoggingMiddleware:
    """Pure ASGI middleware logging raw HTTP requests/responses without buffering streams."""

    def __init__(self, app: Any, *, request_logger: RequestLogger) -> None:
        self.app = app
        self._request_logger = request_logger

    async def __call__(
        self,
        scope: dict[str, Any],
        receive: Callable[[], Awaitable[dict[str, Any]]],
        send: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        request_id = uuid.uuid4().hex
        start_time = time.perf_counter()

        method = str(scope.get("method", ""))
        path = str(scope.get("path", ""))
        req_body = bytearray()
        req_truncated = False
        request_complete = False
        request_logged = False

        try:
            req_headers, req_headers_truncated = _decode_asgi_headers(scope.get("headers") or [])
        except Exception:
            logger.warning("Failed to capture HTTP request headers")
            req_headers, req_headers_truncated = {}, True

        def _emit_request_log() -> None:
            nonlocal request_logged
            if request_logged:
                return
            request_logged = True
            try:
                self._request_logger.log_http_request(
                    request_id=request_id,
                    method=method,
                    path=path,
                    query_string="[REDACTED]" if scope.get("query_string") else "",
                    headers=req_headers,
                    raw_body=bytes(req_body),
                    body_truncated=req_truncated or not request_complete,
                    headers_truncated=req_headers_truncated,
                )
            except Exception:
                logger.warning("Failed to record HTTP request")

        has_body_header = any(
            (k.lower() == "transfer-encoding")
            or (k.lower() == "content-length" and v.strip() not in ("", "0"))
            for k, v in req_headers.items()
        )
        async def receive_wrapper() -> dict[str, Any]:
            nonlocal request_complete, req_truncated
            message = await receive()
            if not request_logged and message.get("type") == "http.request":
                try:
                    req_truncated |= _capture_body(req_body, message)
                except Exception:
                    req_truncated = True
                request_complete = not message.get("more_body", False)
                if request_complete:
                    _emit_request_log()
            return message

        resp_status = 500
        resp_headers: dict[str, str] = {}
        resp_headers_truncated = False
        resp_body = bytearray()
        resp_truncated = False
        response_complete = False

        async def send_wrapper(message: dict[str, Any]) -> None:
            nonlocal resp_status, resp_headers, resp_headers_truncated, resp_truncated, response_complete
            msg_type = message.get("type")
            await send(message)
            if msg_type == "http.response.start":
                _emit_request_log()
                resp_status = message.get("status", 500)
                try:
                    resp_headers, resp_headers_truncated = _decode_asgi_headers(message.get("headers") or [])
                except Exception:
                    resp_headers_truncated = True
            elif msg_type == "http.response.body":
                try:
                    resp_truncated |= _capture_body(resp_body, message)
                except Exception:
                    resp_truncated = True
                response_complete = not message.get("more_body", False)

        token = current_request_id.set(request_id)
        try:
            if method.upper() in _BODYLESS_METHODS and not (has_body_header or req_headers_truncated):
                request_complete = True
                _emit_request_log()
            await self.app(scope, receive_wrapper, send_wrapper)
        finally:
            _emit_request_log()
            try:
                self._request_logger.log_http_response(
                    request_id=request_id,
                    method=method,
                    path=path,
                    status_code=resp_status,
                    headers=resp_headers,
                    raw_body=bytes(resp_body),
                    duration_ms=(time.perf_counter() - start_time) * 1000.0,
                    body_truncated=resp_truncated or not response_complete,
                    headers_truncated=resp_headers_truncated,
                )
            except Exception:
                logger.warning("Failed to record HTTP response")
            finally:
                current_request_id.reset(token)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Start one ACP agent process per worker; stop on shutdown. With 8 workers you get 8 ACP instances."""
    config = app.state.config
    request_logger: RequestLogger | None = getattr(app.state, "request_logger", None)
    try:
        runner = AcpRunner(
            command=config.acp.command,
            env=config.acp.env,
            workspace=config.acp.workspace,
            spawn_cwd=config.acp.spawn_cwd,
            permission_policy=config.acp.permission_policy,
            stderr_mode=config.acp.stderr,
            stderr_pipe_split=config.acp.stderr_pipe_split,
            message_hook=request_logger.log_acp_message if request_logger else None,
        )
        try:
            try:
                await runner.start()
            except AcpStdioError as e:
                logger.error("ACP agent failed to start: %s", e)
                raise
            app.state.runner = runner
            yield
        except BaseException:
            try:
                await runner.stop()
            except Exception:
                logger.exception("ACP agent cleanup failed")
            raise
        else:
            await runner.stop()
    finally:
        app.state.runner = None
        if request_logger is not None:
            try:
                await asyncio.to_thread(request_logger.close)
            except Exception:
                logger.warning("Failed to close request logger")


def create_app(config_path: str | None = None) -> FastAPI:
    """Create FastAPI application and load config from ACPBOX_CONFIG_PATH or config_path."""
    config = Config.load(config_path)
    app = FastAPI(
        title="ACP OpenAI API Gateway",
        description="OpenAI-compatible API that translates to Agent Client Protocol (ACP) over stdio.",
        lifespan=lifespan,
    )
    app.state.config = config
    app.state.agent_adapter = create_adapter(config.acp.command, config.acp.workspace)

    request_logger: RequestLogger | None = None
    if config.gateway.request_log_file:
        try:
            request_logger = RequestLogger(config.gateway.request_log_file, background=True)
        except Exception:
            logger.warning("Failed to initialize optional request logger")
        else:
            app.add_middleware(RequestLoggingMiddleware, request_logger=request_logger)
    app.state.request_logger = request_logger

    @app.exception_handler(HTTPException)
    async def openai_style_http_exception(request: Request, exc: HTTPException):
        """Return OpenAI-style error body: { \"error\": { \"code\", \"message\" } }."""
        detail = exc.detail
        if isinstance(detail, dict) and "message" in detail:
            return JSONResponse(
                status_code=exc.status_code,
                content={"error": detail},
            )
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"code": "api_error", "message": str(detail)}},
        )

    app.include_router(models.router)
    app.include_router(chat.router)
    app.include_router(responses.router_responses)
    app.include_router(responses.router_sessions)
    app.include_router(agent_config.router)

    return app


def _uvicorn_extra_kwargs(config: Config) -> dict[str, Any]:
    """Build optional uvicorn.run keyword args that exist in the installed uvicorn version."""
    import uvicorn

    out: dict[str, Any] = {}
    sig = inspect.signature(uvicorn.run)
    if "threads" in sig.parameters:
        out["threads"] = config.gateway.threads
    return out


def run(config_path: str | None = None) -> None:
    """Load config and run uvicorn. Used by __main__, acpbox CLI, and Docker."""
    if config_path is not None:
        os.environ["ACPBOX_CONFIG_PATH"] = str(Path(config_path).resolve())

    config = Config.load(None)
    import uvicorn

    extra = _uvicorn_extra_kwargs(config)
    if config.gateway.threads != 1 and "threads" not in extra:
        logger.warning(
            "ACPBOX_GATEWAY_THREADS=%s is ignored: this uvicorn has no threads= argument (ASGI uses asyncio).",
            config.gateway.threads,
        )

    if config.gateway.workers > 1:
        uvicorn.run(
            "acpbox.main:create_app",
            factory=True,
            host=config.gateway.host,
            port=config.gateway.port,
            workers=config.gateway.workers,
            **extra,
        )
    else:
        app = create_app(None)
        uvicorn.run(
            app,
            host=config.gateway.host,
            port=config.gateway.port,
            **extra,
        )


if __name__ == "__main__":
    run()
