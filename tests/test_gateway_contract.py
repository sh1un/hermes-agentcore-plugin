"""Exercise the directory plugin as a consumer with no service-specific modules."""
import asyncio
from contextvars import ContextVar
import importlib.util
import json
from pathlib import Path
import shutil
import sys
import tempfile
import tomllib
import types
import unittest
from unittest.mock import AsyncMock, Mock, patch

from mcp import types as mcp

from test_catalog import CatalogFixture, page, streams
from test_vault_gateway import settings

ROOT = Path(__file__).resolve().parents[1]


class StandaloneGatewayTests(unittest.TestCase):
    def test_directory_plugin_without_jira(self):
        with tempfile.TemporaryDirectory() as directory:
            plugin = Path(directory) / "standalone"
            shutil.copytree(ROOT / "agentcore_core", plugin / "agentcore_core",
                            ignore=shutil.ignore_patterns("jira*", "legacy.py", "portal*.py", "chat_retry.py", "__pycache__"))
            shutil.copy(ROOT / "__init__.py", plugin)
            spec = importlib.util.spec_from_file_location("standalone", plugin / "__init__.py")
            entry = importlib.util.module_from_spec(spec)
            gateway = types.ModuleType("gateway")
            values = {"PLATFORM": "slack", "SCOPE_ID": "TEXAMPLE", "USER_ID": "UEXAMPLE"}
            context = {"HERMES_SESSION_" + k: ContextVar(k) for k in values}
            context["HERMES_CRON_SESSION"] = ContextVar("cron")
            gateway.session_context = types.SimpleNamespace(_VAR_MAP=context)
            for key, value in values.items():
                var = context["HERMES_SESSION_" + key]
                self.addCleanup(var.reset, var.set(value))
            with patch.dict(sys.modules, {"standalone": entry, "gateway": gateway}), \
                    patch("boto3.client"), patch("httpx.Client"), patch("httpx2.AsyncClient"), \
                    patch("mcp.client.streamable_http.streamable_http_client", streams), \
                    patch("mcp.ClientSession") as session_factory, patch("atexit.register") as cleanup:
                session = AsyncMock()
                session.initialize.return_value = types.SimpleNamespace(protocol_version="2025-11-25")
                session.list_tools.return_value = page("Files___search", "Chat___search")
                session.call_tool.return_value = mcp.CallToolResult(content=[], is_error=False)
                session_factory.return_value.__aenter__.return_value = session
                spec.loader.exec_module(entry)
                ctx = Mock()
                config = plugin / "config.toml"
                sample = (ROOT / "examples/vault-gateway.toml").read_text()
                original = tomllib.loads(sample)
                config.write_text(sample.replace(json.dumps(original["data_dir"]), json.dumps(directory)))
                self.assertEqual(tomllib.loads(config.read_text())["data_dir"], directory)
                ctx.get_config.return_value = str(config)
                entry.register(ctx)
                try:
                    ctx.register_tool.assert_called_once()
                    definition = ctx.register_tool.call_args.kwargs
                    self.assertEqual(definition["name"], "agentcore_gateway")
                    call = definition["handler"]
                    app = Mock()
                    wire = ctx.register_platform_handler.call_args.args[1]
                    wire(app, Mock())
                    with self.assertRaises(RuntimeError):
                        wire(Mock(), Mock())
                    ui = app.use.call_args.args[0]
                    user = ui.identity({"team_id": "TEXAMPLE", "user": "UEXAMPLE"},
                                       {"team_id": "TEXAMPLE", "authorize_result": True})
                    ui.runtime.backend.token = Mock(return_value={"accessToken": "local-test"})
                    client = Mock(views_publish=AsyncMock())
                    self.assertIn("connection_required", call({"action": "list"}))
                    asyncio.run(ui.action(client, user, "gateway", "hac:connect", None))
                    self.assertIn("Files___search", call({"action": "list"}))
                    self.assertIn("inputSchema", call({"action": "describe", "tool": "Files___search"}))
                    self.assertIn("result", call({"action": "call", "tool": "Files___search", "arguments": {}}))
                    asyncio.run(ui.action(client, user, "gateway", "hac:disconnect", None))
                    self.assertIn("connection_required", call({"action": "list"}))
                    self.assertEqual(session.list_tools.await_count, 3)
                    session.call_tool.assert_awaited_once_with("Files___search", {})
                finally:
                    cleanup.call_args.args[0]()


