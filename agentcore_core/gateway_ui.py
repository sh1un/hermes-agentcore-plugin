"""Slack native middleware, consumed before conversation listeners and history."""
import asyncio
from weakref import WeakValueDictionary

from slack_bolt.middleware.async_middleware import AsyncMiddleware
from slack_bolt.response import BoltResponse

from .connections import SlackIdentity


class GatewayConnections(AsyncMiddleware):
    connection_actions = frozenset({"hac:connect", "hac:reauthenticate", "hac:disconnect"})

    def __init__(self, runtime, settings):
        self.runtime = runtime
        self.settings = settings
        self.workspaces = frozenset(settings["workspace_ids"])
        self.tasks = set()
        self.watchers = {}
        self.publish_locks = WeakValueDictionary()

    def installation_identity(self, body, context):
        team = body.get("team_id") or body.get("team", {}).get("id")
        user = body.get("user")
        user = user.get("id") if isinstance(user, dict) else user
        user = user or body.get("event", {}).get("user")
        # Bolt middleware has already authenticated the installation. Reject mismatch.
        if (team not in self.workspaces or context.get("team_id") != team
                or not context.get("authorize_result")):
            raise ValueError("Untrusted installation")
        return SlackIdentity(team, user)

    def identity(self, body, context):
        identity = self.installation_identity(body, context)
        if identity.member not in self.settings["allowed_users"]:
            raise ValueError("Unapproved Slack member")
        return identity

    async def async_process(self, *, req, resp, next):
        body = req.body
        # Consume recognizable auth artifacts pasted into ordinary chat locally.
        text = body.get("event", {}).get("text", "")
        if isinstance(text, str) and ("HAC-" in text or "identities/oauth2/authorize" in text):
            return BoltResponse(status=200, body="")
        home = body.get("event", {}).get("type") == "app_home_opened"
        actions = body.get("actions", [])
        action = actions[0] if actions else {}
        aid = action.get("action_id", "")
        view = body.get("view", {})
        if body.get("type") == "view_submission" and view.get("callback_id", "").startswith("hac:"):
            return BoltResponse(status=200, body="")
        if not home and not aid.startswith("hac:"):
            return await next()
        try:
            identity = self.identity(body, req.context)
            if len(self.tasks) >= 32:
                raise ValueError("Busy")
            client = req.context["client"]
            if home:
                work = self.home(client, identity)
            elif aid == "hac:open":
                return BoltResponse(status=200, body="")
            else:
                name = action.get("value")
                if body.get("type") != "block_actions" or name != "gateway" or aid not in self.connection_actions:
                    raise ValueError("Invalid action")
                work = self.action(client, identity, name, aid)
            task = asyncio.create_task(self.safe(work))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)
            return BoltResponse(status=200, body="")
        except Exception:
            return BoltResponse(status=403, body="Connection action rejected")

    async def safe(self, work):
        try:
            await work
        except Exception:
            # Never let Slack/Bolt serialize exceptions containing OAuth data.
            pass

    async def watch(self, client, pending):
        delay = 3
        try:
            while True:
                await asyncio.sleep(delay)
                delay = min(delay * 2, 15)
                try:
                    outcome = await asyncio.to_thread(self.runtime.poll_binding, pending)
                except Exception:
                    if self.runtime.clock() < pending.expires:
                        continue
                    outcome = "ended"
                if outcome != "waiting":
                    notice = "" if outcome == "connected" else "Sign-in ended. Start again to continue."
                    await self.home(client, pending.identity, notice)
                    return
        finally:
            if self.watchers.get(pending.identity) is asyncio.current_task():
                self.watchers.pop(pending.identity)

    async def home(self, client, identity, notice=""):
        lock = self.publish_locks.setdefault(identity, asyncio.Lock())
        async with lock:
            await self.publish_home(client, identity, notice)

    async def publish_home(self, client, identity, notice):
        state, pending = await asyncio.to_thread(self.runtime.home_state, identity)
        def plain(label):
            return {"type": "plain_text", "text": label}
        def button(label, action, style=None, **options):
            element = {"type": "button", "text": plain(label), "action_id": "hac:" + action,
                       "value": "gateway", **options}
            if style:
                element["style"] = style
            return element
        def confirm(label, message):
            return {"title": plain(label + "?"), "text": plain(message), "confirm": plain(label),
                    "deny": plain("Keep current session"), "style": "danger"}

        if pending:
            message = "Finish signing in with your browser. This page updates automatically."
            buttons = [button("Open sign-in", "open", "primary", url=pending.url),
                       button("Cancel sign-in", "disconnect", "danger")]
        elif state == "connected":
            message = "Signed in. Manage your tool authorizations in the portal."
            buttons = [button("Tools Consent Portal", "open", "primary", url=self.settings["portal_url"]),
                       button("Sign in again", "reauthenticate", confirm=confirm("Sign in again",
                              "Restart browser verification for your account.")),
                       button("Sign out", "disconnect", "danger", confirm=confirm("Sign out",
                              "Close your connection on this agent. Your provider authorizations stay active."))]
        else:
            message = notice or "Sign in to use gateway tools."
            buttons = [button("Sign in", "connect", "primary")]
        blocks = [{"type": "header", "text": plain("Gateway Connections")},
                  {"type": "section", "text": plain(message)}, {"type": "actions", "elements": buttons}]
        await client.views_publish(user_id=identity.member, view={"type": "home", "blocks": blocks})
        current = self.watchers.get(identity)
        if pending and (not current or current.get_name() != str(pending.generation)):
            if current and current is not asyncio.current_task():
                current.cancel()
            self.watchers[identity] = asyncio.create_task(self.safe(self.watch(client, pending)),
                                                        name=str(pending.generation))
        elif not pending and current and current is not asyncio.current_task():
            current.cancel()

    async def action(self, client, identity, name, action):
        try:
            if action == "hac:connect":
                await asyncio.to_thread(self.runtime.connect, identity, name)
            elif action == "hac:reauthenticate":
                await asyncio.to_thread(self.runtime.reauthenticate, identity, name)
            elif action == "hac:disconnect":
                await asyncio.to_thread(self.runtime.disconnect, identity, name)
            else:
                raise ValueError("Unsupported action")
            await self.home(client, identity)
        except Exception:
            await self.home(client, identity, "Sign-in failed or expired. Start again.")
