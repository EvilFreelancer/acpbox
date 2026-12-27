# API mapping

How each OpenAI-compatible endpoint is implemented using ACP over stdio.

## Models (OpenAI) <- agent modes

OpenAI `model` selects an **agent operating mode** (e.g. `plan` or `build`), not the `model` category of ACP configuration. The worker prefers the values of the `mode` selector in `configOptions`, then legacy `modes.availableModes[].id`, then `agentInfo.name` or `"default"`. Chat (including SSE) and Responses reject a `model` outside a non-empty advertised mode list with HTTP 400 `invalid_input` before sending the prompt. See [mode discovery](acp-lifecycle.md#get-v1models).

| OpenAI | Gateway | Notes |
|--------|---------|--------|
| `GET /v1/models` | Worker -> `session/options` if supported, else `session/new` | Returns `data` = list of `{ id: modeId, object: "model", created, owned_by: "acp" }`. 503 if agent fails. |
| `GET /v1/models/{model}` | Same | If `model` is in the agent's mode list (including a fallback when needed), return one model object; else 404. |

## Chat Completions (stateless)

| OpenAI | ACP (stdio) | Notes |
|--------|-------------|--------|
| `POST /v1/chat/completions` | Worker -> `session/new` -> optional mode selection -> `session/prompt` | `session/new` **`cwd`** comes from **`ACPBOX_ACP_WORKSPACE`** / `acp.workspace` (default `./workspace`, Docker `/workspace`). `messages` -> ACP prompt content blocks. Reply from `session/update` agent_message_chunk -> assistant `content`. |

**Request mapping (messages -> ACP prompt):**

- Messages are converted to one or more ACP `ContentBlock` values from the Python SDK. The gateway constructs `acp.schema.TextContentBlock` (compatible with `agent-client-protocol>=1.0.0`) so the resulting JSON matches the official ACP schema.
- System/user/assistant/developer messages are concatenated into a single text block of the form `"role: content"` separated by blank lines.
- Multi-turn tool history is preserved in the prompt: `assistant` messages with `tool_calls` (even when `content` is `null`) are serialized as `assistant (tool_call id=<id>): <name>(<arguments>)`, and `role: "tool"` messages are serialized as `tool (tool_call_id=<id>[, name=<name>]): <content>`.

**Client-side tool calling (`tools` / `tool_choice`):**

- When `tools` is non-empty and `tool_choice` is not `"none"`, the gateway prepends an OpenAI tool-bridge instruction block containing the declared tool schemas inside `<available_tools>...</available_tools>` and the active `tool_choice` policy (`"auto"`, `"required"`, or a forced `{"type": "function", "function": {"name": "..."}}`). If `metadata.model` is set, the `model: <value>` line stays first.
- The ACP agent emits external tool calls as `<acpbox_tool_call>{"name": "<tool_name>", "arguments": {...}}</acpbox_tool_call>` blocks. Only allowed tool names are accepted (all declared `tools`, narrowed to the forced function when `tool_choice` specifies one); valid tagged blocks for disallowed tools are stripped from assistant content in both streaming and non-streaming modes. If `tool_choice` forces a function name not declared in `tools`, the gateway returns **400** (`invalid_input`).
- **Non-stream (`stream: false`):** Matched tool-call blocks are parsed into `choices[0].message.tool_calls` (`id`, `type: "function"`, `function: { name, arguments }`), stripped from `choices[0].message.content` (becoming `null` if no prose remains), and `choices[0].finish_reason` is set to `"tool_calls"`. When no tool calls are emitted, `tool_calls` is omitted from `choices[0].message`.
- **Streaming (`stream: true`):** An incremental parser streams plain text immediately while buffering only potential `<acpbox_tool_call>` prefixes/blocks until the parser can distinguish calls from ordinary text. Each parsed call is emitted as a chunk with `choices[0].delta.tool_calls: [{"index": N, "id", "type": "function", "function": {"name", "arguments"}}]` and the terminal chunk sets `finish_reason: "tool_calls"`.
- `required` and forced choices need at least one declared tool (400 `invalid_input` otherwise). If the agent fails to produce a permitted call, the gateway returns 503 `server_error` or, after SSE starts, an `error` event followed by `[DONE]`. Invalid choices, invalid function names and unsupported `strict: true` fail request validation (422).
- Arguments must decode to a JSON object with finite numbers. The parser preserves malformed or unfinished blocks as text. It treats inline backticks, fenced examples and lines quoted with `>` as text. Pending calls and post-call whitespace are each limited to 1,048,576 characters; overflow is emitted as text. These checks do not implement a full Markdown grammar or prevent prompt injection. Clients must validate arguments against their own schemas and authorize each action before executing it. ACPBox does not execute client functions. The prompt cannot disable the agent's own tools; enforce that policy in the agent or sandbox.
- When `tools` is omitted/empty with no required choice or `tool_choice` is `"none"`, no bridge instructions are added, `<acpbox_tool_call>` tags are not parsed, and streaming uses zero buffering.

**Chat finish reasons (JSON and SSE):** `max_tokens` and `max_turn_requests` map to `length`; `refusal` maps to `content_filter`; `end_turn`, `cancelled` and unknown strings map to `stop`. Parsed client tool calls take precedence (`tool_calls`).

**Non-stream response:** Aggregated text from `session/update` (agent_message_chunk) becomes the assistant message. One choice, `finish_reason` from ACP `stopReason`. `usage` is zero. ACP v1 `usage_update` reports context occupancy, not input/output token counts for the turn. The JSON body may include **`acp`**: `{ "steps": [ ... ] }` where each step is either `{ "type": "reasoning", "text": "<merged agent_thought_chunk text in order>" }` or `{ "type": "command", "tool_call_id", "title", "kind", "status", "command", "description", "output", "exit_code" }` (one row per tool, fields merged from `tool_call` / `tool_call_update`). Streaming noise such as `usage_update`, mode updates, and `plan` is omitted. Omitted or null when there are no steps.

**Streaming (`stream: true`):** Response `Content-Type: text/event-stream`. Each line is `data: ` + JSON object with `object: "chat.completion.chunk"`, same `id` for the request, then a terminal `data: [DONE]`. The gateway maps each text `agent_message_chunk` for this session to a chunk with `choices[0].delta.content`. Additional ACP `session/update` kinds (`tool_call`, `tool_call_update`, `agent_thought_chunk`, `plan`, and other variants) are forwarded as separate chunk objects with an empty `choices[0].delta` and an **`acp`** object: `{ "sessionId", "update" }` where **`update`** is the ACP payload (includes **`sessionUpdate`**). Standard OpenAI clients can ignore **`acp`**; curl and custom UIs can show agent progress. The first text delta may be preceded by **`acp`**-only chunks. The first delta with assistant text may include `role: assistant` only; the last chunk has `choices[0].finish_reason` (ACP `end_turn` maps to `stop`). If `session/prompt` fails before the first chunk, the server returns **503** with the usual JSON error body (same as non-stream). After streaming starts, a transport error produces an OpenAI `error` event followed by `data: [DONE]` instead of a successful finish chunk.

**Limitations:** `/v1/responses` does not support streaming. Only `/v1/chat/completions` honors `stream`.

## Responses (stateful)

| OpenAI | ACP (stdio) | Notes |
|--------|-------------|--------|
| `POST /v1/responses` | Same as chat (same workspace `cwd` for `session/new`) | Optional `chat_id` is stored and returned for client continuity; each HTTP request still opens a new ACP session on the same process. |
| `DELETE /v1/responses/{response_id}` | Gateway only | Removes response from session store; returns `{ id, object: "response", deleted: true }`. |
| `GET /v1/responses/{response_id}` | - | Not implemented (501). |
| `DELETE /v1/sessions/{chat_id}` | Gateway only | Extension: deletes all response_ids for that session. |

**Request mapping:** `input` (string or list of items) -> ACP prompt content blocks (same as chat).

**Response:** Same as chat: aggregated text -> `output[].content[].text`, plus `id`, `chat_id`, `usage`, and optional **`acp`** (same `steps` summary as chat non-stream).

## Agent Config (permissions management)

The gateway detects the agent type from `acp.command` and manages its native config file. The API reports file contents, not the effective policy of a running process. Reload behavior depends on the agent.

### Agent detection

| Command binary | Agent type | Config file |
|----------------|-----------|-------------|
| `opencode` | opencode | `{workspace}/opencode.json` |
| `claude-agent-acp` | claude | `{workspace}/.claude/settings.json` |
| `codex-acp` | codex | `{workspace}/codex.json` |
| `agent` | cursor | `{workspace}/.cursor/settings.json` |
| `agy` | agy | `{workspace}/.gemini/antigravity-cli/settings.json` |

If the binary is not recognised, agent config endpoints return 501.

### `GET /v1/agent`

Returns agent metadata.

```json
{
  "agent_type": "opencode",
  "config_path": "/workspace/opencode.json",
  "writable": true,
  "known_permissions": ["read", "edit", "bash", "glob", "grep", "list", "task",
    "external_directory", "lsp", "skill", "todowrite", "question",
    "webfetch", "websearch", "codesearch", "doom_loop"],
  "allowed_values": ["allow", "deny", "ask"]
}
```

The `writable` field is `false` when the config file or its parent directory is read-only. When `writable` is `false`, write endpoints (PUT, PATCH) return **403** with `config_not_writable`.

### `GET /v1/agent/permissions`

Returns current permissions from the agent's config file.

```json
{
  "agent_type": "opencode",
  "writable": true,
  "permissions": {
    "read": "allow",
    "edit": "deny",
    "bash": "deny"
  }
}
```

If the config file does not exist, `permissions` is `{}`.

### `PUT /v1/agent/permissions`

Replace permissions entirely. Accepts `preset` and/or explicit `permissions`. If both are given, the preset is applied first, then explicit values are merged on top.

**Presets:**

| Preset | Effect |
|--------|--------|
| `allow_all` | All known permissions set to `allow` |
| `deny_all` | All known permissions set to `deny` |
| `ask_all` | All known permissions set to `ask` (OpenCode and Antigravity CLI `agy`) |

Codex also supports agent-specific presets: `suggest`, `auto-edit`, `full-auto` (maps to its `approval_mode`).

**Examples:**

Lock everything down:

```json
{"preset": "deny_all"}
```

Deny all but allow specific tools (e.g. Atlassian MCP):

```json
{"preset": "deny_all", "permissions": {"atlassian_*": "allow"}}
```

Set explicit permissions without a preset:

```json
{"permissions": {"read": "allow", "edit": "allow", "bash": "deny"}}
```

**Response:** same shape as GET, with the full permissions state after the change.

**Errors:**
- 403 `config_not_writable` - config file is read-only
- 422 `empty_request` - neither preset nor permissions provided
- 422 `invalid_preset` - unknown preset name
- 422 `invalid_permission_value` - value not in `allowed_values`

### `PATCH /v1/agent/permissions`

Partial update: merge into existing permissions. Keys not mentioned are left unchanged.

```json
{"permissions": {"read": "allow", "bash": "allow"}}
```

**Response:** same shape as GET, with the full permissions state after the merge.

### Native config formats

The API uses a flat `{key: value}` permission format. Each adapter translates to the agent's native format:

**OpenCode** (`opencode.json`): direct match, `"permission"` key with flat map.

```json
{
  "permission": {
    "read": "allow",
    "edit": "deny",
    "atlassian_*": "allow"
  }
}
```

**Claude** (`.claude/settings.json`): translated to allow/deny lists.

```json
{
  "permissions": {
    "allow": ["Bash", "Read"],
    "deny": ["WebFetch"]
  }
}
```

Pattern permissions like `Bash(git *)` are preserved as-is in the key.

**Codex** (`codex.json`): flat map plus optional `approval_mode` when using codex-specific presets.

```json
{
  "approval_mode": "full-auto",
  "permission": {
    "read": "allow",
    "write": "allow",
    "bash": "allow",
    "network": "allow"
  }
}
```

**Antigravity CLI** (`.gemini/antigravity-cli/settings.json`): translated to `allow`, `ask`, and `deny` lists with `action(target)` rules.

```json
{
  "permissions": {
    "allow": ["command(git *)", "read_file(*)"],
    "ask": ["command(*)"],
    "deny": ["command(rm -rf)"]
  }
}
```

For `agy`, explicitly load the workspace file with `--settings` and restart workers after edits. See [deployment](deployment.md#antigravity-cli-agy). Standard presets include `unsandboxed(*)`. The adapter rejects symlink paths and serializes updates across gateway workers. Protect `/v1/agent/*` from untrusted callers.

Pattern rules like `command(git *)`, `write_file(src/)`, `read_file(.env)`, and `mcp(linter/*)` are preserved as-is in the key. When a rule appears in multiple lists on disk, native precedence (`deny` > `ask` > `allow`) applies.

Non-permission keys in the config file (model, provider, mcp, etc.) are always preserved when writing.

## Error format

- ACP stdio errors (e.g. from `AcpStdioError`) are mapped to 503 with OpenAI-style body.
- Validation errors (empty messages) -> 400.
- Agent config write errors -> 403 (read-only) or 500 (I/O failure).
- Response body is always OpenAI-style: `{ "error": { "code", "message", "type" } }`.
