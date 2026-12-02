"""Separate SemVer precedence and numeric HealthOS compatibility algorithms."""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import total_ordering

MAX_PLUGIN_VERSION_LENGTH = 127  # The 128-character release tag includes a leading v.
SEMVER = re.compile(
    r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-((?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
    r"(?:\.(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*))*))?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
)
HOST_VERSION = re.compile(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2,3}")


@total_ordering
@dataclass(frozen=True, eq=False)
class PluginVersion:
    """Equality deliberately ignores build metadata, preventing release aliases."""

    major: int
    minor: int
    patch: int
    prerelease: tuple[str, ...] = ()
    build: str = ""

    @classmethod
    def parse(cls, value: str) -> PluginVersion:
        if len(value) > MAX_PLUGIN_VERSION_LENGTH:
            raise ValueError("invalid_plugin_version")
        match = SEMVER.fullmatch(value)
        if match is None:
            raise ValueError("invalid_plugin_version")
        major, minor, patch, pre, build = match.groups()
        return cls(
            int(major), int(minor), int(patch), tuple(pre.split(".")) if pre else (), build or ""
        )

    def precedence(self) -> tuple:
        pre = tuple((0, int(part)) if part.isdigit() else (1, part) for part in self.prerelease)
        return self.major, self.minor, self.patch, not bool(pre), pre

    def __eq__(self, other: object) -> bool:
        return isinstance(other, PluginVersion) and self.precedence() == other.precedence()

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, PluginVersion):
            return NotImplemented
        return self.precedence() < other.precedence()

    def __hash__(self) -> int:
        return hash(self.precedence())


def healthos_version(value: str) -> tuple[int, int, int, int]:
    if not HOST_VERSION.fullmatch(value):
        raise ValueError("invalid_healthos_version")
    parts = [int(part) for part in value.split(".")]
    return parts[0], parts[1], parts[2], parts[3] if len(parts) == 4 else 0


def validate_compatibility(compatibility: dict) -> None:
    if compatibility["plugin_api"] != 1:
        raise ValueError("unsupported_plugin_api")
    if healthos_version(compatibility["healthos_min"]) >= healthos_version(
        compatibility["healthos_max_exclusive"]
    ):
        raise ValueError("invalid_compatibility_interval")


def is_compatible(
    compatibility: dict, version: str, supported_apis: tuple[int, ...] = (1,)
) -> bool:
    validate_compatibility(compatibility)
    return compatibility["plugin_api"] in supported_apis and healthos_version(
        compatibility["healthos_min"]
    ) <= healthos_version(version) < healthos_version(compatibility["healthos_max_exclusive"])
