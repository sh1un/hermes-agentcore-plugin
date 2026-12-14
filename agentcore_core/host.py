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
    if raw.get("mode") == "vault_gateway":
        from .vault_gateway import enable as enable_vault_gateway
        return enable_vault_gateway(ctx, raw)
    if raw.get("mode") == "portal":
        return enable_portal(ctx, raw)
    if raw.get("mode", "direct") != "direct":
        raise ValueError("Unknown integration mode")
    from .legacy import enable_direct
    return enable_direct(ctx, config_file)


# Existing callers import these helpers from host.
def load_settings(path):
    from .legacy import load_settings as load_direct
    return load_direct(path)


def enable_portal(ctx, raw):
    from .legacy import enable_portal as start_portal
    return start_portal(ctx, raw)
