"""JSONL file logger for raw HTTP traffic and raw ACP JSON-RPC messages."""

import contextvars
import json
import logging
import os
import queue
import re
import stat
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX platforms
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

current_request_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "acpbox_request_id",
    default=None,
)

_ACP_TOOL_UPDATE_KINDS = frozenset({"tool_call", "tool_call_update"})
_SENSITIVE_HEADERS = frozenset({
    "authorization",
    "proxy-authorization",
    "cookie",
    "set-cookie",
    "x-api-key",
})
_SSE_LINE_SPLIT = re.compile(r"\r\n|\n|\r")
HTTP_BODY_LIMIT = 64 * 1024
_QUEUE_CAPACITY = 64
_MAX_PAYLOAD_SIZE = 256 * 1024
_MAX_LINE_SIZE = 1024 * 1024
_CLOSE_TIMEOUT = 1.0
_LogEntry = tuple[str, str | None, str, dict[str, Any], bool]


def _utc_timestamp() -> str:
    """Return current UTC timestamp in ISO-8601 format with trailing Z."""
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _try_parse_json(raw_text: str) -> Any:
    """Parse JSON text or return None when empty or not valid JSON."""
    if not raw_text.strip():
        return None
    try:
        return json.loads(raw_text)
    except (ValueError, RecursionError):
        return None


def _redact_headers(headers: dict[str, str]) -> dict[str, str]:
    """Return a copy of HTTP headers with secret/credential values redacted."""
    return {
        k: ("[REDACTED]" if k.lower() in _SENSITIVE_HEADERS else v)
        for k, v in headers.items()
    }


def _parse_sse_events(raw_text: str, *, truncated: bool) -> list[Any]:
    """Extract data payloads from an SSE stream, preserving Unicode line separators and multi-line events."""
    events: list[Any] = []
    data_lines: list[str] = []

    def _flush() -> None:
        if not data_lines:
            return
        data = "\n".join(data_lines).strip()
        data_lines.clear()
        if not data or data == "[DONE]":
            return
        try:
            events.append(json.loads(data))
        except (ValueError, RecursionError):
            events.append(data)

    lines = _SSE_LINE_SPLIT.split(raw_text)
    for line in (lines[:-1] if truncated else lines):
        if line == "":
            _flush()
            continue
        if not line.startswith("data:"):
            continue
        chunk = line[len("data:"):]
        if chunk.startswith(" "):
            chunk = chunk[1:]
        data_lines.append(chunk)
    if not truncated:
        _flush()
    return events


def _detect_acp_tool_kind(message: dict[str, Any]) -> str | None:
    """Return a tool event kind when an incoming ACP message is tool- or permission-related."""
    if not isinstance(message, dict):
        return None
    method = message.get("method")
    if method == "session/request_permission":
        return "permission_request"
    if method == "session/update":
        params = message.get("params")
        if isinstance(params, dict):
            update = params.get("update")
            if isinstance(update, dict):
                sut = update.get("sessionUpdate")
                if isinstance(sut, str) and sut in _ACP_TOOL_UPDATE_KINDS:
                    return sut
    return None


class _PayloadTooLarge(ValueError):
    """The payload exceeds the logger's size or depth budget."""


