"""OpenAI /v1/chat/completions via per-worker ACP runner."""

import json
import time
import uuid
from collections.abc import Sequence
from contextlib import aclosing
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from acpbox.acp_stdio import AcpModeError, AcpStdioError
from acpbox.errors import openai_error_body
from acpbox.mapping import (
    StreamingToolCallParser,
    acp_aggregated_text_to_chat_completion,
    acp_stop_reason_to_openai_finish,
    chat_completion_chunk_sse_dict,
    openai_messages_to_acp_prompt_blocks,
    resolve_allowed_tool_names,
)
from acpbox.schemas import CreateChatCompletionRequest, CreateChatCompletionResponse

router = APIRouter(prefix="/v1/chat/completions", tags=["Chat"])

_MISSING_TOOL_CALL = "Agent did not produce a valid tool call required by tool_choice"


def _requires_tool_call(tool_choice: str | dict[str, Any] | None) -> bool:
    return tool_choice == "required" or isinstance(tool_choice, dict)


def _sse_data(obj: dict) -> str:
    return f"data: {json.dumps(obj, ensure_ascii=False)}\n\n"


@router.post("")
async def create_chat_completion(
    body: CreateChatCompletionRequest,
    request: Request,
):
    """POST /v1/chat/completions: use per-worker ACP runner, session/prompt, return chat completion or SSE stream."""
    tools_dump = [t.model_dump() for t in body.tools] if body.tools else None
    if _requires_tool_call(body.tool_choice) and not tools_dump:
        raise HTTPException(
            status_code=400,
            detail=openai_error_body("tool_choice requires at least one tool", "invalid_input"),
        )
    allowed_tool_names = resolve_allowed_tool_names(tools_dump, body.tool_choice)
    if allowed_tool_names is not None and not allowed_tool_names:
        forced_fn = body.tool_choice.get("function") if isinstance(body.tool_choice, dict) else None
        forced_name = forced_fn.get("name") if isinstance(forced_fn, dict) else ""
        raise HTTPException(
            status_code=400,
            detail=openai_error_body(
                f"tool_choice references unknown tool: {forced_name}",
                "invalid_input",
            ),
        )

    prompt_blocks = openai_messages_to_acp_prompt_blocks(
        [m.model_dump() for m in body.messages],
        metadata=body.metadata,
        tools=tools_dump,
        tool_choice=body.tool_choice,
    )
    if not prompt_blocks:
        raise HTTPException(
            status_code=400,
            detail=openai_error_body("messages cannot be empty", "invalid_input"),
        )
    runner = request.app.state.runner

    if body.stream:
        return await _chat_completion_stream(
            runner=runner,
            body=body,
            prompt_blocks=prompt_blocks,
            allowed_tool_names=allowed_tool_names,
        )

    try:
        text, stop_reason, acp_updates = await runner.run_turn(
            prompt_blocks=prompt_blocks,
            mode_id=body.model or None,
        )
    except AcpModeError as e:
        raise HTTPException(status_code=400, detail=openai_error_body(str(e), "invalid_input")) from e
    except AcpStdioError as e:
        raise HTTPException(
            status_code=503,
            detail=openai_error_body(str(e), "server_error"),
        ) from e
    completion = acp_aggregated_text_to_chat_completion(
        text,
        body.model,
        finish_reason=stop_reason,
        acp_raw=acp_updates,
        allowed_tool_names=allowed_tool_names,
    )
    if _requires_tool_call(body.tool_choice) and not completion.choices[0].message.tool_calls:
        raise HTTPException(status_code=503, detail=openai_error_body(_MISSING_TOOL_CALL, "server_error"))
    return completion


