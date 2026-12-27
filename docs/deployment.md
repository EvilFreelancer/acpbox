# Deployment

## Recovering a release

On each push to `main`, **Tag release on merge** checks the pushed SHA against merged PRs in the GitHub API. It tags the commit and calls both publishers only when the SHA matches a PR merged into `main`, including a PR from a fork. Direct pushes without a matching PR skip the release. A failed API lookup stops the workflow before tagging.

If tagging failed, check the tip of `main` before running **Tag release on merge** manually on `main`. It tags the selected commit only if it has no release tag. If the tag already exists, run only the failed publisher (**Publish to PyPI** or **Publish to Docker Hub**) from `main` and enter the existing tag, for example `v0.2.3`. Both publishers require the tagged commit to be on `main`. Docker updates `latest`, major and minor aliases only for the newest release in each series.

## Docker image (acpbox only)

Build from the repository root:

```bash
docker build -t acpbox .
```

Optional env `AGENTS` installs ACP binaries at container startup (comma-separated, case-insensitive)

- `opencode` - official install script from [opencode.ai/install](https://opencode.ai/install), binary under `/home/user/.opencode/bin`
- `cursor` - official script from [cursor.com/install](https://cursor.com/install), `agent` under `/home/user/.local/bin`
- `claude` - installs `claude-agent-acp` (ACP adapter for Claude Agent SDK) via npm package `@agentclientprotocol/claude-agent-acp` into `/usr/local/bin`
- `codex` - installs `codex` (Codex CLI) via npm package `@openai/codex` and `codex-acp` (ACP adapter for Codex CLI) via npm package `@zed-industries/codex-acp` into `/usr/local/bin`
- `agy` - official install script from [antigravity.google/cli/install.sh](https://antigravity.google/cli/install.sh) (`curl -fsSL https://antigravity.google/cli/install.sh | bash`), installs `agy` under `/home/user/.local/bin`

The image runs **acpbox** as user **`user`** (UID 1000, GID 1000); agents install into that home directory. Examples:

```bash
docker run --rm -e AGENTS=opencode acpbox
docker run --rm -e AGENTS=cursor acpbox
docker run --rm -e AGENTS=claude acpbox
docker run --rm -e AGENTS=codex acpbox
docker run --rm -e AGENTS=agy -e ACPBOX_ACP_COMMAND='["agy","acp"]' acpbox
docker run --rm -e AGENTS=opencode,cursor acpbox
docker run --rm -e AGENTS=opencode,claude acpbox
docker run --rm -e AGENTS=opencode,codex acpbox
```

With Docker Compose, set `AGENTS` in `.env` to install missing agent binaries at container startup. At **runtime**, set `ACPBOX_ACP_COMMAND` to match, e.g. `["opencode","acp"]`, `["agent","acp"]`, `["claude-agent-acp"]`, `["codex-acp"]`, or `["agy","acp"]`, and provide credentials as required by each agent.

If `AGENTS` is empty, the image contains only the Python **acpbox** package and its system dependencies; install an agent in a derived image, set `AGENTS`, or bind-mount a binary.

The Dockerfile runs **`pip install .`** (includes **uvicorn**), copies the repository, and sets **CMD** to **`acpbox`**, which calls **`uvicorn`** from **`acpbox.main.run`**. Override config with `ACPBOX_CONFIG_PATH` or env vars. **One ACP process per worker** - set **`ACPBOX_GATEWAY_WORKERS`** (or **`gateway.workers`** in YAML) for N parallel ACP processes.

## Adding your own ACP agent in the same container

**acpbox** talks to the ACP agent over **stdio**. Each **uvicorn worker** starts one ACP process in lifespan and reuses it for all requests. The image must include the agent binary or interpreter.

Example pattern:

1. Use the **acpbox** image as base, or a Python image with **acpbox** and your ACP agent installed.
2. Set `acp.command` (or `ACPBOX_ACP_COMMAND`) to the agent command, e.g. `["opencode", "acp"]` or `["python", "-m", "my_agent"]`.
3. Set `acp.env` and optionally `acp.workspace` (**`ACPBOX_ACP_WORKSPACE`**) if needed.
4. The list of models in `GET /v1/models` comes from the agent (session/new -> modes.availableModes), not from config.
5. Run **acpbox** as the container CMD (image default). Set **`ACPBOX_GATEWAY_WORKERS=N`** (or **`gateway.workers`**) for N ACP binary instances.

Example Dockerfile (**acpbox** + OpenCode ACP in one image):

```dockerfile
FROM python:3.11-slim
WORKDIR /app

COPY pyproject.toml README.md LICENSE ./
COPY acpbox ./acpbox
RUN pip install --no-cache-dir .

# ACP agent (e.g. opencode)
RUN npm install -g opencode  # or install your agent

EXPOSE 8080

CMD ["acpbox"]
```

Example `config.yaml`:

```yaml
acp:
  command: ["opencode", "acp"]
  env: {}
  workspace: "./workspace"
gateway:
  host: "0.0.0.0"
  port: 8080
  workers: 1
```

## Docker Compose

Use the root `docker-compose.yaml`. Copy `.env.example` to `.env` and set variables:

```bash
cp .env.example .env
docker compose up --build acpbox
```

All options (`ACPBOX_CONFIG_PATH`, `ACPBOX_ACP_*`, `ACPBOX_GATEWAY_*`) can be set in `.env`.

The compose file mounts **`./workspace` from the host to `/workspace` in the container** and sets **`ACPBOX_ACP_WORKSPACE=/workspace`** so ACP `session/new` uses that directory as the agent project root. The repo `workspace/` directory ships a `.gitignore` (`*`, `!.gitignore`) so the folder can be tracked in git without committing local project files. The Dockerfile creates `/workspace` at build time and sets **`ENV ACPBOX_ACP_WORKSPACE=/workspace`** for non-Compose runs.

## Bind-mounting agent data (Compose)

The **acpbox** container runs as **`user`** (UID 1000, GID 1000), so in-container paths for agent data (OpenCode, Cursor, Antigravity CLI) are under `/home/user`.

### OpenCode

| On the host (typical Linux) | In the container | Purpose |
|-----------------------------|------------------|---------|
| `~/.config/opencode` | `/home/user/.config/opencode` | Global config (for example `opencode.json`, editor-related settings). Match `OPENCODE_CONFIG_DIR` if you override it on the host. |
| `~/.local/share/opencode` | `/home/user/.local/share/opencode` | Provider auth (`auth.json`), sessions, caches. See OpenCode docs for `opencode auth login`. |

1. In `.env`, set absolute paths, for example `OPENCODE_CONFIG_HOST=/home/you/.config/opencode` and `OPENCODE_DATA_HOST=/home/you/.local/share/opencode`.
2. Uncomment the matching lines under `volumes` in `docker-compose.yaml`.
3. Use `:ro` on the config mount if the container must not change your global config; keep the data mount **read-write** if providers refresh tokens.

The OpenCode binary in the image lives under `/home/user/.opencode/bin`, so these mounts do not replace the CLI.

### Cursor Agent

| Method | Notes |
|--------|-------|
| **`CURSOR_API_KEY` in `.env`** | Best default for Docker. Passed into the container via `env_file` and the `environment` section in `docker-compose.yaml`. See Cursor CLI [authentication](https://docs.cursor.com/en/cli/reference/authentication) and [headless](https://cursor.com/docs/cli/headless) docs. |
| **Bind-mount `~/.cursor`** | Optional. Host path → `/home/user/.cursor` in the container. Useful for `mcp.json`, rules, or when you rely on **`agent login`** on the host instead of an API key. Set `CURSOR_DOT_CURSOR_HOST` in `.env`, uncomment the volume in `docker-compose.yaml`. Use read-write if the CLI must update auth files. |

**Do not** bind-mount the host directory `~/.local/share/cursor-agent` onto `/home/user/.local/share/cursor-agent` when the Cursor CLI is **installed inside the image**. The Dockerfile install layout places the agent binary and versioned files there; a host mount would hide that tree and break the `agent` entrypoint.

### Antigravity CLI (`agy`)

The optional installer downloads and runs a vendor script at startup. The script can change and currently requires glibc on Linux, not Alpine/musl. For reproducible deployments, supply a verified binary in the image instead.

- Use `agy login` (or `agy login --no-browser`) and verify `agy login --status` as the user running the agent.
- For Docker, bind-mount host `~/.gemini` into `/home/user/.gemini` (read-write so OAuth tokens can refresh) and set `ACPBOX_ACP_COMMAND='["agy","acp"]'`.

The [CLI](https://antigravity.google/docs/cli/reference/) reads `~/.gemini/antigravity-cli/settings.json` by default. ACPBox edits a separate file under the workspace and never writes to the global profile. To use the workspace file, first create it with trusted settings, then pass its absolute path through `--settings`, for example `ACPBOX_ACP_COMMAND='["agy","acp","--settings","/workspace/.gemini/antigravity-cli/settings.json"]'`. Restart workers after changes. Do not load settings from an untrusted checkout. The adapter requires POSIX directory operations and advisory locking.

## Environment variables in the container

- **ACPBOX_CONFIG_PATH** – Path to YAML inside the container (e.g. `/app/config.yaml`). If empty, no config file is loaded.
- **ACPBOX_ACP_COMMAND**, **ACPBOX_ACP_ENV**, **ACPBOX_ACP_WORKSPACE** – ACP agent command, env, project directory for `session/new` (ACP `cwd`).
- **CURSOR_API_KEY** – Optional. Cursor Agent API key for headless use inside the container.
- **GATEWAY_HOST**, **GATEWAY_PORT** – Gateway bind address and port.
- **ACPBOX_GATEWAY_WORKERS**, **ACPBOX_GATEWAY_THREADS** – Uvicorn worker processes and optional **`threads=`** when supported (see [config.md](config.md)).
- **ACPBOX_GATEWAY_REQUEST_LOG_FILE** – Optional. Path to a JSONL file recording correlated raw HTTP requests/responses and ACP JSON-RPC traffic (see [config.md](config.md)).
