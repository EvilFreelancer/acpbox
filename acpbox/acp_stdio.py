"""
ACP client over stdio: one long-lived agent process per worker (uvicorn worker).

Each worker holds one AcpRunner that keeps a single ACP subprocess; all requests
in that worker reuse it (session/new + session/prompt per request). With 8 workers
you get 8 ACP binary instances. See docs/agent-client-protocol/docs/protocol/v1/transports.mdx.
"""

import asyncio
import json
import logging
import os
import re
import sys
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing, asynccontextmanager
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any, Literal, Sequence

from acp.schema import RequestPermissionRequest, RequestPermissionResponse, TextContentBlock
from anyio import CancelScope
from pydantic import ValidationError

AcpMessageHook = Callable[[Literal["send", "recv"], dict[str, Any]], None]

TurnStreamEvent = (
    tuple[Literal["text"], str]
    | tuple[Literal["done"], str]
    | tuple[Literal["session"], dict[str, Any]]
)

logger = logging.getLogger(__name__)

# Default asyncio subprocess StreamReader limit is 64 KiB; ACP JSON-RPC lines (e.g. large
# tool lists from opencode) can exceed that. Pass limit= to create_subprocess_exec and use
# readuntil so one line may grow up to _MAX_JSON_LINE bytes.
_MAX_JSON_LINE = 32 * 1024 * 1024


class AcpStdioError(Exception):
    """Raised when ACP stdio handshake or call fails."""


class AcpModeError(AcpStdioError):
    """The requested mode is not in the agent's advertised list."""


def _reject_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON constant: {value}")


def _invoke_message_hook(
    on_message: AcpMessageHook | None,
    direction: Literal["send", "recv"],
    msg: dict[str, Any],
) -> None:
    """Invoke observational ACP message hook safely without breaking stdio framing."""
    if on_message is None:
        return
    try:
        on_message(direction, msg)
    except Exception as e:
        logger.warning("ACP message hook (%s) raised: %s", direction, e)


async def _write_message(
    stream: asyncio.StreamWriter,
    obj: dict[str, Any],
    *,
    on_message: AcpMessageHook | None = None,
) -> None:
    """Send one JSON-RPC message (newline-delimited, no embedded newlines)."""
    _invoke_message_hook(on_message, "send", obj)
    line = json.dumps(obj, ensure_ascii=False) + "\n"
    try:
        stream.write(line.encode("utf-8"))
        await stream.drain()
    except (OSError, UnicodeError) as e:
        raise AcpStdioError("Failed to write ACP message") from e


async def _read_message(
    stream: asyncio.StreamReader,
    *,
    on_message: AcpMessageHook | None = None,
) -> dict[str, Any] | None:
    """Read one newline-delimited JSON-RPC message. Returns None on EOF."""
    try:
        line = await stream.readuntil(b"\n")
    except asyncio.IncompleteReadError as e:
        if not e.partial:
            return None
        line = e.partial
    except asyncio.LimitOverrunError as e:
        # readuntil leaves the entire frame buffered. Discard only that frame,
        # in bounded chunks, under the caller's exchange deadline.
        consumed = e.consumed
        while True:
            await stream.readexactly(consumed)
            try:
                await stream.readuntil(b"\n")
                break
            except asyncio.LimitOverrunError as more:
                consumed = more.consumed
            except asyncio.IncompleteReadError:
                break
        raise AcpStdioError(
            f"ACP JSON-RPC line exceeds {_MAX_JSON_LINE} bytes; increase _MAX_JSON_LINE in acp_stdio.py"
        ) from e
    except OSError as e:
        raise AcpStdioError("Failed to read ACP message") from e
    try:
        msg = json.loads(line.decode("utf-8"), parse_constant=_reject_constant)
    except (ValueError, RecursionError) as e:
        raise AcpStdioError("Invalid ACP JSON frame") from e
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
        raise AcpStdioError("Invalid ACP JSON-RPC envelope")
    _invoke_message_hook(on_message, "recv", msg)
    return msg


# Heuristic for stderr_pipe_split: route these to process stderr, rest to stdout.
_STDERR_LINE_ERROR_HINT = re.compile(
    r"(?i)(error|exception|traceback|fatal|panic|failed\b|errno|warn(ing)?\b)"
)


