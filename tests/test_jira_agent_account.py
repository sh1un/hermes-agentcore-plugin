import unittest
from unittest.mock import AsyncMock, Mock, patch

from agentcore_core.connections import SlackIdentity
from agentcore_core.jira_agent_account import delegated_issue, deliver


class DelegationTests(unittest.IsolatedAsyncioTestCase):
    actor = SlackIdentity("T1", "U1")
    event = {"user": "U1", "type": "app_mention", "text": "<@U2> delegate jira QA-1",
             "channel": "C1", "ts": "1234567890.123456"}

    def test_requires_explicit_authenticated_message(self):
        self.assertEqual(delegated_issue(self.event, self.actor, "U2"), "QA-1")
        for change in ({"user": "U3"}, {"subtype": "message_changed"}, {"text": "read QA-1"},
                       {"text": "<@U2> delegate jira QA-1 with my identity"}):
            self.assertIsNone(delegated_issue({**self.event, **change}, self.actor, "U2"))

    async def test_only_dm_receives_fields(self):
        client = AsyncMock()
        card = {"key": "QA-1", "summary": "Card summary", "status": "Open"}
        with patch("agentcore_core.jira_agent_account.lookup", return_value=({"request_id": "request"}, card)), self.assertLogs("agentcore_core.jira_agent_account", level="INFO") as logs:
            await deliver(None, self.actor, self.event, "QA-1", client)
        self.assertEqual(client.chat_postMessage.await_args.kwargs["channel"], "U1")
        self.assertNotIn("Card summary", str(client.chat_postEphemeral.await_args))
        self.assertIn("delivered", logs.output[0])
        self.assertNotIn("Card summary", logs.output[0])


