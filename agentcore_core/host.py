"""Resolve the trusted Hermes identity and load the configured integration."""
from contextvars import copy_context
import tomllib

from .connections import SlackIdentity


def task_identity(workspaces):
    from gateway import session_context as sc
    # Read ContextVar values directly. get_session_env falls back to os.environ.
    context = copy_context()
    def value(key):
        var = sc._VAR_MAP.get(key)
        return context.get(var) if var is not None else None
    if value("HERMES_SESSION_PLATFORM") != "slack" or value("HERMES_CRON_SESSION") == "1":
        raise ValueError("Interactive Slack identity required")
    team, user = value("HERMES_SESSION_SCOPE_ID"), value("HERMES_SESSION_USER_ID")
    if team not in workspaces:
        raise ValueError("Workspace not allowed")
    return SlackIdentity(team, user)


def enable(ctx, config_file):
    with open(config_file, "rb") as f:
        raw = tomllib.load(f)
    from .gateway import enable as enable_gateway
    return enable_gateway(ctx, raw)
