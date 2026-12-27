"""Configuration loaded from YAML file and environment variables."""

import json
import os
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, field_validator


AcpStderrMode = Literal["inherit", "pipe", "devnull"]


def load_yaml_config(path: Path) -> dict[str, Any]:
    """Load YAML file into a dict. Returns {} if file does not exist."""
    if not path.exists():
        return {}
    with open(path) as f:
        return yaml.safe_load(f) or {}


def _parse_list_from_env(v: list[str] | str) -> list[str]:
    """Parse list from env (JSON array string) or return as-is."""
    if isinstance(v, str):
        return json.loads(v)
    return v


def _parse_dict_from_env(v: dict[str, str] | str) -> dict[str, str]:
    """Parse dict from env (JSON object string) or return as-is."""
    if isinstance(v, str):
        return json.loads(v) if v.strip() else {}
    return v


class AcpConfig(BaseModel):
    """ACP agent process settings (stdio). Overridable via ACPBOX_ACP_* env."""

    command: list[str] = Field(
        default_factory=lambda: ["opencode", "acp"],
        description="Command to start the ACP agent (list of strings). Env: ACPBOX_ACP_COMMAND as JSON array.",
    )
    env: dict[str, str] = Field(
        default_factory=dict,
        description="Extra env for ACP process. Env: ACPBOX_ACP_ENV as JSON object.",
    )
    workspace: str = Field(
        default="./workspace",
        description="Directory passed as cwd to ACP session/new (resolved to absolute). Env: ACPBOX_ACP_WORKSPACE.",
    )
    spawn_cwd: str | None = Field(
        default=None,
        description="Host directory to launch the agent in. Defaults to workspace. Env: ACPBOX_ACP_SPAWN_CWD.",
    )
    permission_policy: Literal["cancel", "allow_once"] = Field(
        default="cancel",
        description="How to answer ACP confirmation requests. Env: ACPBOX_ACP_PERMISSION_POLICY.",
    )
    stderr: AcpStderrMode = Field(
        default="inherit",
        description=(
            "Child process stderr: inherit (same as gateway, typical Docker stderr), "
            "pipe (read and forward to container streams), devnull (discard). Env: ACPBOX_ACP_STDERR."
        ),
    )
    stderr_pipe_split: bool = Field(
        default=False,
        description=(
            "Only when stderr is pipe: send error-like lines to process stderr, other lines to stdout. "
            "Env: ACPBOX_ACP_STDERR_PIPE_SPLIT (1/true/yes)."
        ),
    )


class GatewayConfig(BaseModel):
    """Gateway HTTP server settings. Overridable via ACPBOX_GATEWAY_* env."""

    host: str = Field(default="0.0.0.0", description="Host to bind. Env: ACPBOX_GATEWAY_HOST.")
    port: int = Field(default=8080, ge=1, le=65535, description="Port for the gateway. Env: ACPBOX_GATEWAY_PORT.")
    workers: int = Field(
        default=1,
        ge=1,
        description="Uvicorn worker processes (one ACP subprocess per worker). Env: ACPBOX_GATEWAY_WORKERS.",
    )
    threads: int = Field(
        default=1,
        ge=1,
        description=(
            "Forwarded to uvicorn.run only if that release defines a matching parameter "
            "(today ASGI uvicorn uses asyncio, not an OS thread pool). Env: ACPBOX_GATEWAY_THREADS."
        ),
    )
    request_log_file: str | None = Field(
        default=None,
        description=(
            "Optional JSONL file path to log raw HTTP requests/responses and raw ACP JSON-RPC traffic "
            "(including tool calls). Env: ACPBOX_GATEWAY_REQUEST_LOG_FILE."
        ),
    )

    @field_validator("request_log_file", mode="before")
    @classmethod
    def _normalize_request_log_file(cls, v: Any) -> Any:
        if isinstance(v, str):
            stripped = v.strip()
            return stripped or None
        return v


