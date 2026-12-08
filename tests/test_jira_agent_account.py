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
        table = Mock()
        card = {"key": "QA-1", "summary": "Card summary", "status": "Open"}
        with patch("agentcore_core.jira_agent_account.lookup", return_value=(table, "request", card)):
            await deliver(None, self.actor, self.event, "QA-1", client)
        self.assertEqual(client.chat_postMessage.await_args.kwargs["channel"], "U1")
        self.assertNotIn("Card summary", str(client.chat_postEphemeral.await_args))
        self.assertEqual(table.update_item.call_args.kwargs["ExpressionAttributeValues"][":new"], "delivered")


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
                            "jira_agent_account_client_secret_arn": "secret"}
        backend.region = "us-east-1"
        self.runtime.providers = {"gateway": Mock()}
        self.runtime.store.status.return_value.state = "connected"
        self.policy = {"enabled": True, "workspace": "T1", "members": {"U1": "subject"}, "blocked": [],
                       "issues": {"QA-1": "123"}, "cloud_id": "site", "issuer": "issuer", "user_scope": "scope",
                       "user_client_id": "user", "audit_table": "audit", "policy_version": "v1",
                       "client_id": "machine", "client_secret": "test", "scope": "delegated/read",
                       "token_endpoint": "https://test.auth.us-east-1.amazoncognito.com/oauth2/token"}
        session = backend.session_factory.return_value
        client = session.client.return_value
        client.get_secret_value.side_effect = lambda **kwargs: {"SecretString": json.dumps(self.policy)}
        client.get_user.return_value = {"UserAttributes": [{"Name": "sub", "Value": "subject"}]}
        claims = {"iss": "issuer", "sub": "subject", "client_id": "user", "scope": "scope", "token_use": "access"}
        encoded = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode()
        backend.token.return_value = {"accessToken": f"x.{encoded}.x"}
        self.table = session.table.return_value
        backend.http.post.return_value.json.return_value = {"access_token": "machine-token"}
        self.mcp = self.enterContext(patch("agentcore_core.jira_agent_account.call_mcp"))
        self.issue = {"id": "123", "key": "QA-1", "fields": {"summary": "A", "status": {"name": "Open"},
                                                               "security": None, "description": "hidden"}}
        self.mcp.return_value = {"structuredContent": self.issue}

    def lookup(self):
        from agentcore_core.jira_agent_account import lookup
        return lookup(self.runtime, self.actor, self.event, "QA-1")

    def test_uses_machine_token_and_immutable_issue(self):
        _, _, card = self.lookup()
        self.assertEqual(card, {"key": "QA-1", "summary": "A", "status": "Open"})
        _, token, tool, args = self.mcp.call_args.args
        self.assertEqual((token, tool, args["issueIdOrKey"]), ("machine-token", "AgentAccountJira___getJiraIssue", "123"))
        self.assertEqual(self.table.put_item.call_args.kwargs["Item"]["member"], "U1")

    def test_fail_closed_before_dispatch(self):
        for change in ({"enabled": False}, {"members": {}}, {"members": {"U1": "other"}},
                       {"blocked": ["subject"]}, {"issues": {}}, {"workspace": "T2"}):
            with self.subTest(change=change), patch.dict(self.policy, change), self.assertRaises(PermissionError):
                self.lookup()
        self.table.put_item.side_effect = RuntimeError()
        with self.assertRaises(RuntimeError):
            self.lookup()
        self.mcp.assert_not_called()

    def test_duplicate_and_restricted_or_moved_issue(self):
        from botocore.exceptions import ClientError
        self.table.put_item.side_effect = ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "PutItem")
        self.assertIsNone(self.lookup())
        self.mcp.assert_not_called()
        self.table.put_item.side_effect = None
        for delta in ({"id": "321"}, {"key": "QA-2"}, {"fields": {}}, {"fields": {"security": "restricted"}}):
            with self.subTest(delta=delta), patch.dict(self.issue, delta), self.assertRaises((PermissionError, KeyError)):
                self.lookup()
