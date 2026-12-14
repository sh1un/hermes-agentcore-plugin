"""Slack App Home for the platform-managed sign-in flow."""
import asyncio
from weakref import WeakValueDictionary

from .slack_ui import NativeConnections


class GatewayConnections(NativeConnections):
    connection_actions = NativeConnections.connection_actions | {"hac:reauthenticate"}

    def identity(self, body, context):
        identity = super().identity(body, context)
        if identity.member not in self.settings["allowed_users"]:
            raise ValueError("Unapproved Slack member")
        return identity

    def __init__(self, runtime, settings):
        super().__init__(runtime, settings["workspace_ids"])
        self.settings = settings
        self.watchers = {}
        self.publish_locks = WeakValueDictionary()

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

    async def home(self, client, identity, notice="", url=None, active=None):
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

    async def action(self, client, identity, name, action, trigger):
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