async def _drain_stderr(
    stream: asyncio.StreamReader,
    *,
    pipe_split: bool = False,
) -> None:
    """
    Read child stderr until EOF. Required when stderr=PIPE (otherwise the pipe buffer fills).

    Forwards lines to the gateway process streams so Docker shows them on stdout/stderr:
    - pipe_split False: all lines to sys.stderr
    - pipe_split True: error-like lines to sys.stderr, others to sys.stdout
    """
    try:
        while True:
            line = await stream.readline()
            if not line:
                break
            text = line.decode("utf-8", errors="replace").rstrip()
            if not text:
                continue
            if pipe_split:
                if _STDERR_LINE_ERROR_HINT.search(text):
                    sys.stderr.write(text + "\n")
                    sys.stderr.flush()
                else:
                    sys.stdout.write(text + "\n")
                    sys.stdout.flush()
            else:
                sys.stderr.write(text + "\n")
                sys.stderr.flush()
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.debug("ACP stderr drain stopped: %s", e)


def _subprocess_stderr_arg(mode: str) -> int | None:
    """Map config stderr mode to asyncio subprocess stderr argument."""
    if mode == "inherit":
        return None
    if mode == "devnull":
        return asyncio.subprocess.DEVNULL
    if mode == "pipe":
        return asyncio.subprocess.PIPE
    raise ValueError(f"unknown ACP stderr mode: {mode!r}")


def _permission_result(params: Any, policy: str, session_id: str) -> dict[str, Any]:
    """Without an interactive approver, never infer consent or grant persistent access."""
    outcome = {"outcome": "cancelled"}
    if policy == "allow_once":
        try:
            request = RequestPermissionRequest.model_validate(params)
        except ValidationError:
            logger.warning("Cancelling malformed ACP permission request")
        else:
            if request.session_id == session_id:
                for option in request.options:
                    if option.kind == "allow_once" and option.option_id:
                        outcome = {"outcome": "selected", "optionId": option.option_id}
                        break
    response = RequestPermissionResponse.model_validate({"outcome": outcome})
    return response.model_dump(mode="json", by_alias=True, exclude_none=True)


def _serialize_prompt_blocks(blocks: Sequence[TextContentBlock | dict[str, Any]]) -> list[dict[str, Any]]:
    """Serialize ContentBlock models or plain dicts to JSON-serializable dicts."""
    serialized: list[dict[str, Any]] = []
    for b in blocks:
        if isinstance(b, TextContentBlock):
            serialized.append(b.model_dump(mode="json", by_alias=True, exclude_none=True))
        else:
            serialized.append(b)
    return serialized


def _mode_choices(settings: dict[str, Any]) -> tuple[str | None, list[str]]:
    """Resolve the same mode selector for discovery and per-turn selection."""
    selectors = settings.get("configOptions")
    for selector in selectors if isinstance(selectors, list) else []:
        if not isinstance(selector, dict) or selector.get("type") != "select":
            continue
        key = selector.get("id")
        if not isinstance(key, str) or not key or (selector.get("category") or key) != "mode":
            continue
        options = selector.get("options")
        values = []
        for entry in options if isinstance(options, list) else []:
            if not isinstance(entry, dict):
                continue
            group = entry.get("options", [entry])
            for choice in group if isinstance(group, list) else []:
                value = choice.get("value") if isinstance(choice, dict) else None
                if isinstance(value, str) and value:
                    values.append(value)
        if values:
            return key, values
    modes = settings.get("modes")
    legacy = modes.get("availableModes") if isinstance(modes, dict) else None
    if isinstance(legacy, list):
        return None, [m["id"] for m in legacy if isinstance(m, dict) and isinstance(m.get("id"), str) and m["id"]]
    return None, []


def _result(msg: dict[str, Any], method: str) -> dict[str, Any]:
    """Validate the response for an ACP method returning an object."""
    if "error" in msg:
        error = msg["error"]
        if not isinstance(error, dict):
            raise AcpStdioError(f"Invalid error for {method}")
        if method == "session/close" and error.get("code") == -32002:
            return {}  # Closing an already inactive session is idempotent.
        raise AcpStdioError(error.get("message") or f"{method} failed: code={error.get('code')}")
    result = msg.get("result")
    if not isinstance(result, dict):
        raise AcpStdioError(f"Invalid result for {method}")
    return result