class Config(BaseModel):
    """Root configuration: ACP + Gateway, with optional YAML file and env overrides."""

    acp: AcpConfig = Field(default_factory=AcpConfig)
    gateway: GatewayConfig = Field(default_factory=GatewayConfig)

    @classmethod
    def load(cls, config_path: str | Path | None = None) -> "Config":
        """
        Load config from optional YAML file and environment.
        Env vars take precedence over YAML.
        """
        path_str: str | None
        if config_path is not None:
            path_str = str(config_path)
        else:
            path_str = os.environ.get("ACPBOX_CONFIG_PATH") or os.environ.get("CONFIG_PATH")

        path = Path(path_str).resolve() if path_str else None
        yaml_data = load_yaml_config(path) if path else {}

        acp_data: dict[str, Any] = dict(yaml_data.get("acp", {}) or {})
        gateway_data: dict[str, Any] = dict(yaml_data.get("gateway", {}) or {})

        def _env_get(*names: str) -> str | None:
            for n in names:
                if n in os.environ:
                    return os.environ.get(n)
            return None

        # ACP overrides
        acp_command_raw = _env_get("ACPBOX_ACP_COMMAND", "ACP_COMMAND")
        if acp_command_raw is not None:
            if acp_command_raw.strip():
                acp_data["command"] = _parse_list_from_env(acp_command_raw)

        acp_env_raw = _env_get("ACPBOX_ACP_ENV", "ACP_ENV")
        if acp_env_raw is not None:
            acp_data["env"] = _parse_dict_from_env(acp_env_raw)

        acp_workspace_raw = _env_get("ACPBOX_ACP_WORKSPACE", "ACP_WORKSPACE")
        if acp_workspace_raw is not None:
            acp_data["workspace"] = acp_workspace_raw

        for field in ("spawn_cwd", "permission_policy"):
            value = _env_get(f"ACPBOX_ACP_{field.upper()}", f"ACP_{field.upper()}")
            if value and value.strip():
                acp_data[field] = value.strip()

        acp_stderr_raw = _env_get("ACPBOX_ACP_STDERR", "ACP_STDERR")
        if acp_stderr_raw is not None and str(acp_stderr_raw).strip():
            acp_data["stderr"] = str(acp_stderr_raw).strip().lower()

        acp_stderr_split_raw = _env_get("ACPBOX_ACP_STDERR_PIPE_SPLIT", "ACP_STDERR_PIPE_SPLIT")
        if acp_stderr_split_raw is not None and str(acp_stderr_split_raw).strip():
            v = str(acp_stderr_split_raw).strip().lower()
            acp_data["stderr_pipe_split"] = v in ("1", "true", "yes", "on")

        # Gateway overrides
        gateway_host_raw = _env_get("ACPBOX_GATEWAY_HOST", "GATEWAY_HOST")
        if gateway_host_raw is not None:
            gateway_data["host"] = gateway_host_raw

        gateway_port_raw = _env_get("ACPBOX_GATEWAY_PORT", "GATEWAY_PORT")
        if gateway_port_raw is not None and gateway_port_raw.strip():
            gateway_data["port"] = int(gateway_port_raw)

        gateway_workers_raw = _env_get("ACPBOX_GATEWAY_WORKERS", "GATEWAY_WORKERS")
        if gateway_workers_raw is not None and gateway_workers_raw.strip():
            gateway_data["workers"] = int(gateway_workers_raw)

        gateway_threads_raw = _env_get("ACPBOX_GATEWAY_THREADS", "GATEWAY_THREADS")
        if gateway_threads_raw is not None and gateway_threads_raw.strip():
            gateway_data["threads"] = int(gateway_threads_raw)

        gateway_request_log_file_raw = _env_get(
            "ACPBOX_GATEWAY_REQUEST_LOG_FILE",
            "GATEWAY_REQUEST_LOG_FILE",
        )
        if gateway_request_log_file_raw is not None and gateway_request_log_file_raw.strip():
            gateway_data["request_log_file"] = gateway_request_log_file_raw.strip()

        return cls(acp=AcpConfig(**acp_data), gateway=GatewayConfig(**gateway_data))
