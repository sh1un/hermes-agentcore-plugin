"""Native Slack reauthentication stays scoped to its authenticated requester."""
import asyncio
from contextvars import ContextVar
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import AsyncMock, Mock, patch

from slack_bolt.request.async_request import AsyncBoltRequest
from slack_bolt.response import BoltResponse

from agentcore_core import vault_gateway
from agentcore_core.connections import SlackIdentity
from agentcore_core.slack_ui import NativeConnections
from test_vault_gateway import settings


class GatewayUIFixture(unittest.IsolatedAsyncioTestCase):
    options = {}

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        gateway = types.ModuleType("gateway")
        gateway.session_context = types.SimpleNamespace(_VAR_MAP={key: ContextVar(key) for key in (
            "HERMES_SESSION_PLATFORM", "HERMES_SESSION_SCOPE_ID", "HERMES_SESSION_USER_ID", "HERMES_CRON_SESSION")})
        self.enterContext(patch.dict(sys.modules, {"gateway": gateway}))
        self.sdk, sts, session, http = Mock(), Mock(), Mock(), Mock()
        sts.assume_role.return_value = {"Credentials": {"AccessKeyId": "test", "SecretAccessKey": "test", "SessionToken": "test"}}
        session.client.return_value = self.sdk
        session.get_credentials.return_value.get_frozen_credentials.return_value = types.SimpleNamespace(
            access_key="test", secret_key="test", token="test")
        self.enterContext(patch("boto3.client", return_value=sts))
        self.enterContext(patch("boto3.Session", return_value=session))
        self.enterContext(patch("httpx.Client", return_value=http))
        self.enterContext(patch("agentcore_core.transport.call_mcp", return_value={"content": []}))
        cleanup = self.enterContext(patch.object(vault_gateway.atexit, "register"))
        self.sdk.get_workload_access_token_for_user_id.return_value = {"workloadAccessToken": "private-workload"}
        self.sdk.get_resource_oauth2_token.return_value = {"accessToken": "private-existing"}
        http.post.return_value.status_code = 201
        raw = dict(settings(), **self.options)
        raw["data_dir"] = directory.name
        self.ctx = Mock()
        self.runtime = vault_gateway.enable(self.ctx, raw)
        self.addCleanup(cleanup.call_args.args[0])
        app = Mock()
        self.ctx.register_platform_handler.call_args.args[1](app, None)
        self.ui = app.use.call_args.args[0]
        self.client = Mock(views_publish=AsyncMock())
        self.alice, self.bob = SlackIdentity("TTEST", "UALICE"), SlackIdentity("TTEST", "UBOB")
        self.runtime.connect(self.alice, "gateway")
        self.runtime.connect(self.bob, "gateway")
        self.sdk.get_resource_oauth2_token.reset_mock()
        self.uri = "urn:ietf:params:oauth:request_uri:forced-session"
        self.url = "https://bedrock-agentcore.ap-southeast-1.amazonaws.com/identities/oauth2/authorize?request_uri=" + self.uri
        self.next_listener = AsyncMock(side_effect=AssertionError("Auth action reached the model"))

    async def dispatch(self, action, *, user="UALICE", team="TTEST", trusted=True, ui=None):
        ui = ui or self.ui
        request = AsyncBoltRequest(body={"type": "block_actions", "team": {"id": team},
            "user": {"id": user}, "actions": [{"action_id": action, "value": "gateway"}]}, mode="socket_mode")
        request.context.update(team_id="TTEST", authorize_result=True if trusted else None, client=self.client)
        result = await ui.async_process(req=request, resp=BoltResponse(status=200), next=self.next_listener)
        if ui.tasks:
            await asyncio.gather(*list(ui.tasks))
        return result


