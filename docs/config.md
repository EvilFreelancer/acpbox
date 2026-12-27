# Configuration

**acpbox** is configured via a YAML file and/or environment variables. Env overrides YAML. Use `config.example.yaml` as a template. Every option can be set via env; see `.env.example`.

## YAML structure

```yaml
acp:
  command: ["opencode", "acp"]
  env: {}
  workspace: "./workspace"
  # spawn_cwd: "."
  permission_policy: cancel
gateway:
  host: "0.0.0.0"
  port: 8080
  workers: 1
  threads: 1
  # request_log_file: "./logs/acpbox-traffic.jsonl"
```

## Fields

### `acp`

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `command` | list of strings | `["opencode", "acp"]` | Command to start the ACP agent (subprocess argv). Used for every request (including `GET /v1/models`); communication is over stdio. |
| `env` | map string -> string | `{}` | Extra environment variables for the ACP process. Merged over current env. |
| `workspace` | string | `./workspace` | Project directory for ACP `session/new` as `cwd` (resolved to absolute). Override with **`ACPBOX_ACP_WORKSPACE`**. Docker default `/workspace` (see Dockerfile). |
| `spawn_cwd` | string or null | `null` | Directory in the gateway's filesystem for starting the command. When unset, use the resolved workspace. |
| `permission_policy` | string | `cancel` | Cancel interactive ACP permission requests. `allow_once` selects a one-time approval if offered for the current session, otherwise cancels. Never selects persistent access. |

**Separate mount namespaces.** If the command starts a wrapper such as proot, set `ACPBOX_ACP_SPAWN_CWD=.` to launch it from the gateway's current directory. Set `ACPBOX_ACP_WORKSPACE=/workspace` to send `/workspace` to `session/new`, even when only the guest sees that directory. With a launch override, use an absolute guest path; ACPBox does not follow host symlinks for the session path. The wrapper must provide the mount. A missing launch directory still fails startup. The permissions API operates on host files only and cannot infer the agent type behind a wrapper.

**Upgrade note.** Previous releases sent a non-standard `allow_once` reply. The gateway has no confirmation UI. Keep `cancel` unless every incoming request is trusted; enabling `allow_once` can approve commands requested by the agent without a human check. This policy does not stop actions the agent performs without asking.

**Models:** The list of "models" in `GET /v1/models` is **not** configured here. The gateway gets it from the agent: it spawns the agent, calls `initialize` and `session/new`, and uses `modes.availableModes[].id` (e.g. OpenCode returns `plan`, `build`) as the model list.

**Agent config:** The gateway detects the agent type from `acp.command` and manages its native config file for runtime permission changes via `/v1/agent/*` endpoints. The config file location depends on the agent type and `acp.workspace`. See [api-mapping.md](api-mapping.md) for details.

### `gateway`

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `host` | string | `0.0.0.0` | Host to bind the gateway HTTP server. |
| `port` | integer | 8080 | Port for the gateway. |
| `workers` | integer | 1 | Uvicorn worker **processes** (minimum 1). One ACP agent process per worker. |
| `threads` | integer | 1 | Passed to **`uvicorn.run`** only if supported. Typical uvicorn ASGI builds have **no** `threads=` parameter (asyncio event loop per process). |
| `request_log_file` | string or null | `null` | Optional JSONL file path to log raw HTTP requests/responses (including SSE chunks) and raw ACP JSON-RPC messages (including tool calls, tool updates, and permission requests), correlated by `request_id`. Disabled when unset. |

**Sensitive diagnostic logs.** Use a private directory outside the workspace. On POSIX, the writer requires a regular file owned by the gateway user, mode `0600`, one link, and no symlinks in the path. It creates missing files with `0600`. Unsupported filesystems or permissions can prevent logging without stopping requests. Restrict access and arrange rotation and deletion. The logger masks the query string, authorization, proxy authorization, cookies, and `X-API-Key`. Paths, other headers, prompts, tool inputs and outputs can still contain secrets.

Logging is best effort. Capture stops at 64 KiB per HTTP body and a 16 KiB header budget. Look for `body_truncated`, `headers_truncated` and `payload_truncated` on incomplete records. Each worker queues at most 64 events. Under load or at shutdown the writer can drop records; it reports drops on close. These limits affect the log, not the HTTP stream.

## Environment variables

| Env var | Section | Description |
|---------|---------|-------------|
| `ACPBOX_CONFIG_PATH` | - | Path to YAML config. If empty or unset, no file is loaded. |
| `ACPBOX_ACP_COMMAND` | acp | JSON array of strings, e.g. `["opencode", "acp"]`. An empty value leaves the YAML command or default in effect. |
| `ACPBOX_ACP_ENV` | acp | JSON object for extra env. |
| `ACPBOX_ACP_WORKSPACE` | acp | Project directory for ACP `session/new` cwd. Default `./workspace`; Docker image and compose use `/workspace`. |
| `ACPBOX_ACP_SPAWN_CWD` | acp | Host launch directory. An empty value leaves YAML or the default in effect. |
| `ACPBOX_ACP_PERMISSION_POLICY` | acp | `cancel` or `allow_once`. |
| `ACPBOX_GATEWAY_HOST` | gateway | Host to bind. |
| `ACPBOX_GATEWAY_PORT` | gateway | Port. |
| `ACPBOX_GATEWAY_WORKERS` | gateway | Uvicorn worker process count. |
| `ACPBOX_GATEWAY_THREADS` | gateway | Used only if **`uvicorn.run`** in your environment accepts **`threads`**. |
| `ACPBOX_GATEWAY_REQUEST_LOG_FILE` | gateway | Optional JSONL file path for raw HTTP and raw ACP JSON-RPC traffic logging. Empty value is ignored. |

## Examples

**Minimal (env only):**

```bash
export ACPBOX_ACP_COMMAND='["opencode","acp"]'
export ACPBOX_ACP_WORKSPACE=./workspace
export ACPBOX_GATEWAY_PORT=8080
acpbox
```

**File + override:**

```bash
ACPBOX_CONFIG_PATH=config.yaml ACPBOX_GATEWAY_PORT=9090 python -m acpbox.main
```

**Docker Compose** (reads `.env`):

```bash
cp .env.example .env
docker compose up --build acpbox
```
