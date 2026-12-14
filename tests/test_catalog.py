"""Exercise real MCP types and the Slack plugin without a remote Gateway."""
from contextlib import asynccontextmanager
import json
import sys
import tempfile
import types
import unittest
from unittest.mock import AsyncMock, Mock, patch

from mcp import types as mcp
from mcp.shared.exceptions import MCPError

from agentcore_core.connections import SlackIdentity
from agentcore_core.vault_gateway import enable, validate_settings
from test_vault_gateway import settings


@asynccontextmanager
async def streams(*args, **kwargs):
    yield None, None, None


def page(*names, cursor=None):
    return mcp.ListToolsResult(tools=[
        mcp.Tool(name=name, description="Test operation", input_schema={"type": "object"},
                 meta={"internal": "not-for-model"}) for name in names
    ], next_cursor=cursor)


class CatalogFixture(unittest.TestCase):
    def setUp(self):
        self.enable_catalog(gateway_tool_target="ExampleJira")

    def enable_catalog(self, **options):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.alice = SlackIdentity("TTEST", "UALICE")
        self.bob = SlackIdentity("TTEST", "UBOB")
        self.requester = Mock(return_value=self.alice)
        gateway = types.ModuleType("gateway")
        gateway.session_context = types.SimpleNamespace(_VAR_MAP=dict.fromkeys((
            "HERMES_SESSION_PLATFORM", "HERMES_SESSION_SCOPE_ID", "HERMES_SESSION_USER_ID",
            "HERMES_CRON_SESSION")))
        self.enterContext(patch.dict(sys.modules, {"gateway": gateway}))
        self.enterContext(patch("agentcore_core.host.task_identity", self.requester))
        self.enterContext(patch("boto3.client"))
        self.enterContext(patch("httpx.Client"))
        self.enterContext(patch("agentcore_core.vault_gateway.atexit.register"))
        self.enterContext(patch("mcp.client.streamable_http.streamable_http_client", streams))
        self.session = AsyncMock()
        self.session.initialize.return_value = types.SimpleNamespace(protocol_version="2025-11-25")
        self.session.call_tool.return_value = mcp.CallToolResult(
            content=[], is_error=False, meta={"internal": "not-for-model"})
        self.enterContext(patch("mcp.ClientSession")).return_value.__aenter__.return_value = self.session
        self.http = self.enterContext(patch("httpx2.AsyncClient"))
        ctx = Mock()
        self.runtime = enable(ctx, dict(settings(), data_dir=tmp.name, **options))
        self.addCleanup(self.runtime.store.close)
        self.runtime.backend.token = Mock(side_effect=lambda identity, *a, **kw: {"accessToken": "test-" + identity.member})
        self.runtime.connect(self.alice, "gateway")
        handlers = {c.kwargs["name"]: c.kwargs["handler"] for c in ctx.register_tool.call_args_list}
        self.read = handlers.get("agentcore_jira_read")
        self.execute = handlers["agentcore_gateway"]


class CatalogTests(CatalogFixture):
    def test_list_across_pages_and_describe_without_private_metadata(self):
        self.session.list_tools.side_effect = [
            page("Other___hidden", "ExampleJira___search", cursor="next"),
            page("ExampleJira___createJiraIssue"), page("ExampleJira___search")]
        listing = json.loads(self.execute({"action": "list"}))
        self.assertEqual(listing["result"]["tools"], ["createJiraIssue", "search"])
        self.assertEqual(self.session.list_tools.call_args_list[1].kwargs["params"].cursor, "next")
        schema = json.loads(self.execute({"action": "describe", "tool": "search"}))
        self.assertEqual(schema["result"]["inputSchema"], {"type": "object"})
        self.assertNotIn("not-for-model", str(schema))
        self.session.call_tool.assert_not_awaited()

    def test_new_write_tool_uses_current_session_once_and_rechecks_visibility(self):
        args = {"fields": {"summary": "example"}}
        request = {"action": "call", "tool": "createJiraIssue", "arguments": args}
        self.session.list_tools.side_effect = [page("ExampleJira___createJiraIssue"), page("Other___createJiraIssue")]
        value = self.execute(request)
        self.assertIn("result", json.loads(value))
        self.assertNotIn("not-for-model", value)
        self.assertEqual(json.loads(self.execute(request))["error"], "tool_unavailable")
        self.session.call_tool.assert_awaited_once_with("ExampleJira___createJiraIssue", args)

    def test_delete_uses_each_requesters_token_and_never_falls_back_on_denial(self):
        self.runtime.connect(self.bob, "gateway")
        self.session.list_tools.return_value = page("ExampleJira___deleteJiraIssue")
        self.session.call_tool.side_effect = [mcp.CallToolResult(content=[], is_error=False),
                                             mcp.CallToolResult(content=[], is_error=True)]
        args = {"cloudId": "site", "issueIdOrKey": "TEST-123"}
        request = {"action": "call", "tool": "deleteJiraIssue", "arguments": args}
        with patch("agentcore_core.jira_agent_account.read_card") as delegated:
            self.assertIn("result", json.loads(self.execute(request)))
            self.requester.return_value = self.bob
            self.assertEqual(json.loads(self.execute(request)), {"error": "downstream_error"})
            delegated.assert_not_called()
        self.assertEqual(self.session.call_tool.await_count, 2)
        self.session.call_tool.assert_awaited_with("ExampleJira___deleteJiraIssue", args)
        self.assertEqual([c.kwargs["headers"]["Authorization"] for c in self.http.call_args_list],
                         ["Bearer test-UALICE", "Bearer test-UBOB"])

    def test_single_target_does_not_enable_a_shortcut(self):
        self.assertIsNone(self.read)

    def test_untrusted_routing_and_missing_identity(self):
        for target in ["AgentAccountJira", "Example___Other", "", True]:
            with self.assertRaises(ValueError):
                validate_settings(dict(settings(), gateway_tool_target=target))
        for request in [{"action": "list", "identity": "UBOB"}, {"action": "call", "tool": "Other___write", "arguments": {}},
                        {"action": "call", "tool": "write"}, {"action": "describe", "tool": "../other"}]:
            self.assertIn("invalid_arguments", self.execute(request))
        self.requester.return_value = SlackIdentity("TTEST", "UOTHER")
        self.assertIn("identity_unavailable", self.execute({"action": "list"}))
        self.http.assert_not_called()

    def test_each_user_needs_their_own_connection(self):
        self.session.list_tools.return_value = page("ExampleJira___search")
        self.execute({"action": "list"})
        self.requester.return_value = self.bob
        self.assertIn("connection_required", self.execute({"action": "list"}))
        self.runtime.connect(self.bob, "gateway")
        self.execute({"action": "list"})
        self.assertEqual([c.kwargs["headers"]["Authorization"] for c in self.http.call_args_list],
                         ["Bearer test-UALICE", "Bearer test-UBOB"])

    def test_incomplete_listing_and_failed_write_do_not_replay(self):
        self.session.list_tools.return_value = page(cursor="repeat")
        request = {"action": "call", "tool": "editJiraIssue", "arguments": {}}
        self.assertIn("service_unavailable", self.execute(request))
        self.session.call_tool.assert_not_awaited()
        self.session.list_tools.return_value = page("ExampleJira___editJiraIssue")
        self.session.call_tool.side_effect = TimeoutError()
        self.assertIn("service_unavailable", self.execute(request))
        self.session.call_tool.assert_awaited_once()

    def test_consent_does_not_disclose_session_or_invoke_another_account(self):
        self.session.list_tools.side_effect = MCPError(-32042, "private", data={"url": "private"})
        response = self.execute({"action": "list"})
        self.assertNotIn("private", response)
        self.assertIn("tool_authorization_required", response)
        self.session.call_tool.assert_not_awaited()