class AcpRunner:
    """
    One ACP agent process per worker. Started in lifespan, reused for all requests in this worker.
    Use a lock so only one request at a time uses the process (stdio is single-stream).
    """

    def __init__(
        self,
        command: list[str],
        env: dict[str, str],
        workspace: str,
        *,
        stderr_mode: Literal["inherit", "pipe", "devnull"] = "inherit",
        stderr_pipe_split: bool = False,
        spawn_cwd: str | None = None,
        permission_policy: Literal["cancel", "allow_once"] = "cancel",
        message_hook: AcpMessageHook | None = None,
    ) -> None:
        self._command = command
        self._env = dict(os.environ) | env
        # A guest path may be absent or resolve to an unrelated symlink on the host.
        project = Path(workspace).expanduser()
        self._workspace_dir = str(project.absolute() if spawn_cwd else project.resolve())
        self._spawn_cwd = str(Path(spawn_cwd).expanduser().resolve()) if spawn_cwd else self._workspace_dir
        self._permission_policy = permission_policy
        self._stderr_mode = stderr_mode
        self._stderr_pipe_split = stderr_pipe_split
        self._message_hook = message_hook
        self._proc: asyncio.subprocess.Process | None = None
        self._stdin_writer: asyncio.StreamWriter | None = None
        self._stdout_reader: asyncio.StreamReader | None = None
        self._next_id = 0
        self._session_caps: dict[str, Any] = {}
        self._agent_name = "default"
        self._initialized = False
        self._lock = asyncio.Lock()
        self._stderr_drain_task: asyncio.Task[None] | None = None

    async def start(self, *, timeout: float = 30.0) -> None:
        """Spawn the ACP process and run initialize."""
        if self._proc is not None:
            return
        logger.info(
            "Starting ACP agent (one per worker): %s (stderr=%s)",
            self._command[0],
            self._stderr_mode,
        )
        stderr_arg = _subprocess_stderr_arg(self._stderr_mode)
        self._proc = await asyncio.create_subprocess_exec(
            *self._command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=stderr_arg,
            env=self._env,
            cwd=self._spawn_cwd,
            limit=_MAX_JSON_LINE,
        )
        assert self._proc.stdin and self._proc.stdout
        self._stdin_writer = self._proc.stdin
        self._stdout_reader = self._proc.stdout
        if self._stderr_mode == "pipe" and self._proc.stderr is not None:
            self._stderr_drain_task = asyncio.create_task(
                _drain_stderr(self._proc.stderr, pipe_split=self._stderr_pipe_split)
            )
        try:
            await self._do_initialize(timeout)
        except BaseException:
            await self.stop()
            raise

    async def _send(self, msg: dict[str, Any]) -> None:
        if not self._stdin_writer:
            raise AcpStdioError("ACP process not started")
        await _write_message(self._stdin_writer, msg, on_message=self._message_hook)

    def _new_request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        # Never reuse a request id, even if the caller times out or is cancelled.
        rid = self._next_id
        self._next_id += 1
        return {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}

    async def _exchange(
        self, rid: int, method: str, timeout: float, session_id: str | None = None,
        *, outbound: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Wait for a matching response or active turn update, servicing callbacks in either case."""
        if not self._stdout_reader:
            raise AcpStdioError("ACP process not started")
        try:
            async with asyncio.timeout(timeout):
                if outbound is not None:
                    await self._send(outbound)
                while True:
                    msg = await _read_message(self._stdout_reader, on_message=self._message_hook)
                    if msg is None:
                        raise AcpStdioError(f"EOF waiting for {method}")
                    if "method" not in msg:
                        if type(msg.get("id")) is int and msg["id"] == rid:
                            return msg
                        continue
                    params = msg.get("params")
                    if "id" in msg:
                        reply = {"jsonrpc": "2.0", "id": msg["id"]}
                        if msg["method"] == "session/request_permission":
                            policy = self._permission_policy if session_id else "cancel"
                            reply["result"] = _permission_result(params, policy, session_id or "")
                        else:
                            reply["error"] = {"code": -32601, "message": "Method not found"}
                        await self._send(reply)
                    elif (session_id and msg["method"] == "session/update" and isinstance(params, dict)
                          and params.get("sessionId") == session_id):
                        return msg
        except TimeoutError as e:
            raise AcpStdioError(f"Timeout waiting for {method}") from e

    async def _request(self, method: str, params: dict[str, Any], timeout: float) -> dict[str, Any]:
        request = self._new_request(method, params)
        return _result(await self._exchange(request["id"], method, timeout, outbound=request), method)

    async def _do_initialize(self, timeout: float = 30.0) -> None:
        """Negotiate v1 once; a v2 prompt response would only acknowledge acceptance."""
        if self._initialized:
            return
        params: dict[str, Any] = {"protocolVersion": 1, "clientCapabilities": {}}
        try:
            params["clientInfo"] = {"name": "acpbox", "version": version("acpbox")}
        except PackageNotFoundError:
            logger.debug("Omitting clientInfo when running from an uninstalled checkout")
        init = await self._request("initialize", params, timeout)
        protocol = init.get("protocolVersion")
        if type(protocol) is not int or protocol != 1:
            raise AcpStdioError("Expected ACP protocolVersion 1")
        info = init.get("agentInfo")
        name = info.get("name") if isinstance(info, dict) else None
        self._agent_name = name if isinstance(name, str) and name else "default"
        caps = init.get("agentCapabilities")
        sessions = caps.get("sessionCapabilities") if isinstance(caps, dict) else None
        self._session_caps = sessions if isinstance(sessions, dict) else {}
        self._initialized = True
        logger.debug("ACP agent initialized")

    @asynccontextmanager
    async def _session(self, timeout: float) -> AsyncGenerator[dict[str, Any], None]:
        settings = await self._request("session/new", {"cwd": self._workspace_dir, "mcpServers": []}, timeout)
        session_id = settings.get("sessionId")
        if not isinstance(session_id, str) or not session_id:
            raise AcpStdioError("session/new did not return sessionId")
        try:
            yield settings
        finally:
            if isinstance(self._session_caps.get("close"), dict):
                try:
                    with CancelScope(shield=True):
                        await self._request("session/close", {"sessionId": session_id}, min(timeout, 2.0))
                except AcpStdioError as e:
                    logger.warning("Failed to close ACP session: %s", e)

    async def get_agent_models(self, *, timeout: float = 30.0) -> list[str]:
        """Discover modes without allocating a session when the agent supports it."""
        async with self._lock:
            await self._do_initialize(timeout)
            if isinstance(self._session_caps.get("options"), dict):
                settings = await self._request("session/options", {"cwd": self._workspace_dir}, timeout)
                _, choices = _mode_choices(settings)
            else:
                async with self._session(timeout) as settings:
                    _, choices = _mode_choices(settings)
            return choices or [self._agent_name]

    async def _set_mode(self, settings: dict[str, Any], mode: str, timeout: float) -> None:
        key, choices = _mode_choices(settings)
        if not choices and mode == self._agent_name:
            return
        session_id = settings["sessionId"]
        if choices and mode not in choices:
            raise AcpModeError("Requested mode is not advertised by the agent")
        if key:
            await self._request("session/set_config_option", {
                "sessionId": session_id, "configId": key, "value": mode,
            }, timeout)
        else:
            await self._request("session/set_mode", {"sessionId": session_id, "modeId": mode}, timeout)

    async def run_turn(
        self,
        prompt_blocks: Sequence[TextContentBlock | dict[str, Any]],
        mode_id: str | None = None,
        request_timeout: float = 300.0,
    ) -> tuple[str, str, list[dict[str, Any]]]:
        """Run one turn: session/new -> [select mode] -> session/prompt. Serialized with _lock."""
        async with self._lock:
            return await self._run_turn_unsafe(prompt_blocks, mode_id, request_timeout)

    async def _run_turn_unsafe(
        self,
        prompt_blocks: Sequence[TextContentBlock | dict[str, Any]],
        mode_id: str | None,
        request_timeout: float,
    ) -> tuple[str, str, list[dict[str, Any]]]:
        collected_text: list[str] = []
        session_updates: list[dict[str, Any]] = []
        stop_reason = "end_turn"
        async for kind, value in self._run_turn_stream_unsafe(prompt_blocks, mode_id, request_timeout):
            if kind == "text":
                collected_text.append(value)
            elif kind == "session":
                session_updates.append(value)
            else:
                stop_reason = value
        return "".join(collected_text), stop_reason, session_updates

    async def run_turn_stream(
        self,
        prompt_blocks: Sequence[TextContentBlock | dict[str, Any]],
        mode_id: str | None = None,
        request_timeout: float = 300.0,
    ) -> AsyncGenerator[TurnStreamEvent, None]:
        """
        Same as run_turn but yield:
        - (\"text\", fragment) per agent_message_chunk (text),
        - (\"session\", {\"sessionId\", \"update\"}) for other session/update kinds (tool_call, tool_call_update, etc.),
        - (\"done\", stop_reason) at end.
        """
        async with self._lock:
            async with aclosing(self._run_turn_stream_unsafe(prompt_blocks, mode_id, request_timeout)) as events:
                async for ev in events:
                    yield ev

    async def _cancel_prompt(self, session_id: str, rid: int, timeout: float) -> None:
        try:
            cancel = {"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": session_id}}
            # Drain the final prompt reply with permission grants disabled.
            with CancelScope(shield=True):
                await self._exchange(rid, "session/prompt", min(timeout, 2.0), outbound=cancel)
        except AcpStdioError as e:
            logger.warning("Failed to confirm ACP cancellation: %s", e)

    async def _run_turn_stream_unsafe(
        self,
        prompt_blocks: Sequence[TextContentBlock | dict[str, Any]],
        mode_id: str | None,
        request_timeout: float,
    ) -> AsyncGenerator[TurnStreamEvent, None]:
        await self._do_initialize()
        prompt_payload = _serialize_prompt_blocks(prompt_blocks)
        async with self._session(request_timeout) as settings:
            session_id = settings["sessionId"]
            if mode_id:
                await self._set_mode(settings, mode_id, request_timeout)
            prompt = self._new_request("session/prompt", {"sessionId": session_id, "prompt": prompt_payload})
            rid = prompt["id"]
            outbound: dict[str, Any] | None = prompt
            finished = False
            try:
                while True:
                    msg = await self._exchange(rid, "session/prompt", request_timeout, session_id, outbound=outbound)
                    outbound = None
                    if "method" not in msg:
                        finished = True
                        stop_reason = _result(msg, "session/prompt").get("stopReason")
                        if not isinstance(stop_reason, str) or not stop_reason:
                            raise AcpStdioError("session/prompt did not return stopReason")
                        break
                    update = msg["params"].get("update")
                    if not isinstance(update, dict) or not update.get("sessionUpdate"):
                        continue
                    content = update.get("content")
                    if (update["sessionUpdate"] == "agent_message_chunk" and isinstance(content, dict)
                            and content.get("type") == "text"):
                        if not isinstance(content.get("text"), str):
                            raise AcpStdioError("Invalid ACP text chunk")
                        yield ("text", content["text"])
                    else:
                        yield ("session", {"sessionId": session_id, "update": update})
            finally:
                if not finished:
                    await self._cancel_prompt(session_id, rid, request_timeout)
        yield ("done", stop_reason)

    async def stop(self) -> None:
        """Terminate the ACP process."""
        if self._proc is None:
            return
        p = self._proc
        stderr_task = self._stderr_drain_task
        self._stderr_drain_task = None
        self._proc = None
        self._stdin_writer = None
        self._stdout_reader = None
        self._initialized = False
        if p.returncode is not None:
            if stderr_task and not stderr_task.done():
                stderr_task.cancel()
                try:
                    await stderr_task
                except asyncio.CancelledError:
                    pass
            return
        logger.info("Stopping ACP agent (PID %s)", p.pid)
        p.terminate()
        try:
            await asyncio.wait_for(p.wait(), timeout=5.0)
        except asyncio.TimeoutError:
            p.kill()
            await p.wait()
        if stderr_task:
            try:
                await asyncio.wait_for(stderr_task, timeout=3.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                stderr_task.cancel()
                try:
                    await stderr_task
                except asyncio.CancelledError:
                    pass


# Standalone helpers for tests or one-off use (spawn per call)
async def get_agent_models(
    command: list[str],
    env: dict[str, str],
    workspace: str,
    *,
    spawn_cwd: str | None = None,
    timeout: float = 30.0,
    stderr_mode: Literal["inherit", "pipe", "devnull"] = "inherit",
    stderr_pipe_split: bool = False,
) -> list[str]:
    """
    Spawn ACP agent, call initialize and session/new, return list of model ids.
    Used when no per-worker runner exists (e.g. tests with mock runner).
    """
    runner = AcpRunner(
        command, env, workspace, spawn_cwd=spawn_cwd, stderr_mode=stderr_mode, stderr_pipe_split=stderr_pipe_split,
    )
    await runner.start(timeout=timeout)
    try:
        return await runner.get_agent_models(timeout=timeout)
    finally:
        await runner.stop()


async def run_single_turn(
    command: list[str],
    env: dict[str, str],
    workspace: str,
    prompt_blocks: list[dict[str, Any]],
    *,
    spawn_cwd: str | None = None,
    permission_policy: Literal["cancel", "allow_once"] = "cancel",
    mode_id: str | None = None,
    request_timeout: float = 300.0,
) -> tuple[str, str, list[dict[str, Any]]]:
    """
    Spawn ACP agent, run one turn, then terminate. Used when no per-worker runner exists.
    """
    runner = AcpRunner(command, env, workspace, spawn_cwd=spawn_cwd, permission_policy=permission_policy)
    await runner.start()
    try:
        return await runner.run_turn(prompt_blocks, mode_id, request_timeout)
    finally:
        await runner.stop()
