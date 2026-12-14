"""Optional Jira issue reads through the caller's Gateway catalog."""
from dataclasses import dataclass
import re

from .catalog import CatalogRequest, validate_target


READ_ARGUMENTS = {
    "getAccessibleAtlassianResources": set(),
    "getJiraIssue": {"cloudId", "issueIdOrKey"},
}


@dataclass(frozen=True)
class JiraShortcut:
    target: str
    excluded_targets: frozenset[str]
    name = "agentcore_jira_read"
    read_arguments = READ_ARGUMENTS

    @classmethod
    def from_settings(cls, settings, excluded):
        target = settings["jira_read_target"]
        validate_target(target)
        if target in excluded:
            raise ValueError("An excluded target cannot be used for issue reads")
        enabled = settings.get("jira_agent_account_enabled", False)
        if not isinstance(enabled, bool):
            raise ValueError("jira_agent_account_enabled must be a boolean")
        secret = settings.get("jira_agent_account_client_secret_arn")
        if enabled and (not isinstance(secret, str) or not secret.strip()):
            raise ValueError("The agent account client secret ARN is required")
        workflows = settings.get("jira_workflow_channels", {})
        if not isinstance(workflows, dict) or (workflows and not enabled):
            raise ValueError("Jira workflows require an enabled agent account and a channel mapping")
        for member, channel in workflows.items():
            if (not isinstance(member, str) or not re.fullmatch(r"[UW][A-Z0-9]+", member)
                    or not isinstance(channel, str) or not re.fullmatch(r"[CG][A-Z0-9]+", channel)):
                raise ValueError("Map each workflow sender to a Slack channel ID")
        return cls(target, excluded)

    def route(self, tool):
        if tool not in READ_ARGUMENTS:
            raise ValueError("Unknown issue shortcut")
        return CatalogRequest("call", f"{self.target}___{tool}", excluded_targets=self.excluded_targets)

    def register(self, ctx, runtime, settings, requester):
        from .jira_shortcut import register_jira_shortcut
        return register_jira_shortcut(ctx, runtime, settings, requester, self)
