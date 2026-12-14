"""Compatibility settings for optional shortcuts. Ordinary MCP targets need no entry here."""

# Preserve isolation on existing shared Gateways, even without the Jira modules.
LEGACY_MACHINE_TARGET = "AgentAccountJira"
RESERVED_TARGETS = frozenset({LEGACY_MACHINE_TARGET})


def select_shortcut(settings, discovery, target, excluded):
    if "tools" in settings or "jira_read_target" in settings:
        from .jira_tools import JiraShortcut
        return JiraShortcut.from_settings(settings, discovery, target, excluded)
    if settings.get("jira_agent_account_enabled") or settings.get("jira_workflow_channels"):
        raise ValueError("Jira workflows require jira_read_target")
    return None
