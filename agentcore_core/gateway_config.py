"""Resolve the tool surface once for registration and local diagnostics."""
from dataclasses import dataclass
from typing import Protocol

from .catalog import CatalogRequest, validate_target
from .integrations import RESERVED_TARGETS, select_shortcut


class ReadShortcut(Protocol):
    name: str
    read_arguments: dict[str, set[str]]

    def route(self, tool: str) -> CatalogRequest: ...
    def register(self, ctx, runtime, settings, requester): ...


@dataclass(frozen=True)
class GatewayTools:
    excluded_targets: frozenset[str]
    shortcut: ReadShortcut | None

    @property
    def names(self):
        names = ("agentcore_gateway",)
        return names + (self.shortcut.name,) if self.shortcut else names


def resolve_tools(settings):
    exclusions = settings.get("gateway_excluded_targets", [])
    if not isinstance(exclusions, list):
        raise ValueError("gateway_excluded_targets must be a list")
    for name in exclusions:
        validate_target(name)
    excluded = frozenset(exclusions) | RESERVED_TARGETS
    return GatewayTools(excluded, select_shortcut(settings, excluded))
