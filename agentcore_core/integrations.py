"""Keep optional shortcuts separate from Gateway tool discovery."""

OPTIONAL_SETTINGS = frozenset({
    "jira_read_target", "jira_agent_account_enabled", "jira_agent_account_client_secret_arn",
    "jira_workflow_channels",
})

# The agent account must stay isolated even when the Jira extension is absent.
AGENT_ACCOUNT_TARGET = "AgentAccountJira"
RESERVED_TARGETS = frozenset({AGENT_ACCOUNT_TARGET})


def select_shortcut(settings, excluded):
    if "jira_read_target" in settings:
        from .jira_tools import JiraShortcut
        return JiraShortcut.from_settings(settings, excluded)
    if OPTIONAL_SETTINGS.intersection(settings):
        raise ValueError("Jira options require jira_read_target")
    return None
