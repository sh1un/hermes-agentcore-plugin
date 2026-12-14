"""Optional Jira issue reads, Slack retries and agent account workflows."""
import asyncio
import json

from .gateway_ui import GatewayConnections
from .slack_ui import NativeConnections


def register_jira_shortcut(ctx, runtime, settings, requester, shortcut):
    from .chat_retry import ChatRetry
    from .jira_agent_account import delegated_issue, deliver, deliver_workflow, workflow_mention

    class JiraConnections(GatewayConnections):
        async def async_process(self, *, req, resp, next):
            body = req.body
            actions = body.get("actions") or []
            retry = bool(actions and actions[0].get("action_id") in {"hac:retry_issue", "hac:delegate_issue"})
            if retry or body.get("event", {}).get("type") in ("message", "app_mention"):
                try:
                    event = body.get("event", {})
                    if event.get("type") == "app_mention" and settings.get("jira_workflow_channels"):
                        sender = NativeConnections.identity(self, body, req.context)
                        bot_user_id = req.context.get("bot_user_id")
                        if workflow_mention(settings, sender, event, bot_user_id):
                            from slack_bolt.response import BoltResponse
                            if len(self.tasks) >= 32:
                                return BoltResponse(status=503, body="")
                            task = asyncio.create_task(self.safe(deliver_workflow(
                                runtime, sender, event, bot_user_id, req.context["client"])))
                            self.tasks.add(task)
                            task.add_done_callback(self.tasks.discard)
                            return BoltResponse(status=200, body="")
                    identity = self.identity(body, req.context)
                    client = req.context["client"]
                    if retry:
                        from slack_bolt.response import BoltResponse
                        if body.get("type") != "block_actions":
                            return BoltResponse(status=403, body="")
                        return await retry_handler.click(identity, body, client)
                    event = body.get("event", {})
                    if settings.get("jira_agent_account_enabled") is True:
                        issue = delegated_issue(event, identity, req.context.get("bot_user_id"))
                        if issue:
                            from slack_bolt.response import BoltResponse
                            channel = event["channel"]
                            if (len(self.tasks) >= 32 or retry_handler.adapter._early_reject_unauthorized(
                                    identity.member, channel, channel.startswith("D"), thread_id=event.get("thread_ts"))):
                                return BoltResponse(status=403, body="")
                            task = asyncio.create_task(self.safe(deliver(runtime, identity, event, issue, client)))
                            self.tasks.add(task)
                            task.add_done_callback(self.tasks.discard)
                            return BoltResponse(status=200, body="")
                    retry_handler.observe(identity, body, client)
                except (KeyError, ValueError, TypeError):
                    if retry:
                        from slack_bolt.response import BoltResponse
                        return BoltResponse(status=403, body="")
            return await super().async_process(req=req, resp=resp, next=next)

    retry_handler = None

    def create_ui(adapter):
        nonlocal retry_handler
        retry_handler = ChatRetry(runtime, adapter, delegation_enabled=settings.get("jira_agent_account_enabled") is True)
        return JiraConnections(runtime, settings)

    def execute(args, **kwargs):
        try:
            if not isinstance(args, dict) or set(args) != {"tool", "arguments"}:
                return json.dumps({"error": "invalid_arguments"})
            identity = requester()
            if retry_handler is not None:
                return json.dumps(retry_handler.execute(identity, args["tool"], args["arguments"]))
            return json.dumps(runtime.execute(identity, "gateway", args["tool"], args["arguments"]))
        except Exception:
            return json.dumps({"error": "identity_unavailable"})
    ctx.register_tool(name=shortcut.name, toolset="agentcore", handler=execute,
        schema={"name": shortcut.name, "description": "Read Jira through AgentCore Gateway as the current Slack user. If tool_authorization_required is returned, show the authorization_portal_url link and ask the user to connect Jira / Atlassian, then retry. If action_required is returned, tell the user to use the private Slack buttons or open app Home and ask again.",
            "parameters": {"type": "object", "additionalProperties": False, "required": ["tool", "arguments"],
                "properties": {"tool": {"type": "string", "enum": list(shortcut.read_arguments)}, "arguments": {"type": "object"}}}})
    return create_ui
