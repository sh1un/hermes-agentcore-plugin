"""Exercise unavailable-tool diagnostics without credentials or a Hermes runtime."""
from contextlib import redirect_stdout
from pathlib import Path
from io import BytesIO, StringIO
import json
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from agentcore_core.doctor import report, run


class DoctorTests(unittest.TestCase):
    def check(self, *, configured=True, registered=True, selected=True, visible=True):
        registry = Mock()
        registry.get_entry.return_value = object() if registered else None
        selector = Mock(return_value=["terminal", "agentcore"] if selected else ["terminal"])
        definitions = Mock(return_value=[{"function": {"name": "agentcore_jira_read"}}] if visible else [])
        result = report("/private/settings.toml" if configured else None,
                        {"secret": "must-not-appear"}, registry, selector, definitions,
                        tools=("agentcore_jira_read",) if configured else ())
        self.assertNotIn("must-not-appear", json.dumps(result))
        self.assertNotIn("/private/settings.toml", json.dumps(result))
        return result, selector, definitions

    def test_gateway_without_jira(self):
        registry = Mock()
        registry.get_entry.side_effect = lambda name: object() if name == "agentcore_gateway" else None
        result = report("settings.toml", {}, registry, Mock(return_value=["agentcore"]),
                        Mock(return_value=[{"function": {"name": "agentcore_gateway"}}]), tools=("agentcore_gateway",))
        self.assertTrue(result["registered"])
        self.assertTrue(result["slack_catalog_contains_tool"])

    def test_missing_configuration_is_not_reported_as_healthy(self):
        result, selector, definitions = self.check(configured=False)
        self.assertEqual(result["configuration"], "missing")
        self.assertFalse(result["registered"])
        self.assertEqual(result["missing_registrations"], [])
        self.assertFalse(result["slack_catalog_contains_tool"])
        selector.assert_not_called()
        definitions.assert_not_called()

    def test_registered_tool_can_still_be_hidden_from_slack(self):
        result, _, _ = self.check(selected=False, visible=False)
        self.assertTrue(result["registered"])
        self.assertFalse(result["slack_toolset_enabled"])
        self.assertFalse(result["slack_catalog_contains_tool"])

    def test_selected_toolset_does_not_prove_tool_was_registered(self):
        result, _, _ = self.check(registered=False, visible=False)
        self.assertTrue(result["slack_toolset_enabled"])
        self.assertFalse(result["registered"])
        self.assertFalse(result["slack_catalog_contains_tool"])

    def test_healthy_report_checks_actual_model_catalog(self):
        result, selector, definitions = self.check()
        self.assertTrue(result["slack_catalog_contains_tool"])
        self.assertEqual(selector.call_args.args[1], "slack")
        definitions.assert_called_once_with(enabled_toolsets=["agentcore", "terminal"],
                                            quiet_mode=True, skip_tool_search_assembly=True)
        self.assertEqual(result["scope"], "current_process_and_profile_only")


class DoctorCommandTests(unittest.TestCase):
    def invoke(self, settings, registered, visible):
        registry = Mock()
        registry.get_entry.side_effect = lambda name: object() if name in registered else None
        modules = {
            "hermes_cli.config": SimpleNamespace(load_config_readonly=lambda: {}),
            "hermes_cli.tools_config": SimpleNamespace(_get_platform_tools=lambda *_: ["agentcore"]),
            "tools.registry": SimpleNamespace(registry=registry),
            "model_tools": SimpleNamespace(get_tool_definitions=lambda **_: [
                {"function": {"name": name}} for name in visible
            ]),
        }
        path = "/private/settings.toml"
        ctx = Mock()
        ctx.get_config.return_value = path
        sample = (Path(__file__).resolve().parents[1] / "examples/hermes-agentcore-plugin.toml").read_text()
        stream = BytesIO((settings + "\n" + sample + '\nidentity_provider = "must-not-appear"').encode())
        output = StringIO()
        code = 0
        with patch.dict(sys.modules, modules), patch("builtins.open", return_value=stream), redirect_stdout(output):
            try:
                run(ctx, SimpleNamespace())
            except SystemExit as exc:
                code = exc.code
        self.assertNotIn("must-not-appear", output.getvalue())
        self.assertNotIn(path, output.getvalue())
        line = output.getvalue().splitlines()[1]
        return code, json.loads(line) if line.startswith("{") else None

    def test_default_profile_checks_only_the_gateway(self):
        gateway = ("agentcore_gateway",)
        code, result = self.invoke('', gateway, gateway)
        self.assertEqual(code, 0)
        self.assertTrue(result["discovery_visible"])

    def test_disabled_guardrail_does_not_require_hooks(self):
        gateway = ("agentcore_gateway",)
        code, result = self.invoke('guardrail = { enabled = false }', gateway, gateway)
        self.assertEqual(code, 0)
        self.assertFalse(result["guardrail_enabled"])
        self.assertNotIn("guardrail_ready", result)

    def test_guardrail_must_run_before_formatters(self):
        from agentcore_core import guardrail
        manager = Mock()
        manager.iter_hook_callbacks.return_value = [guardrail.register_guardrail]
        gateway = ("agentcore_gateway",)
        with patch.dict(sys.modules, {"hermes_cli.plugins": SimpleNamespace(get_plugin_manager=lambda: manager)}):
            for callbacks, expected in [([], 1), ([report, guardrail.register_guardrail], 1),
                                        ([guardrail.register_guardrail, report], 0)]:
                manager.held_transforms.return_value = callbacks
                code, result = self.invoke('guardrail = { id = "example123", version = "1" }', gateway, gateway)
                self.assertEqual(code, expected)
                self.assertEqual(result["guardrail_ready"], expected == 0)

    def test_configured_shortcut_must_be_registered_and_visible(self):
        settings = 'jira_read_target = "Example"'
        gateway = ("agentcore_gateway",)
        both = gateway + ("agentcore_jira_read",)
        for registered, visible in [(gateway, both), (both, gateway), (both, both)]:
            with self.subTest(registered=registered, visible=visible):
                code, result = self.invoke(settings, registered, visible)
                self.assertEqual(code, 0 if registered == visible else 1)
                self.assertEqual(result["registered"], registered == both)
                self.assertEqual(result["slack_catalog_contains_tool"], visible == both)
                self.assertEqual(result["missing_registrations"], sorted(set(both) - set(registered)))
                self.assertEqual(result["missing_from_slack"], sorted(set(both) - set(visible)))
                self.assertTrue(result["discovery_registered"])
                self.assertTrue(result["discovery_visible"])

    def test_unsupported_configuration_is_reported_without_values(self):
        code, result = self.invoke('mode = "direct"', (), ())
        self.assertEqual(code, 1)
        self.assertIsNone(result)
