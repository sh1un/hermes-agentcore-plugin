import unittest
from unittest.mock import Mock

from agentcore_core.guardrail import register_guardrail, validate_guardrail


class GuardrailTests(unittest.TestCase):
    def setUp(self):
        self.ctx = Mock()
        self.api = Mock()
        self.api.apply_guardrail.return_value = {"action": "NONE"}
        register_guardrail(self.ctx, self.api, {"id": "example123", "version": "1"})
        before, after = self.ctx.register_hook.call_args_list
        self.assertEqual(before.args[0], "pre_llm_call")
        self.assertEqual(after.args[0], "transform_llm_output")
        self.assertEqual(after.kwargs, {"hold_stream": True})
        self.before, self.after = before.args[1], after.args[1]

    def test_only_current_turn_text_is_checked(self):
        for platform in ("slack", "cron"):
            self.api.reset_mock()
            self.assertIsNone(self.before(platform=platform, user_message="question",
                                          conversation_history=["private-history"]))
            self.assertIsNone(self.after(platform=platform, response_text="answer"))
            self.assertEqual(self.api.apply_guardrail.call_count, 2)
            for call, text in zip(self.api.apply_guardrail.call_args_list, ("question", "answer")):
                self.assertEqual(call.kwargs, dict(guardrailIdentifier="example123", guardrailVersion="1",
                    source="INPUT", content=[{"text": {"text": text, "qualifiers": ["query"]}}]))

    def test_denied_or_unknown_does_not_expose_text(self):
        for result in ({"action": "GUARDRAIL_INTERVENED"}, {}, None):
            self.api.apply_guardrail.return_value = result
            with self.assertLogs("agentcore.guardrail", "WARNING") as logs:
                block = self.before(platform="slack", user_message="private-input")
                reply = self.after(platform="cron", response_text="private-output")
            self.assertEqual(block["action"], "block")
            self.assertTrue(reply)
            self.assertNotIn("private", str(logs.output) + str(block) + reply)

    def test_timeout_stops_both_paths(self):
        self.api.apply_guardrail.side_effect = TimeoutError("private-error")
        with self.assertLogs("agentcore.guardrail", "WARNING") as logs:
            block = self.before(platform="cron", user_message="question")
            reply = self.after(platform="slack", response_text="answer")
        self.assertEqual(block["action"], "block")
        self.assertTrue(reply)
        self.assertNotIn("private-error", str(logs.output) + str(block) + reply)

    def test_cli_is_not_sent_to_bedrock(self):
        self.assertIsNone(self.before(platform="cli", user_message="question"))
        self.assertIsNone(self.after(platform="cli", response_text="answer"))
        self.api.apply_guardrail.assert_not_called()

    def test_requires_published_version(self):
        for cfg in ({}, None, {"id": "example123", "version": "DRAFT"},
                    {"id": "example123", "version": "0"}, {"id": "", "version": "1"}):
            with self.assertRaises(ValueError):
                validate_guardrail(cfg)
