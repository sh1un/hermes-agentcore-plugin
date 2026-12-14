"""Gateway catalog acceptance tests for model-facing pagination and target isolation."""
import json
import unittest
from unittest.mock import Mock

from agentcore_core.catalog import CatalogRequest, discover, register_catalog
from test_catalog import CatalogFixture, page


class SingleTargetPaginationTests(CatalogFixture):
    def setUp(self):
        self.enable_catalog(gateway_tool_target="Files")

    def test_single_target_configuration_keeps_short_names(self):
        self.assertIsNone(self.read)
        self.session.list_tools.return_value = page("Files___edit", "Chat___read", "Files___list")
        self.assertEqual(json.loads(self.execute({"action": "list", "limit": 1})),
                         {"result": {"tools": ["edit"], "next_offset": 1}})


class CatalogPaginationTests(CatalogFixture):
    def setUp(self):
        self.enable_catalog(gateway_discovery=True)

    def test_large_list_can_be_read_in_order_without_exceeding_result_limit(self):
        names = ["Files___" + "x" * 118 + str(i).zfill(4) for i in range(515)]
        self.assertGreater(len(json.dumps(names)), 65536)
        self.session.list_tools.return_value = page(*reversed(names))
        request = {"action": "list"}
        collected = []
        for expected_count in [100, 200, 200, 15]:
            response = self.execute(request)
            self.assertLess(len(response), 65536)
            result = json.loads(response)["result"]
            self.assertEqual(len(result["tools"]), expected_count)
            collected.extend(result["tools"])
            if len(collected) < len(names):
                self.assertEqual(result["next_offset"], len(collected))
                request.update(offset=result["next_offset"], limit=200)
        self.assertNotIn("next_offset", result)
        self.assertEqual(collected, names)
        self.session.call_tool.assert_not_awaited()

    def test_offsets_count_unique_visible_names_across_upstream_pages(self):
        self.session.list_tools.side_effect = [
            page("Chat___search", "Files___search", "invalid", cursor="private-server-cursor"),
            page("Chat___search", "Files___read"),
        ]
        result = json.loads(self.execute({"action": "list", "offset": 1, "limit": 1}))
        self.assertEqual(result, {"result": {"tools": ["Files___read"], "next_offset": 2}})
        self.assertEqual(self.session.list_tools.await_args.kwargs["params"].cursor, "private-server-cursor")

    def test_next_page_refreshes_identity_and_visibility(self):
        self.session.list_tools.side_effect = [
            page("Files___open", "Files___private"),
            page("Chat___open", "Chat___search"),
        ]
        first = json.loads(self.execute({"action": "list", "limit": 1}))["result"]
        self.runtime.connect(self.bob, "gateway")
        self.requester.return_value = self.bob
        result = json.loads(self.execute({"action": "list", "offset": first["next_offset"]}))
        self.assertEqual(result, {"result": {"tools": ["Chat___search"]}})

    def test_paging_is_validated_before_authentication_and_only_allowed_for_list(self):
        for extra in [{"offset": True}, {"offset": -1}, {"offset": 1.5}, {"offset": "1"},
                      {"limit": 0}, {"limit": 201}, {"limit": True}, {"limit": None}, {"cursor": "private"}]:
            with self.subTest(extra=extra):
                self.assertIn("invalid_arguments", self.execute({"action": "list", **extra}))
        self.assertIn("invalid_arguments", self.execute({"action": "describe", "tool": "Files___open", "limit": 1}))
        self.assertIn("invalid_arguments", self.execute({"action": "call", "tool": "Files___write",
                                                         "arguments": {}, "offset": 0}))
        self.requester.assert_not_called()
        self.session.call_tool.assert_not_awaited()

    def test_more_than_64_upstream_pages(self):
        names = [f"Files___op{i:03}" for i in range(70)]
        self.session.list_tools.side_effect = [
            page(name, cursor=str(i + 1) if i + 1 < len(names) else None)
            for i, name in enumerate(names)
        ]
        self.assertEqual(json.loads(self.execute({"action": "list"})), {"result": {"tools": names}})


class ExcludedTargetsTests(unittest.IsolatedAsyncioTestCase):
    async def test_excluded_targets_are_filtered_before_paging_or_selecting_tools(self):
        from unittest.mock import AsyncMock
        session = AsyncMock()
        session.list_tools.return_value = page("Automation___read", "Files___list")
        excluded = frozenset({"Automation"})
        request = CatalogRequest(None, "list", excluded_targets=excluded, limit=1)
        self.assertEqual(await discover(session, request), {"tools": ["Files___list"]})
        for target, name in [(None, "Automation___read"), ("Automation", "read")]:
            for action in ["describe", "call"]:
                request = CatalogRequest(target, action, name, excluded_targets=excluded)
                self.assertEqual(await discover(session, request), {"error": "tool_unavailable"})

    def test_registration_exposes_only_public_paging_options_and_rejects_excluded_calls(self):
        ctx, runtime, requester = Mock(), Mock(), Mock()
        register_catalog(ctx, None, requester, runtime, excluded_targets=frozenset({"Automation"}))
        registration = ctx.register_tool.call_args.kwargs
        properties = registration["schema"]["parameters"]["properties"]
        self.assertEqual(set(properties), {"action", "tool", "arguments", "offset", "limit"})
        self.assertEqual(properties["limit"]["maximum"], 200)
        handler = registration["handler"]
        self.assertIn("invalid_arguments", handler({"action": "call", "tool": "Automation___read",
                                                    "arguments": {}}))
        requester.assert_not_called()
        runtime.catalog.assert_not_called()
