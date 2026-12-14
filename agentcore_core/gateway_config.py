"""Resolve the tool surface once for registration and local diagnostics."""
from dataclasses import dataclass
from typing import Protocol

from .catalog import CatalogRequest, validate_target
from .integrations import RESERVED_TARGETS, select_shortcut


class ReadShortcut(Protocol):
    name: str
    read_arguments: dict[str, set[str]]

    def route(self, tool: str) -> str | CatalogRequest: ...
    def register(self, ctx, runtime, settings, requester): ...


@dataclass(frozen=True)
class GatewayTools:
    discovery: bool
    target: str | None
    excluded_targets: frozenset[str]
    shortcut: ReadShortcut | None

    @property
    def names(self):
        names = ("agentcore_gateway",) if self.discovery else ()
        return names + (self.shortcut.name,) if self.shortcut else names


def resolve_tools(settings):
    static = "tools" in settings
    discovery = settings.get("gateway_discovery", not static)
    if not isinstance(discovery, bool):
        raise ValueError("gateway_discovery must be a boolean")
    exclusions = settings.get("gateway_excluded_targets", [])
    if not isinstance(exclusions, list):
        raise ValueError("gateway_excluded_targets must be a list")
    for name in exclusions:
        validate_target(name)
    excluded = frozenset(exclusions) | RESERVED_TARGETS

    target = settings.get("gateway_tool_target")
    if "gateway_tool_target" in settings:
        validate_target(target)
        if target in excluded or static or "gateway_discovery" in settings:
            raise ValueError("Use a single allowed target or Gateway-wide discovery")

    shortcut = select_shortcut(settings, discovery, target, excluded)
    if not discovery and not shortcut:
        raise ValueError("Enable discovery or configure a read shortcut")
    return GatewayTools(discovery, target, excluded, shortcut)
