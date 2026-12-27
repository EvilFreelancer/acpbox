"""Pydantic schemas for OpenAI-style and internal request/response bodies."""

import re
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_serializer


# ----- OpenAI request/response (minimal) -----


class ChatCompletionMessagePart(BaseModel):
    type: Literal["text", "image_url"] = "text"
    text: str | None = None
    image_url: dict[str, str] | None = None


class ChatCompletionToolCallFunction(BaseModel):
    name: str
    arguments: str


class ChatCompletionMessageToolCall(BaseModel):
    id: str
    type: Literal["function"] = "function"
    function: ChatCompletionToolCallFunction


class ToolFunctionDefinition(BaseModel):
    name: str = Field(min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9_-]+$")
    description: str | None = None
    parameters: dict[str, Any] | None = None
    strict: bool | None = None

    @field_validator("strict")
    @classmethod
    def reject_strict(cls, value: bool | None) -> bool | None:
        if value:
            raise ValueError("strict tool schemas are not supported")
        return value


class ChatCompletionTool(BaseModel):
    type: Literal["function"] = "function"
    function: ToolFunctionDefinition


class ChatCompletionMessage(BaseModel):
    role: Literal["system", "user", "assistant", "developer", "tool"]
    content: str | list[ChatCompletionMessagePart] | None = None
    tool_calls: list[ChatCompletionMessageToolCall] | None = None
    tool_call_id: str | None = None
    name: str | None = None


class CreateChatCompletionRequest(BaseModel):
    model: str
    messages: list[ChatCompletionMessage]
    stream: bool = False
    max_tokens: int | None = None
    temperature: float | None = None
    top_p: float | None = None
    metadata: dict[str, Any] | None = None
    tools: list[ChatCompletionTool] | None = None
    tool_choice: str | dict[str, Any] | None = None

    @field_validator("tool_choice")
    @classmethod
    def validate_tool_choice(cls, value: str | dict[str, Any] | None) -> str | dict[str, Any] | None:
        if value is None or value in ("none", "auto", "required"):
            return value
        if isinstance(value, dict):
            function = value.get("function")
            name = function.get("name") if isinstance(function, dict) else None
            if value.get("type") == "function" and isinstance(name, str):
                if re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", name):
                    return value
        raise ValueError("tool_choice must be none, auto, required, or a named function")



class ChatCompletionChoiceMessage(BaseModel):
    role: Literal["assistant"] = "assistant"
    content: str | None = None
    tool_calls: list[ChatCompletionMessageToolCall] | None = None

    @model_serializer
    def _serialize(self) -> dict[str, Any]:
        data: dict[str, Any] = {"role": self.role, "content": self.content}
        if self.tool_calls is not None:
            data["tool_calls"] = [tc.model_dump() for tc in self.tool_calls]
        return data


class ChatCompletionChoice(BaseModel):
    index: int = 0
    message: ChatCompletionChoiceMessage
    finish_reason: Literal["stop", "length", "content_filter", "tool_calls"] = "stop"


class Usage(BaseModel):
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


class CreateChatCompletionResponse(BaseModel):
    id: str
    object: Literal["chat.completion"] = "chat.completion"
    created: int
    model: str
    choices: list[ChatCompletionChoice]
    usage: Usage | None = None
    acp: dict[str, Any] | None = None


# ----- OpenAI Responses API (stateful) -----


class ResponseInputItem(BaseModel):
    role: str | None = None
    content: list[dict[str, Any]] | str | None = None


class CreateResponseRequest(BaseModel):
    model: str
    input: str | list[ResponseInputItem]
    instructions: str | None = None
    chat_id: str | None = None  # Extension: session id for stateful continuity
    metadata: dict[str, Any] | None = None


class ResponseOutputMessageContent(BaseModel):
    type: Literal["output_text"] = "output_text"
    text: str
    annotations: list[Any] = Field(default_factory=list)


class ResponseOutputMessage(BaseModel):
    type: Literal["message"] = "message"
    id: str | None = None
    status: Literal["completed"] = "completed"
    role: Literal["assistant"] = "assistant"
    content: list[ResponseOutputMessageContent] = Field(default_factory=list)


class ResponseUsage(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0


class CreateResponseBody(BaseModel):
    id: str  # response_id
    object: Literal["response"] = "response"
    created_at: int
    status: Literal["completed"] = "completed"
    model: str
    output: list[ResponseOutputMessage] = Field(default_factory=list)
    usage: ResponseUsage | None = None
    chat_id: str | None = None  # Extension: return session id for next request
    acp: dict[str, Any] | None = None


class DeletedResponse(BaseModel):
    id: str
    object: Literal["response"] = "response"
    deleted: Literal[True] = True


# ----- OpenAI Models API -----


class ModelObject(BaseModel):
    id: str
    object: Literal["model"] = "model"
    created: int
    owned_by: str = "acp"


class ListModelsResponse(BaseModel):
    object: Literal["list"] = "list"
    data: list[ModelObject]


# ----- OpenAI error -----


class OpenAIErrorBody(BaseModel):
    code: str | None = None
    message: str
    type: str | None = None