async def _chat_completion_stream(
    *,
    runner: Any,
    body: CreateChatCompletionRequest,
    prompt_blocks: list[Any],
    allowed_tool_names: set[str] | None = None,
) -> StreamingResponse:
    completion_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
    created = int(time.time())
    model = body.model

    agen = runner.run_turn_stream(
        prompt_blocks=prompt_blocks,
        mode_id=body.model or None,
    )
    aiter = agen.__aiter__()
    try:
        first_evt = await aiter.__anext__()
    except StopAsyncIteration:
        first_evt = None
    except AcpModeError as e:
        raise HTTPException(status_code=400, detail=openai_error_body(str(e), "invalid_input")) from e
    except AcpStdioError as e:
        raise HTTPException(
            status_code=503,
            detail=openai_error_body(str(e), "server_error"),
        ) from e

    if first_evt is None and _requires_tool_call(body.tool_choice):
        raise HTTPException(status_code=503, detail=openai_error_body(_MISSING_TOOL_CALL, "server_error"))

    async def sse_body():
        role_sent = False
        parser = StreamingToolCallParser(allowed_tool_names) if allowed_tool_names is not None else None
        tool_call_index = 0

        if first_evt is None:
            yield _sse_data(
                chat_completion_chunk_sse_dict(
                    completion_id=completion_id,
                    created=created,
                    model=model,
                    delta={"role": "assistant"},
                ),
            )
            yield _sse_data(
                chat_completion_chunk_sse_dict(
                    completion_id=completion_id,
                    created=created,
                    model=model,
                    delta={},
                    finish_reason="stop",
                ),
            )
            yield "data: [DONE]\n\n"
            return

        def role_chunk() -> str:
            return _sse_data(
                chat_completion_chunk_sse_dict(
                    completion_id=completion_id,
                    created=created,
                    model=model,
                    delta={"role": "assistant"},
                ),
            )

        def render_parsed_events(events: Sequence[tuple[str, Any]]) -> list[str]:
            nonlocal role_sent, tool_call_index
            rendered: list[str] = []
            for ev_kind, ev_val in events:
                if ev_kind == "text":
                    if not ev_val:
                        continue
                    if not role_sent:
                        rendered.append(role_chunk())
                        role_sent = True
                    rendered.append(
                        _sse_data(
                            chat_completion_chunk_sse_dict(
                                completion_id=completion_id,
                                created=created,
                                model=model,
                                delta={"content": ev_val},
                            ),
                        ),
                    )
                elif ev_kind == "tool_call":
                    if not role_sent:
                        rendered.append(role_chunk())
                        role_sent = True
                    rendered.append(
                        _sse_data(
                            chat_completion_chunk_sse_dict(
                                completion_id=completion_id,
                                created=created,
                                model=model,
                                delta={"tool_calls": [{"index": tool_call_index, **ev_val}]},
                            ),
                        ),
                    )
                    tool_call_index += 1
            return rendered

        def finish_stream(stop_reason: str) -> list[str]:
            nonlocal role_sent
            rendered: list[str] = []
            if parser is not None:
                rendered.extend(render_parsed_events(parser.finish()))
            if _requires_tool_call(body.tool_choice) and tool_call_index == 0:
                rendered.append(_sse_data({"error": openai_error_body(_MISSING_TOOL_CALL, "server_error")}))
                rendered.append("data: [DONE]\n\n")
                return rendered
            if not role_sent:
                rendered.append(role_chunk())
                role_sent = True
            finish = (
                "tool_calls"
                if tool_call_index > 0
                else acp_stop_reason_to_openai_finish(stop_reason)
            )
            rendered.append(
                _sse_data(
                    chat_completion_chunk_sse_dict(
                        completion_id=completion_id,
                        created=created,
                        model=model,
                        delta={},
                        finish_reason=finish,
                    ),
                ),
            )
            rendered.append("data: [DONE]\n\n")
            return rendered

        pending = first_evt
        while pending is not None:
            kind, payload = pending
            if kind == "session" and isinstance(payload, dict):
                yield _sse_data(
                    chat_completion_chunk_sse_dict(
                        completion_id=completion_id,
                        created=created,
                        model=model,
                        delta={},
                        acp=payload,
                    ),
                )
            elif kind == "text":
                if parser is None:
                    if not role_sent:
                        yield role_chunk()
                        role_sent = True
                    if payload:
                        yield _sse_data(
                            chat_completion_chunk_sse_dict(
                                completion_id=completion_id,
                                created=created,
                                model=model,
                                delta={"content": payload},
                            ),
                        )
                elif payload:
                    for chunk_str in render_parsed_events(parser.feed(payload)):
                        yield chunk_str
            elif kind == "done":
                for chunk_str in finish_stream(payload):
                    yield chunk_str
                return
            try:
                pending = await aiter.__anext__()
            except AcpStdioError as e:
                yield _sse_data({"error": openai_error_body(str(e), "server_error")})
                yield "data: [DONE]\n\n"
                return
            except StopAsyncIteration:
                for chunk_str in finish_stream("end_turn"):
                    yield chunk_str
                return

    class TurnResponse(StreamingResponse):
        async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
            # The prefetched turn already owns the worker, even if sending headers fails.
            async with aclosing(agen):
                await super().__call__(scope, receive, send)

    return TurnResponse(
        sse_body(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
        },
    )