def _snapshot_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Copy JSON-shaped data, bounding retained values and work without serializing them."""
    remaining = _MAX_PAYLOAD_SIZE

    def copy(value: Any, depth: int) -> Any:
        nonlocal remaining
        remaining -= 32  # Include container/entry overhead and limit the number of visited nodes.
        if isinstance(value, str):
            remaining -= 4 * len(value)
        elif isinstance(value, bytes):
            remaining -= len(value)
        elif isinstance(value, int):
            remaining -= value.bit_length() // 8
        if remaining < 0 or depth > 64:
            raise _PayloadTooLarge
        if isinstance(value, dict):
            return {copy(k, depth + 1): copy(v, depth + 1) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [copy(v, depth + 1) for v in value]
        if value is None or isinstance(value, (str, bytes, int, float)):
            return value
        raise TypeError("Request log payload must contain JSON values")

    return copy(payload, 0)


def _open_log_file(path: Path) -> int:
    """Open without following links and let the caller validate the opened inode before writing."""
    if not hasattr(os, "O_NOFOLLOW") or os.open not in os.supports_dir_fd:
        raise OSError("Secure request log files are unsupported on this platform")
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent_fd = os.open(path.anchor, dir_flags)
    try:
        for directory in path.parts[1:-1]:
            try:
                fd = os.open(directory, dir_flags, dir_fd=parent_fd)
            except FileNotFoundError:
                try:
                    os.mkdir(directory, mode=0o700, dir_fd=parent_fd)
                except FileExistsError:
                    pass  # Another worker created it; the no-follow open still checks it.
                fd = os.open(directory, dir_flags, dir_fd=parent_fd)
            os.close(parent_fd)
            parent_fd = fd
        return os.open(
            path.name,
            os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
            0o600,
            dir_fd=parent_fd,
        )
    finally:
        os.close(parent_fd)


class RequestLogger:
    """Thread- and process-safe JSONL writer correlating HTTP requests/responses with ACP JSON-RPC traffic."""

    def __init__(self, path: str | Path, *, background: bool = False) -> None:
        self.path = Path(path).expanduser().absolute()
        self._lock = threading.Lock()
        self._queue_lock = threading.Lock()
        self._closed = False
        self._dropped = 0
        self._warned = False
        self._queue: queue.Queue[_LogEntry] | None = None
        self._worker: threading.Thread | None = None
        if background:
            self._queue = queue.Queue(maxsize=_QUEUE_CAPACITY)
            self._worker = threading.Thread(
                target=self._worker_loop,
                name="acpbox-request-logger",
                daemon=True,
            )
            self._worker.start()

    def _worker_loop(self) -> None:
        assert self._queue is not None
        while True:
            try:
                entry = self._queue.get(timeout=0.1)
            except queue.Empty:
                if self._closed:
                    return
                continue
            try:
                self._write_entry(entry)
            finally:
                self._queue.task_done()

    def flush(self) -> None:
        """Wait until all queued background log lines have been written to disk."""
        if self._queue is not None:
            self._queue.join()

    def close(self) -> None:
        """Stop accepting records and allow the background writer a bounded time to drain."""
        if self._queue is None or self._worker is None:
            return
        with self._queue_lock:
            if self._closed:
                return
            self._closed = True
        self._worker.join(timeout=_CLOSE_TIMEOUT)
        if self._worker.is_alive():
            logger.warning("Timed out waiting for request logger for %s", self.path)
            while True:
                try:
                    self._queue.get_nowait()
                except queue.Empty:
                    break
                self._queue.task_done()
                self._dropped += 1
        if self._dropped:
            logger.warning("Dropped %d request log records for %s", self._dropped, self.path)

    def _write_line(self, line: str) -> None:
        fd = _open_log_file(self.path)
        try:
            info = os.fstat(fd)
            if not (
                stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                and stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1
            ):
                raise OSError("Request log must be an owned regular file with mode 0600 and one link")
            with os.fdopen(fd, "a", encoding="utf-8", errors="replace", closefd=False) as fh:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_EX)
                fh.write(line)
        finally:
            os.close(fd)

    @staticmethod
    def _format_http(payload: dict[str, Any]) -> None:
        raw_text = payload["raw_body"].decode("utf-8", errors="replace")
        truncated = payload.get("body_truncated", False)
        headers = payload["headers"]
        payload["headers"] = _redact_headers(headers)
        payload["raw_body"] = raw_text
        content_type = next((v.lower() for k, v in headers.items() if k.lower() == "content-type"), "")
        if "status_code" in payload and "text/event-stream" in content_type:
            payload["body"] = None
            payload["sse_events"] = _parse_sse_events(raw_text, truncated=truncated)
        else:
            payload["body"] = None if truncated else _try_parse_json(raw_text)

    def _write_entry(self, entry: _LogEntry) -> None:
        event, request_id, timestamp, payload, http = entry
        metadata = {"timestamp": timestamp, "event": event, "request_id": request_id}
        try:
            if http and not payload.get("payload_truncated"):
                self._format_http(payload)
            try:
                line = (
                    json.dumps({**payload, **metadata}, ensure_ascii=False)
                    .replace("\u2028", "\\u2028")
                    .replace("\u2029", "\\u2029")
                    + "\n"
                )
                if len(line.encode("utf-8", errors="replace")) > _MAX_LINE_SIZE:
                    raise _PayloadTooLarge
            except (ValueError, RecursionError):
                line = json.dumps({**metadata, "payload_truncated": True}) + "\n"
            with self._lock:
                self._write_line(line)
        except Exception as e:
            if not self._warned:
                self._warned = True
                logger.warning("Failed to write request log event to %s: %s", self.path, e)

    def write_event(
        self,
        event: str,
        payload: dict[str, Any],
        *,
        request_id: str | None = None,
    ) -> None:
        """Submit one JSONL record without waiting for a background writer."""
        self._submit(event, payload, request_id=request_id)

    def _submit(
        self, event: str, payload: dict[str, Any], *, request_id: str | None = None, http: bool = False,
    ) -> None:
        try:
            if self._closed:
                return
            try:
                payload = _snapshot_payload(payload)
            except _PayloadTooLarge:
                payload = {"payload_truncated": True}
            rid = request_id if request_id is not None else current_request_id.get()
            entry = (event[:256], rid[:256] if rid is not None else None, _utc_timestamp(), payload, http)
            if self._queue is not None:
                with self._queue_lock:
                    if not self._closed:
                        try:
                            self._queue.put_nowait(entry)
                        except queue.Full:
                            self._dropped += 1
            else:
                self._write_entry(entry)
        except Exception as e:
            logger.warning("Failed to prepare request log event for %s: %s", self.path, e)

    def log_http_request(
        self,
        *,
        request_id: str,
        method: str,
        path: str,
        query_string: str,
        headers: dict[str, str],
        raw_body: bytes,
        body_truncated: bool = False,
        headers_truncated: bool = False,
    ) -> None:
        """Log a raw incoming HTTP request with both decoded text and parsed JSON body."""
        self._submit(
            "http_request",
            {
                "method": method,
                "path": path,
                "query_string": "[REDACTED]" if query_string else "",
                "headers": headers,
                "raw_body": raw_body[:HTTP_BODY_LIMIT],
                "body_truncated": body_truncated or len(raw_body) > HTTP_BODY_LIMIT,
                "headers_truncated": headers_truncated,
            },
            request_id=request_id,
            http=True,
        )

    def log_http_response(
        self,
        *,
        request_id: str,
        method: str,
        path: str,
        status_code: int,
        headers: dict[str, str],
        raw_body: bytes,
        duration_ms: float,
        body_truncated: bool = False,
        headers_truncated: bool = False,
    ) -> None:
        """Log a raw outgoing HTTP response (JSON or SSE stream) with timing metadata."""
        payload: dict[str, Any] = {
            "method": method,
            "path": path,
            "status_code": status_code,
            "headers": headers,
            "duration_ms": round(duration_ms, 3),
            "raw_body": raw_body[:HTTP_BODY_LIMIT],
            "body_truncated": body_truncated or len(raw_body) > HTTP_BODY_LIMIT,
            "headers_truncated": headers_truncated,
        }
        self._submit("http_response", payload, request_id=request_id, http=True)

    def log_acp_message(self, direction: Literal["send", "recv"], message: dict[str, Any]) -> None:
        """Log one raw ACP JSON-RPC message (send or recv) and tag tool/permission events."""
        event = "acp_send" if direction == "send" else "acp_recv"
        payload: dict[str, Any] = {"message": message}
        if direction == "recv":
            kind = _detect_acp_tool_kind(message)
            if kind is not None:
                payload["tool_event"] = True
                payload["kind"] = kind
        self.write_event(event, payload)
