"""Explicit opt-in to the issue shortcut and the legacy static read mapping."""
from dataclasses import dataclass

from .catalog import CatalogRequest, validate_target
from .integrations import LEGACY_MACHINE_TARGET as AGENT_ACCOUNT_TARGET


READ_ARGUMENTS = {
    "getAccessibleAtlassianResources": set(),
    "getJiraIssue": {"cloudId", "issueIdOrKey"},
}
LEGACY_TARGET = "JiraRovoTarget"
LEGACY_TOOLS = {name: f"{LEGACY_TARGET}___{name}" for name in READ_ARGUMENTS}


@dataclass(frozen=True)
class JiraShortcut:
    target: str | None
    name = "agentcore_jira_read"
    read_arguments = READ_ARGUMENTS

    @classmethod
    def from_settings(cls, settings, discovery, catalog_target, excluded):
        if "tools" in settings:
            if discovery or "jira_read_target" in settings or settings["tools"] != LEGACY_TOOLS:
                raise ValueError("Use the legacy read mapping alone or configure jira_read_target")
            target = None
        else:
            target = settings["jira_read_target"]
            validate_target(target)
            if catalog_target and target != catalog_target:
                raise ValueError("The shortcut must use the configured single target")
        if (target or LEGACY_TARGET) in excluded:
            raise ValueError("An excluded target cannot be used for issue reads")
        if settings.get("jira_agent_account_enabled") is True and not settings.get("jira_agent_account_client_secret_arn"):
            raise ValueError("The agent account client secret ARN is required")
        return cls(target)

    def route(self, tool):
        if tool not in READ_ARGUMENTS:
            raise ValueError("Unknown issue shortcut")
        if self.target is None:
            return LEGACY_TOOLS[tool]
        return CatalogRequest(self.target, "call", tool)

    def register(self, ctx, runtime, settings, requester):
        from .jira_shortcut import register_jira_shortcut
        return register_jira_shortcut(ctx, runtime, settings, requester, self)
