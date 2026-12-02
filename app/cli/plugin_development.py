"""Local development and safe-boot requests for the separately configured supervisor."""

from __future__ import annotations

import ipaddress
import os
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from app.core.plugin_paths import pinned_directory, system_directory_parts


class PluginCommandError(ValueError):
    """Fixed diagnostic chosen by a host command, suitable for stderr."""

    def __init__(self, code: str, exit_code: int = 2):
        super().__init__(code)
        self.exit_code = exit_code


@dataclass(frozen=True)
class ServeRequest:
    host: str
    port: int
    safe_mode: bool
    development_directory: Path | None = None


@dataclass(frozen=True)
class DevelopmentHost:
    production: bool
    safe_mode: bool
    supervise: Callable[[ServeRequest], int]
    mark_safe_boot: Callable[[bool], None]


def development_directory(path: Path) -> Path:
    path = path.absolute()
    if ".." in path.parts or path.parent == path:
        raise PluginCommandError("invalid_dev_directory")
    try:
        current = Path(path.anchor)
        parts = system_directory_parts(path.anchor, path.parts[1:])
        for component in parts:
            current = current / component
            with pinned_directory(current) as fd:
                info = os.fstat(fd)
                system_tmp = (
                    current != Path(path.anchor, *parts)
                    and info.st_uid == 0
                    and bool(info.st_mode & stat.S_ISVTX)
                )
                if info.st_uid not in {0, os.geteuid()} or (
                    info.st_mode & 0o002 and not system_tmp
                ):
                    raise PluginCommandError("unsafe_dev_directory")
    except OSError:
        raise PluginCommandError("invalid_dev_directory") from None
    return path


def serve_request(
    host: str, port: int, environment: DevelopmentHost, project: Path | None
) -> ServeRequest:
    try:
        loopback = host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = False
    if not loopback or not 1 <= port <= 65535:
        raise PluginCommandError("loopback_required")
    if project is not None:
        if environment.safe_mode:
            raise PluginCommandError("safe_mode_active")
        if environment.production:
            raise PluginCommandError("development_disabled")
        project = development_directory(project)
    return ServeRequest(host, port, environment.safe_mode, project)
