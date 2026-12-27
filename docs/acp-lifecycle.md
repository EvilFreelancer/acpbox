# ACP lifecycle

How the gateway talks to the ACP agent over stdio (no HTTP). **One ACP process per uvicorn worker** (started in lifespan, reused for all requests in that worker).

## One process per worker

The API runs under **uvicorn**. Each worker process has its own FastAPI app and its own lifespan. In lifespan the gateway starts **one** ACP agent subprocess (`asyncio.create_subprocess_exec(*acp.command, ...)`) and stores it in `app.state.runner`. With 8 workers you get 8 ACP binary instances. The process is not terminated after each request; it is reused for the next request in the same worker. On worker shutdown, the gateway calls `runner.stop()` to terminate the ACP process.

By default, the command starts in the resolved workspace. Set `acp.spawn_cwd` to an existing directory on the gateway host if the workspace exists only inside the agent's mount namespace. This applies to workers and the standalone helpers. `session/new` still uses `acp.workspace`.

ACP uses **stdio** only: the agent is launched as a subprocess and communication is JSON-RPC over stdin/stdout (newline-delimited). The gateway relies on the `agent-client-protocol` Python SDK for ACP schema models and helpers when constructing `session/prompt` content blocks, while the stdio transport remains a simple JSON-RPC loop in the gateway.

## Per-request flow (same process)

For each `POST /v1/chat/completions` or `POST /v1/responses` in that worker:

1. **Lock** – The runner uses an asyncio lock so only one request at a time uses the process (stdio is single-stream).
2. **Initialize** - At startup the worker offers `protocolVersion: 1` and includes `clientInfo` when package metadata is available. It rejects missing or incompatible versions. In v2 the prompt reply only acknowledges acceptance; this runner requires v1 completion semantics.
3. **Session** – Send `session/new` with `cwd` set to the configured **workspace** (`acp.workspace` / **`ACPBOX_ACP_WORKSPACE`**, default `./workspace`, Docker `/workspace`) and empty `mcpServers`; receive `sessionId`.
4. **Mode** - For a mode selector, send `session/set_config_option` with the advertised `configId` and selected `value`. Legacy agents use `session/set_mode` with `modeId`. For either list, reject unlisted values before prompting (400 `invalid_input`). The fallback agent name is not a mode and needs no setter.
5. **Prompt** – Send `session/prompt` with `sessionId` and prompt content blocks (from OpenAI messages). Read messages from stdout until the `session/prompt` response:
   - Accept only updates for this `sessionId`. Append text from `agent_message_chunk` to the reply. Pass other updates, including non-text content, to the SSE or summary layer.
   - On `session/request_permission`: return `{"outcome":{"outcome":"cancelled"}}` by default. With `acp.permission_policy: allow_once`, select the offered `allow_once` option by its `optionId` only for the current session. If no such option is available, cancel.
6. **Result** - Require a `stopReason` on the prompt reply. On timeout or early stream closure, send the `session/cancel` notification and wait briefly for the final reply with permission grants disabled.
7. **Cleanup** - If `agentCapabilities.sessionCapabilities.close` is an object, attempt `session/close` even after an error. This releases active resources without deleting history. An unknown session (`-32002`) counts as closed. Cleanup errors are logged without replacing the original result.

A timeout bounds each write and the wait for the next matching response or active update, including callback replies. Cancellation and closing each have a separate deadline capped at two seconds. Oversized lines are discarded through the delimiter under the read deadline.

Every outbound request reserves a fresh id before writing. Incoming requests have an independent id space. Unsupported methods receive `-32601`; unknown notifications get no reply. Outside an active prompt all permission requests are cancelled, even with `allow_once`.

Agent stderr defaults to `inherit`; `pipe` forwards lines and `devnull` discards them.

## Agent permissions

The gateway manages the agent's permissions through its native config file (e.g. `opencode.json` for OpenCode, `.claude/settings.json` for Claude). Changes made via `PUT/PATCH /v1/agent/permissions` are written to disk. When changes take effect depends on the agent. A fresh session does not restart the process. For `agy`, see [deployment](deployment.md#antigravity-cli-agy).

## GET /v1/models

When `agentCapabilities.sessionCapabilities.options` is an object, the worker sends `session/options` with the workspace `cwd` and creates no session. Otherwise it uses `session/new` with the same cleanup as a turn.

The first usable `select` with `category: "mode"` (or `id: "mode"` without a category) supplies the mode ids, including values inside groups. Without a usable selector, ACPBox reads `modes.availableModes[].id`, then falls back to `agentInfo.name` or `"default"`. Agent failures return 503.

## Shutdown

When the worker shuts down (e.g. uvicorn receives SIGTERM), the lifespan context exits and the gateway calls `runner.stop()`: it sends SIGTERM to the ACP process, then SIGKILL if it does not exit within a few seconds.
