"""Local tool visibility diagnostics. Never fetch tokens or print settings values."""
import json
import tomllib


GATEWAY = "agentcore_gateway"


def report(config_file, config, registry, select_toolsets, definitions, *, tools):
    required = set(tools)
    registered = {tool for tool in required if registry.get_entry(tool) is not None}
    result = {
        "configuration": "configured" if config_file else "missing",
        "registered": bool(required) and registered == required,
        "missing_registrations": sorted(required - registered),
        "slack_toolset_enabled": False,
        "slack_catalog_contains_tool": False,
        "scope": "current_process_and_profile_only",
    }
    if not config_file:
        return result
    selected = sorted(select_toolsets(config, "slack"))
    result["slack_toolset_enabled"] = "agentcore" in selected
    schemas = definitions(enabled_toolsets=selected, quiet_mode=True, skip_tool_search_assembly=True)
    names = {schema.get("function", {}).get("name") for schema in schemas}
    result["slack_catalog_contains_tool"] = bool(required) and required <= names
    result["missing_from_slack"] = sorted(required - names)
    if GATEWAY in required:
        result["discovery_registered"] = GATEWAY in registered
        result["discovery_visible"] = GATEWAY in names
    return result


def run(ctx, args):
    print("AgentCore plugin: local tool visibility check (no AWS requests).")
    if getattr(args, "discovery_only", False):
        print("Directory plugin discovered. Runtime configuration and tools were not checked.")
        return
    try:
        from hermes_cli.config import load_config_readonly
        from hermes_cli.tools_config import _get_platform_tools
        from tools.registry import registry
        from model_tools import get_tool_definitions

        path = ctx.get_config("config_file")
        tools = ()
        if path:
            with open(path, "rb") as config_file:
                settings = tomllib.load(config_file)
            if settings.get("mode") == "vault_gateway":
                from .vault_gateway import configured_tools
                tools = configured_tools(settings)
            elif settings.get("mode", "direct") in ("direct", "portal"):
                from .legacy import READ_TOOL
                tools = (READ_TOOL,)
            else:
                raise ValueError("Unknown integration mode")
        result = report(path, load_config_readonly(), registry, _get_platform_tools,
                        get_tool_definitions, tools=tools)
    except Exception:
        # Host/parser errors can include config values, so do not print exceptions.
        print("AgentCore diagnostics failed. Check plugin startup logs without sharing credentials.")
        raise SystemExit(1) from None
    print(json.dumps(result, sort_keys=True))
    if not (result["configuration"] == "configured" and result["registered"]
            and result["slack_toolset_enabled"] and result["slack_catalog_contains_tool"]):
        print("Tool unavailable in this profile. Check the AgentCore config and Slack toolset selection.")
        raise SystemExit(1)
    print("Tool available in this process. A running chat can still have different profile or session settings.")