class DelegationPolicyTests(unittest.TestCase):
    def setUp(self):
        import base64
        import json
        import time
        self.runtime = Mock()
        self.actor = SlackIdentity("T1", "U1")
        self.event = {"channel": "C1", "ts": f"{time.time()-1:.6f}"}
        backend = self.runtime.backend
        backend.settings = {"jira_agent_account_enabled": True, "workspace_ids": ["T1"], "allowed_users": ["U1"],
                            "jira_agent_account_client_secret_id": "secret"}
        backend.region = "us-east-1"
        self.runtime.providers = {"gateway": Mock()}
        self.runtime.store.status.return_value.state = "connected"
        self.policy = {"target": "AgentAccountJira-alpha",
                       "cloud_id": "site", "issuer": "issuer", "user_scope": "scope",
                       "user_client_id": "user",
                       "client_id": "machine", "client_secret": "test", "scope": "delegated/read",
                       "token_endpoint": "https://test.auth.us-east-1.amazoncognito.com/oauth2/token"}
        session = backend.session_factory.return_value
        client = session.client.return_value
        client.get_secret_value.side_effect = lambda **kwargs: {"SecretString": json.dumps(self.policy)}
        client.get_user.return_value = {"UserAttributes": [{"Name": "sub", "Value": "subject"}]}
        claims = {"iss": "issuer", "sub": "subject", "client_id": "user", "scope": "scope", "token_use": "access"}
        encoded = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode()
        backend.token.return_value = {"accessToken": f"x.{encoded}.x"}
        backend.http.post.return_value.json.return_value = {"access_token": "machine-token"}
        self.mcp = self.enterContext(patch("agentcore_core.jira_agent_account.call_mcp"))
        self.issue = {"id": "123", "key": "QA-1", "fields": {"summary": "A", "status": {"name": "Open"},
                                                               "security": None, "description": "hidden"}}
        self.mcp.return_value = {"structuredContent": self.issue}

    def lookup(self):
        from agentcore_core.jira_agent_account import lookup
        return lookup(self.runtime, self.actor, self.event, "QA-1")

    def test_uses_machine_token_and_requested_key(self):
        with self.assertLogs("agentcore_core.jira_agent_account", level="INFO") as logs:
            audit, card = self.lookup()
        self.assertEqual(card, {"key": "QA-1", "summary": "A", "status": "Open"})
        _, token, tool, args = self.mcp.call_args.args
        self.assertEqual((token, tool, args["issueIdOrKey"]), ("machine-token", "AgentAccountJira-alpha___getJiraIssue", "QA-1"))
        self.assertEqual(audit["member"], "U1")
        self.assertIn(audit["request_id"], logs.output[0])
        self.assertNotIn("machine-token", logs.output[0])

    def test_secret_selects_agent_target(self):
        self.policy["target"] = "AgentAccountJira-beta"
        audit, _ = self.lookup()
        self.assertEqual(audit["target"], "AgentAccountJira-beta")
        self.assertEqual(self.mcp.call_args.args[2], "AgentAccountJira-beta___getJiraIssue")

    def test_fail_closed_before_dispatch(self):
        for change in ({"enabled": False}, {"client_id": ""}, {"client_secret": None},
                       {"blocked": ["subject"]}, {"issues": {}}, {"workspace": "T2"}):
            with self.subTest(change=change), patch.dict(self.policy, change), self.assertRaises(PermissionError):
                self.lookup()
        self.mcp.assert_not_called()

    def test_agent_owns_workspace_and_subject_restrictions(self):
        for target in (None, "Personal", "AgentAccountJira", "AgentAccountJira-alpha___other"):
            with patch.dict(self.policy, target=target), self.assertRaises(PermissionError):
                self.lookup()
        settings = self.runtime.backend.settings
        for change in ({"workspace_ids": ["T2"]}, {"workspace_ids": ["T1", "T2"]},
                       {"jira_agent_account_blocked_subjects": ["subject"]}):
            with patch.dict(settings, change), self.assertRaises(PermissionError):
                self.lookup()
        self.mcp.assert_not_called()
        self.assertEqual(self.lookup()[1]["key"], "QA-1")

    def test_jira_controls_issue_security(self):
        self.issue["fields"]["security"] = {"name": "Engineering"}
        self.assertEqual(self.lookup()[1]["key"], "QA-1")
        self.mcp.return_value = {"isError": True}
        with self.assertRaises(ValueError):
            self.lookup()

    def test_workflow_requires_exact_authenticated_mention(self):
        from agentcore_core.jira_agent_account import lookup
        self.runtime.backend.settings.update(jira_workflow_channels={"U1": "C1"}, allowed_users=[])
        event = dict(self.event, user="U1", type="app_mention", text="<@U2> check QA-1")
        for change in ({"user": "U3"}, {"channel": "C2"}, {"type": "message"},
                       {"subtype": "message_changed"}, {"text": "check QA-1"}):
            with self.subTest(change=change), self.assertRaises(PermissionError):
                lookup(self.runtime, self.actor, {**event, **change}, "QA-1", workflow_bot_user_id="U2")
        self.mcp.assert_not_called()
        audit, card = lookup(self.runtime, self.actor, event, "QA-1", workflow_bot_user_id="U2")
        self.assertEqual(card["key"], "QA-1")
        self.assertEqual(audit["trigger"], "workflow_mention")
        self.runtime.backend.token.assert_not_called()
        self.runtime.store.status.assert_not_called()

    def test_wrapped_issue_and_text_fallback(self):
        import json
        for result in ({"structuredContent": {"issue": self.issue}},
                       {"structuredContent": {}, "content": [{"type": "text", "text": json.dumps(self.issue)}]}):
            self.mcp.return_value = result
            self.assertEqual(self.lookup()[1], {"key": "QA-1", "summary": "A", "status": "Open"})

    def test_upstream_error_contains_no_issue_data(self):
        self.mcp.return_value = {"structuredContent": {"errorMessages": ["private upstream message"]}}
        with self.assertLogs("agentcore_core.jira_agent_account", level="WARNING") as logs:
            with self.assertRaisesRegex(ValueError, "upstream_error_envelope"):
                self.lookup()
        self.assertNotIn("private upstream message", str(logs.output))

    def test_moved_or_malformed_issue(self):
        for delta in ({"key": "QA-2"}, {"fields": {}}):
            with self.subTest(delta=delta), patch.dict(self.issue, delta), self.assertRaises((PermissionError, ValueError)):
                self.lookup()