class GatewayOnlyTests(CatalogFixture):
    def setUp(self):
        self.enable_catalog(gateway_discovery=True)

    def test_gateway_without_issue_shortcut(self):
        self.assertIsNone(self.read)
        self.session.list_tools.return_value = page("Files___search")
        self.assertEqual(json.loads(self.execute({"action": "list"}))["result"]["tools"], ["Files___search"])

    def test_operator_configured_login_provider(self):
        validate_settings(dict(settings(), custom_parameters={"identity_provider": "ExampleSSO"}))
        with self.assertRaises(ValueError):
            validate_settings(dict(settings(), custom_parameters={"identity_provider": "invalid&state=other"}))

    def test_no_implicit_jira_routing(self):
        with self.assertRaisesRegex(ValueError, "jira_read_target"):
            validate_settings(dict(settings(), gateway_discovery=True, jira_agent_account_enabled=True))


class SingleTargetShortcutTests(CatalogFixture):
    def setUp(self):
        self.enable_catalog(gateway_tool_target="ExampleJira", jira_read_target="ExampleJira")

    def test_retry_helper_uses_personal_target_and_stays_read_only(self):
        self.session.list_tools.return_value = page("ExampleJira___getJiraIssue")
        args = {"cloudId": "site", "issueIdOrKey": "TEST-1"}
        self.assertIn("result", json.loads(self.read({"tool": "getJiraIssue", "arguments": args})))
        self.assertIn("invalid_arguments", self.read({"tool": "createJiraIssue", "arguments": args}))
        self.session.call_tool.assert_awaited_once_with("ExampleJira___getJiraIssue", args)


class MultiTargetTests(CatalogFixture):
    def setUp(self):
        self.enable_catalog(gateway_discovery=True, jira_read_target="ExampleJira")

    def test_read_shortcut(self):
        self.session.list_tools.return_value = page("Other___getJiraIssue", "ExampleJira___getJiraIssue")
        args = {"cloudId": "site", "issueIdOrKey": "TEST-123"}
        self.assertIn("result", json.loads(self.read({"tool": "getJiraIssue", "arguments": args})))
        self.session.call_tool.assert_awaited_once_with("ExampleJira___getJiraIssue", args)

    def test_cross_target(self):
        self.session.list_tools.side_effect = [
            page("Files___search", "AgentAccountJira___getJiraIssue", cursor="next"),
            page("Chat___search"), page("Files___search"), page("Chat___search"),
            page("Files___search")]
        self.assertEqual(json.loads(self.execute({"action": "list"}))["result"]["tools"],
                         ["Chat___search", "Files___search"])
        self.assertIn("inputSchema", self.execute({"action": "describe", "tool": "Files___search"}))
        request = {"action": "call", "tool": "Chat___search", "arguments": {}}
        self.assertIn("result", json.loads(self.execute(request)))
        self.assertIn("tool_unavailable", self.execute(request))
        for name in ["search", "AgentAccountJira___getJiraIssue"]:
            self.assertIn("invalid_arguments", self.execute(dict(request, tool=name)))
        self.session.call_tool.assert_awaited_once_with("Chat___search", {})

    def test_ambiguous_config(self):
        for options in ({"gateway_tool_target": "Files"}, {"jira_read_target": "AgentAccountJira"}):
            with self.assertRaises(ValueError):
                validate_settings(dict(settings(), gateway_discovery=True, **options))