class ReauthenticationUITests(GatewayUIFixture):
    async def test_button_starts_one_forced_flow_then_refresh_and_tools_are_normal(self):
        await self.ui.home(self.client, self.alice)
        blocks = self.client.views_publish.call_args.kwargs["view"]["blocks"]
        button = next(element for block in blocks for element in block.get("elements", [])
                      if element.get("action_id") == "hac:reauthenticate")
        self.assertEqual(button["text"]["text"], "Sign in again")
        self.assertIn("confirm", button)
        self.sdk.get_resource_oauth2_token.return_value = {"authorizationUrl": self.url, "sessionUri": self.uri}
        self.assertEqual((await self.dispatch("hac:reauthenticate")).status, 200)
        self.assertIs(self.sdk.get_resource_oauth2_token.call_args.kwargs["forceAuthentication"], True)
        self.assertEqual(self.sdk.get_workload_access_token_for_user_id.call_args.kwargs["userId"], self.alice.subject)
        self.assertEqual(self.runtime.status(self.alice), {"gateway": "connecting"})
        self.assertEqual(self.runtime.status(self.bob), {"gateway": "connected"})
        self.assertIn(self.url, json.dumps(self.client.views_publish.call_args.kwargs))
        self.sdk.get_resource_oauth2_token.return_value = {"sessionStatus": "IN_PROGRESS"}
        await self.dispatch("hac:connect")
        polling = self.sdk.get_resource_oauth2_token.call_args.kwargs
        self.assertEqual(polling["sessionUri"], self.uri)
        self.assertNotIn("forceAuthentication", polling)
        self.sdk.get_resource_oauth2_token.return_value = {"accessToken": "private-new"}
        await self.dispatch("hac:connect")
        self.assertEqual(self.runtime.status(self.alice), {"gateway": "connected"})
        handler = self.ctx.register_tool.call_args.kwargs["handler"]
        context = sys.modules["gateway"].session_context
        context._VAR_MAP["HERMES_SESSION_PLATFORM"].set("slack")
        context._VAR_MAP["HERMES_SESSION_SCOPE_ID"].set("TTEST")
        context._VAR_MAP["HERMES_SESSION_USER_ID"].set("UALICE")
        self.assertIn("result", json.loads(await asyncio.to_thread(handler, {"action": "list"})))
        self.assertNotIn("forceAuthentication", self.sdk.get_resource_oauth2_token.call_args.kwargs)
        self.assertEqual(sum(c.kwargs.get("forceAuthentication", False) for c in self.sdk.get_resource_oauth2_token.call_args_list), 1)
        self.ctx.register_tool.assert_called_once()
        self.assertEqual(self.ctx.register_tool.call_args.kwargs["name"], "agentcore_gateway")
        self.sdk.complete_resource_token_auth.assert_not_called()
        self.next_listener.assert_not_awaited()

    async def test_home_progresses_from_one_button_to_signed_in_without_refresh(self):
        await self.dispatch("hac:disconnect")
        def buttons():
            blocks = self.client.views_publish.call_args.kwargs["view"]["blocks"]
            return [(b["text"]["text"], b.get("style")) for b in blocks[-1]["elements"]]
        self.assertEqual(buttons(), [("Sign in", "primary")])
        self.sdk.get_resource_oauth2_token.return_value = {"authorizationUrl": self.url, "sessionUri": self.uri}
        await self.dispatch("hac:connect")
        self.assertEqual(buttons(), [("Open sign-in", "primary"), ("Cancel sign-in", "danger")])
        watcher = self.ui.watchers[self.alice]
        await self.ui.home(self.client, self.alice)
        self.assertIs(self.ui.watchers[self.alice], watcher)
        self.sdk.get_resource_oauth2_token.return_value = {"accessToken": "private-new"}
        await asyncio.wait_for(watcher, timeout=6)
        self.assertIn(("Tools Consent Portal", "primary"), buttons())
        self.assertIn(("Sign out", "danger"), buttons())
        self.assertEqual(self.sdk.get_resource_oauth2_token.call_args.kwargs["sessionUri"], self.uri)
        self.assertNotIn("forceAuthentication", self.sdk.get_resource_oauth2_token.call_args.kwargs)

    async def test_unapproved_user_workspace_mismatch_and_untrusted_event_cannot_force(self):
        for kwargs in ({"user": "UOTHER"}, {"team": "TOTHER"}, {"trusted": False}):
            self.assertEqual((await self.dispatch("hac:reauthenticate", **kwargs)).status, 403)
        self.sdk.get_resource_oauth2_token.assert_not_called()
        self.assertEqual(self.runtime.status(self.alice), {"gateway": "connected"})
        self.next_listener.assert_not_awaited()

    async def test_legacy_middleware_does_not_treat_new_action_as_disconnect(self):
        runtime = Mock(providers={"gateway": object()})
        ui = NativeConnections(runtime, ["TTEST"])
        self.assertEqual((await self.dispatch("hac:reauthenticate", ui=ui)).status, 403)
        runtime.disconnect.assert_not_called()
        runtime.connect.assert_not_called()
        self.next_listener.assert_not_awaited()


class IssueRetryUITests(GatewayUIFixture):
    options = {"gateway_discovery": True, "jira_read_target": "Issues"}

    async def test_message_and_tool_join_on_authenticated_slack_turn(self):
        sc = sys.modules["gateway"].session_context
        values = {"PLATFORM": "slack", "SCOPE_ID": "TTEST", "USER_ID": "UALICE",
                  "CHAT_ID": "CTEST", "MESSAGE_ID": "21", "THREAD_ID": "20"}
        sc._VAR_MAP.update({"HERMES_SESSION_" + key: ContextVar(key) for key in values})
        for key, value in values.items():
            sc._VAR_MAP["HERMES_SESSION_" + key].set(value)
        event = AsyncBoltRequest(body={"type": "event_callback", "team_id": "TTEST",
            "event": {"type": "app_mention", "user": "UALICE", "channel": "CTEST", "ts": "21",
                      "thread_ts": "20", "text": "Read TEST-123"}}, mode="socket_mode")
        event.context.update(team_id="TTEST", authorize_result=True, client=self.client)
        self.client.chat_postEphemeral = AsyncMock(return_value={"message_ts": "22"})
        await self.ui.async_process(req=event, resp=BoltResponse(status=200), next=AsyncMock())
        self.runtime.disconnect(self.alice, "gateway")
        self.sdk.get_resource_oauth2_token.return_value = {"authorizationUrl": self.url, "sessionUri": self.uri}
        handlers = {c.kwargs["name"]: c.kwargs["handler"] for c in self.ctx.register_tool.call_args_list}
        self.assertEqual(set(handlers), {"agentcore_jira_read", "agentcore_gateway"})
        handler = handlers["agentcore_jira_read"]
        result = json.loads(await asyncio.to_thread(handler, {"tool": "getAccessibleAtlassianResources",
                                                            "arguments": {}}))
        await asyncio.sleep(0)
        self.assertEqual(result["status"], "action_required")
        notice = self.client.chat_postEphemeral.call_args.kwargs
        self.assertEqual((notice["user"], notice["channel"], notice["thread_ts"]), ("UALICE", "CTEST", "20"))
        self.assertIn(self.url, json.dumps(notice["blocks"]))
        self.assertNotIn(self.url, json.dumps(result))
        self.assertNotIn("forceAuthentication", self.sdk.get_resource_oauth2_token.call_args.kwargs)