class DefaultCatalogTests(CatalogFixture):
    def setUp(self):
        self.enable_catalog()

    def test_default_is_gateway_wide(self):
        self.assertIsNone(self.read)
        self.session.list_tools.return_value = page("Files___open", "Chat___open", "AgentAccountJira___read")
        self.assertEqual(json.loads(self.execute({"action": "list"}))["result"]["tools"],
                         ["Chat___open", "Files___open"])
        self.assertIn("result", self.execute({"action": "call", "tool": "Chat___open", "arguments": {}}))
        self.session.call_tool.assert_awaited_once_with("Chat___open", {})


    def test_missing_consent_only_returns_fixed_portal(self):
        from mcp.shared.exceptions import MCPError
        self.session.call_tool.side_effect = MCPError(-32042, "private", data={"url": "one-time-value"})
        self.session.list_tools.return_value = page("Files___open")
        response = json.loads(self.execute({"action": "call", "tool": "Files___open", "arguments": {}}))
        self.assertEqual(response["error"], "tool_authorization_required")
        self.assertEqual(response["authorization_portal_url"], settings()["portal_url"])
        self.assertNotIn("one-time-value", json.dumps(response))
        self.assertNotIn("Jira", response["message"])
        self.assertEqual(self.runtime.status(self.alice)["gateway"], "connected")
        self.session.call_tool.assert_awaited_once()


class RestrictedCatalogTests(CatalogFixture):
    def setUp(self):
        self.enable_catalog(gateway_excluded_targets=["Automation"])

    def test_exclusions_are_additive(self):
        self.session.list_tools.return_value = page("Files___open", "Automation___open", "AgentAccountJira___read")
        self.assertEqual(json.loads(self.execute({"action": "list"}))["result"]["tools"], ["Files___open"])
        for tool in ("Automation___open", "AgentAccountJira___read"):
            self.assertIn("invalid_arguments", self.execute({"action": "describe", "tool": tool}))
            self.assertIn("invalid_arguments", self.execute({"action": "call", "tool": tool, "arguments": {}}))
        self.session.call_tool.assert_not_awaited()


class GatewayConfigurationTests(unittest.TestCase):
    def test_tool_contract(self):
        from agentcore_core.vault_gateway import configured_tools
        gateway, shortcut = "agentcore_gateway", "agentcore_jira_read"
        for extra, expected in [
            ({}, (gateway,)),
            ({"gateway_tool_target": "Files"}, (gateway,)),
            ({"gateway_discovery": True, "jira_read_target": "Issues"}, (gateway, shortcut)),
            ({"gateway_discovery": False, "jira_read_target": "Issues"}, (shortcut,)),
            ({"gateway_tool_target": "Issues", "jira_read_target": "Issues"}, (gateway, shortcut)),
        ]:
            with self.subTest(extra=extra):
                self.assertEqual(configured_tools(dict(settings(), **extra)), expected)

    def test_conflicting_or_incomplete_configuration_fails_closed(self):
        from agentcore_core.vault_gateway import validate_settings
        for options in [
            {"gateway_discovery": False}, {"gateway_discovery": "true"},
            {"gateway_excluded_targets": "Files"}, {"gateway_excluded_targets": [""]},
            {"gateway_excluded_targets": ["Internal"], "gateway_tool_target": "Internal"},
            {"gateway_excluded_targets": ["Internal"], "jira_read_target": "Internal"},
            {"gateway_tool_target": "Files", "jira_read_target": "Issues"},
            {"jira_agent_account_enabled": True, "jira_agent_account_client_secret_arn": "example"},
            {"jira_workflow_channels": {"UEXAMPLE": "CEXAMPLE"}},
        ]:
            with self.subTest(options=options), self.assertRaises(ValueError):
                validate_settings(dict(settings(), **options))
