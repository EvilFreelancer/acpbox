"""Antigravity CLI agent config adapter - manages .gemini/antigravity-cli/settings.json in workspace."""

import json
import os
import stat
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from typing import Any
from uuid import uuid4

from .base import AgentConfigAdapter

KNOWN_PERMISSIONS = [
    "read_file(*)",
    "write_file(*)",
    "command(*)",
    "read_url(*)",
    "execute_url(*)",
    "mcp(*)",
    "unsandboxed(*)",
]

ALLOWED_VALUES = ["allow", "deny", "ask"]


class AgyAdapter(AgentConfigAdapter):
    """
    Antigravity CLI stores permissions as three lists in .gemini/antigravity-cli/settings.json:

        {"permissions": {"allow": ["command(git)", "read_file(*)"], "ask": ["command(*)"], "deny": ["command(rm -rf)"]}}

    This adapter normalises them to flat {rule: value} dicts and back.
    When a rule appears in multiple lists, native precedence (deny > ask > allow) wins.
    Pattern keys like "command(git *)" or "mcp(linter/*)" are preserved verbatim.
    """

    agent_type = "agy"

    @property
    def config_path(self) -> Path:
        return self.workspace / ".gemini" / "antigravity-cli" / "settings.json"

    @property
    def is_writable(self) -> bool:
        p = self.config_path
        if any(part.is_symlink() for part in (self.workspace, p.parent.parent, p.parent, p)):
            return False
        return super().is_writable and (not p.parent.exists() or os.access(p.parent, os.W_OK))

    @contextmanager
    def _directory(self, *, write: bool = False) -> Iterator[int]:
        # Pin every directory so a symlink swap cannot redirect a subsequent operation.
        flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
        with ExitStack() as stack:
            fd = os.open(self.workspace, flags)
            stack.callback(os.close, fd)
            for name in self.config_path.parent.relative_to(self.workspace).parts:
                if write:
                    with suppress(FileExistsError):
                        os.mkdir(name, 0o700, dir_fd=fd)
                fd = os.open(name, flags, dir_fd=fd)
                stack.callback(os.close, fd)
            if write:
                import fcntl

                # The directory inode survives atomic replacement of settings.json.
                fcntl.flock(fd, fcntl.LOCK_EX)
            yield fd

    def _read(self, directory: int) -> dict[str, Any]:
        try:
            fd = os.open(self.config_path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        except FileNotFoundError:
            return {}
        with os.fdopen(fd, encoding="utf-8") as f:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError("Expected a regular settings file")
            try:
                config = json.load(f)
            except ValueError as exc:
                raise OSError("Invalid settings JSON") from exc
        if not isinstance(config, dict):
            raise OSError("Expected a settings object")
        self._lists_to_dict(config.get("permissions"))
        return config

    def read_config(self) -> dict[str, Any]:
        try:
            with self._directory() as directory:
                return self._read(directory)
        except FileNotFoundError:
            return {}

    def _write(self, directory: int, config: dict[str, Any]) -> None:
        name = f".settings-{uuid4().hex}.tmp"
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(config, f, indent=2, ensure_ascii=False, allow_nan=False)
                f.write("\n")
            os.replace(name, self.config_path.name, src_dir_fd=directory, dst_dir_fd=directory)
        except BaseException:
            with suppress(FileNotFoundError):
                os.unlink(name, dir_fd=directory)
            raise

    def write_config(self, config: dict[str, Any]) -> None:
        with self._directory(write=True) as directory:
            self._read(directory)
            self._write(directory, config)

    @staticmethod
    def _lists_to_dict(section: dict[str, Any] | None) -> dict[str, str]:
        if section is None:
            return {}
        if not isinstance(section, dict):
            raise OSError("Expected a permissions object")
        result: dict[str, str] = {}
        for decision in ("allow", "ask", "deny"):
            rules = section.get(decision)
            if rules is None:
                continue
            if not isinstance(rules, list) or not all(isinstance(rule, str) for rule in rules):
                raise OSError(f"Expected a list of strings in permissions.{decision}")
            for rule in rules:
                result[rule] = decision
        return result

    @staticmethod
    def _dict_to_lists(perms: dict[str, str]) -> dict[str, list[str]]:
        invalid = [v for v in perms.values() if v not in ALLOWED_VALUES]
        if invalid:
            raise ValueError(f"Invalid permission value: {invalid[0]!r}")
        allow = [k for k, v in perms.items() if v == "allow"]
        ask = [k for k, v in perms.items() if v == "ask"]
        deny = [k for k, v in perms.items() if v == "deny"]
        return {"allow": sorted(allow), "ask": sorted(ask), "deny": sorted(deny)}

    def get_permissions(self) -> dict[str, str]:
        return self._lists_to_dict(self.read_config().get("permissions"))

    def set_permissions(self, permissions: dict[str, str]) -> dict[str, str]:
        return self._change_permissions(permissions, merge=False)

    def update_permissions(self, permissions: dict[str, str]) -> dict[str, str]:
        return self._change_permissions(permissions, merge=True)

    def _change_permissions(self, permissions: dict[str, str], *, merge: bool) -> dict[str, str]:
        with self._directory(write=True) as directory:
            config = self._read(directory)
            section = config.get("permissions") or {}
            current = self._lists_to_dict(section) if merge else {}
            current.update(permissions)
            config["permissions"] = section | self._dict_to_lists(current)
            self._write(directory, config)
            return current

    def known_permissions(self) -> list[str]:
        return list(KNOWN_PERMISSIONS)

    def allowed_values(self) -> list[str]:
        return list(ALLOWED_VALUES)
