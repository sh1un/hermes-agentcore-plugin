"""Identity-managed Cognito tokens and Gateway tools for an existing Slack agent.

The platform hosts session binding. This plugin has no callback listener and no
permission to complete OAuth sessions. All authorization artifacts stay native.
"""
import atexit
import asyncio
import json
from pathlib import Path
import re
import secrets
import time
from weakref import WeakValueDictionary
from urllib.parse import urlsplit

from .catalog import CatalogRequest, register_catalog, validate_target
from .connections import LazyStore, Store, SlackIdentity, ConnectionRejected
from .runtime import AgentCore, Pending, Provider, Runtime

TOOLS = {"getAccessibleAtlassianResources": "JiraRovoTarget___getAccessibleAtlassianResources",
         "getJiraIssue": "JiraRovoTarget___getJiraIssue"}


def validate_settings(raw):
    s = dict(raw)
    required = ("region", "workload", "credential_provider", "agent_role_arn", "return_url",
                "binding_api_url", "gateway_url", "portal_url", "workspace_ids", "allowed_users", "data_dir", "scopes")
    if s.get("mode") != "vault_gateway" or any(not s.get(key) for key in required):
        raise ValueError("Missing Vault Gateway settings")
    if not re.fullmatch(r"[a-z]{2}(?:-gov)?-[a-z]+-\d", s["region"]):
        raise ValueError("Invalid region")
    for key in ("workload", "credential_provider"):
        if not re.fullmatch(r"[A-Za-z0-9_-]{3,128}", s[key]):
            raise ValueError("Invalid Identity resource name")
    if not re.fullmatch(r"arn:aws:iam::[0-9]{12}:role/[A-Za-z0-9_/-]+", s["agent_role_arn"]):
        raise ValueError("Invalid platform access role")
    if not isinstance(s["workspace_ids"], list) or len(s["workspace_ids"]) != 1 or not isinstance(s["allowed_users"], list):
        raise ValueError("One approved Slack workspace and explicit members required")
    for user in s["allowed_users"]:
        SlackIdentity(s["workspace_ids"][0], user)
    urls = {key: urlsplit(s[key]) for key in ("return_url", "binding_api_url", "gateway_url", "portal_url")}
    for url in urls.values():
        if (url.scheme != "https" or not url.hostname or url.username or url.password
                or url.port not in (None, 443) or url.query or url.fragment):
            raise ValueError("Invalid HTTPS endpoint")
    api = urls["binding_api_url"]
    if (not re.fullmatch(r"[a-z0-9]+\.execute-api\." + re.escape(s["region"]) + r"\.amazonaws\.com", api.hostname)
            or api.path != "/bindings/requests" or urls["return_url"].netloc != api.netloc
            or urls["return_url"].path != "/oauth/agentcore/callback"):
        raise ValueError("Expected the platform's regional binding API and callback")
    gateway = urls["gateway_url"]
    if (gateway.path != "/mcp" or not re.fullmatch(r"[a-z0-9-]+\.gateway\.bedrock-agentcore\."
            + re.escape(s["region"]) + r"\.amazonaws\.com", gateway.hostname)):
        raise ValueError("Expected the regional Gateway endpoint")
    params = s.setdefault("custom_parameters", {})
    if not isinstance(params, dict) or set(params) - {"identity_provider"} or any(v != "Google" for v in params.values()):
        raise ValueError("Only a stable Google login hint is supported")
    scopes = s["scopes"]
    if (not isinstance(scopes, list) or not 1 <= len(scopes) <= 32 or "openid" not in scopes
            or any(not isinstance(scope, str) or not re.fullmatch(r"[\x21\x23-\x5b\x5d-\x7e]{1,256}", scope) for scope in scopes)
            or len(set(scopes)) != len(scopes)):
        raise ValueError("Configure explicit OAuth scopes supplied by the platform operator")
    if "gateway_tool_target" in s:
        validate_target(s["gateway_tool_target"])
        if "tools" in s:
            raise ValueError("Choose either discovery or a static mapping")
    if s.get("tools", TOOLS) != TOOLS:
        raise ValueError("Use the reviewed Jira read tools")
    if "binding_role_arn" in s:
        raise ValueError("Agents must not receive binding-role credentials")
    if s.get("jira_agent_account_enabled") is True and not s.get("jira_agent_account_client_secret_arn"):
        raise ValueError("The delegation client secret ARN is required")
    return s


class CognitoVault(AgentCore):
    def __init__(self, settings, session_factory, http):
        super().__init__(None, settings["region"], settings["workload"], settings["return_url"])
        self.settings, self.session_factory, self.http = settings, session_factory, http

    def token(self, identity, provider, state=None, session=None, *, force_authentication=False):
        if type(force_authentication) is not bool:
            raise ValueError("Force authentication must be a boolean")
        if force_authentication and (not state or session is not None):
            raise ValueError("Forced authentication must start a new session")
        client = self.session_factory().client("bedrock-agentcore", region_name=self.region)
        workload = client.get_workload_access_token_for_user_id(
            workloadName=self.workload, userId=identity.subject)["workloadAccessToken"]
        args = dict(workloadIdentityToken=workload, resourceCredentialProviderName=provider.credential_provider,
                    scopes=list(provider.scopes), oauth2Flow="USER_FEDERATION",
                    resourceOauth2ReturnUrl=self.return_url, customParameters=dict(self.settings["custom_parameters"]))
        if force_authentication:
            args["forceAuthentication"] = True
        if state:
            args["customState"] = state
        if session:
            args["sessionUri"] = session
        return client.get_resource_oauth2_token(**args)

    def register_binding(self, identity, session, state):
        from botocore.auth import SigV4Auth
        from botocore.awsrequest import AWSRequest
        data = json.dumps({"user_id": identity.subject, "session_uri": session, "state": state}).encode()
        credentials = self.session_factory().get_credentials().get_frozen_credentials()
        request = AWSRequest(method="POST", url=self.settings["binding_api_url"], data=data,
                             headers={"Content-Type": "application/json"})
        SigV4Auth(credentials, "execute-api", self.region).add_auth(request)
        response = self.http.post(self.settings["binding_api_url"], content=data, headers=dict(request.headers))
        response.raise_for_status()
        if response.status_code != 201:
            raise ConnectionRejected("Binding registration failed")

    def complete(self, identity, session):
        raise ConnectionRejected("Only the independent platform service can complete binding")


class GatewayRuntime(Runtime):
    def __init__(self, store, backend, transport, providers, clock=time.monotonic, *, portal_url=None):
        super().__init__(store, backend, transport, providers, clock)
        self.portal_url = portal_url

    def connect(self, identity, name):
        with self.lock:
            self._purge()
            for pending in self.pending.values():
                if pending.identity == identity and pending.name == name:
                    self._current(pending)
                    response = self.backend.token(identity, self.providers[name], session=pending.session)
                    if response.get("accessToken"):
                        self.store.complete_verified(identity, name, pending.generation)
                        del self.pending[pending.session]
                        return None
                    if response.get("sessionStatus") == "FAILED":
                        self.disconnect(identity, name)
                        raise ConnectionRejected("Sign-in failed. Start again")
                    return pending.url
            return self._start_sign_in(identity, name)

    def home_state(self, identity):
        with self.lock:
            self._purge()
            pending = next((p for p in self.pending.values() if p.identity == identity), None)
            state = self.store.status(identity, "gateway").state
            if state == "connecting" and pending is None:
                self.disconnect(identity, "gateway")
                state = "disconnected"
            return state, pending

    def poll_binding(self, pending):
        with self.lock:
            self._purge()
            if self.pending.get(pending.session) is not pending:
                return "ended"
        response = self.backend.token(pending.identity, self.providers[pending.name], session=pending.session)
        with self.lock:
            self._purge()
            if self.pending.get(pending.session) is not pending:
                return "ended"
            self._current(pending)
            if response.get("accessToken"):
                self.store.complete_verified(pending.identity, pending.name, pending.generation)
                del self.pending[pending.session]
                return "connected"
            if response.get("sessionStatus") == "FAILED":
                self.disconnect(pending.identity, pending.name)
                return "failed"
            return "waiting"

    def reauthenticate(self, identity, name):
        with self.lock:
            self._purge()
            # Replace only this user's local session before clearing the Vault grant.
            # Other users and their pending flows are untouched.
            self.disconnect(identity, name)
            return self._start_sign_in(identity, name, force_authentication=True)

    def _start_sign_in(self, identity, name, *, force_authentication=False):
        if len(self.pending) >= 256:
            raise ConnectionRejected("Too many pending sign-ins")
        generation = self.store.begin(identity, name).generation
        state = secrets.token_urlsafe(32)
        try:
            extra = {"force_authentication": True} if force_authentication else {}
            response = self.backend.token(identity, self.providers[name], state=state, **extra)
            if response.get("accessToken") and not force_authentication:
                self.store.complete_verified(identity, name, generation)
                return None
            # A forced sign-in must produce a browser flow, never silently reconnect.
            url, session = response["authorizationUrl"], response["sessionUri"]
            self.backend.validate_url(url)
            if not re.fullmatch(r"urn:ietf:params:oauth:request_uri:[A-Za-z0-9._~-]{1,900}", session):
                raise ValueError("Invalid authorization session")
            self.backend.register_binding(identity, session, state)
            self.pending[session] = Pending(identity, name, generation, state, session, url, self.clock() + 600)
            return url
        except Exception:
            self.store.disconnect(identity, name)
            raise ConnectionRejected("Sign-in could not be started") from None

    def callback(self, *args):
        raise ConnectionRejected("Binding is hosted by the platform")

    def confirm(self, *args):
        raise ConnectionRejected("Binding is hosted by the platform")

    def catalog(self, identity, request, arguments):
        return self._dispatch(identity, "gateway", request, arguments)

    def _dispatch(self, identity, name, tool, arguments):
        with self.lock:
            previous = self.store.status(identity, name).state
            result = super()._dispatch(identity, name, tool, arguments)
            if result.get("error") == "tool_authorization_required" and self.portal_url:
                # Only the fixed, validated portal entry URL is returned. Never
                # forward the RPC error's one-time authorization URL or state.
                result["authorization_portal_url"] = self.portal_url
            if previous == "connected" and result.get("error") == "connection_required":
                self.disconnect(identity, name)
            return result


def enable(ctx, raw):
    import boto3
    from botocore.config import Config
    import httpx
    from .chat_retry import ChatRetry
    from .jira_agent_account import delegated_issue, deliver, deliver_workflow, workflow_mention
    from .host import task_identity
    from .slack_ui import NativeConnections
    from .transport import call_mcp
    from gateway import session_context as sc
    settings = validate_settings(raw)
    if not callable(getattr(ctx, "register_platform_handler", None)) or any(key not in getattr(sc, "_VAR_MAP", {}) for key in (
            "HERMES_SESSION_PLATFORM", "HERMES_SESSION_SCOPE_ID", "HERMES_SESSION_USER_ID", "HERMES_CRON_SESSION")):
        raise RuntimeError("Hermes native platform handlers and task-local identity are required")
    config = Config(connect_timeout=5, read_timeout=15, retries={"total_max_attempts": 1})
    sts = boto3.client("sts", region_name=settings["region"], config=config)
    def session_factory():
        credentials = sts.assume_role(RoleArn=settings["agent_role_arn"],
            RoleSessionName="hermes-agentcore-plugin", DurationSeconds=900)["Credentials"]
        # A fresh short-lived session per operation avoids persisting credentials
        # or retaining an expired role session in a long-running ECS task.
        return _session(credentials)

    def _session(credentials):
        session = boto3.Session(aws_access_key_id=credentials["AccessKeyId"],
            aws_secret_access_key=credentials["SecretAccessKey"], aws_session_token=credentials["SessionToken"], region_name=settings["region"])
        # Configure all Identity API calls with bounded timeouts.
        class Session:
            def client(self, service, **kwargs):
                return session.client(service, config=config, **kwargs)
            def get_credentials(self):
                return session.get_credentials()
        return Session()

    http = httpx.Client(timeout=10, follow_redirects=False, trust_env=False)
    store = LazyStore(lambda: Store(Path(settings["data_dir"]).expanduser() / "connections.sqlite",
                  settings["region"] + ":" + settings["workload"], frozenset({"gateway"})))
    provider = Provider("gateway", settings["credential_provider"], settings["gateway_url"], tuple(settings["scopes"]))
    target = settings.get("gateway_tool_target")

    def transport(provider, token, tool, arguments):
        # The legacy read helper and Slack retry use the same personal target.
        if isinstance(tool, CatalogRequest):
            if not target or tool.target != target:
                raise ValueError("Invalid discovery target")
        else:
            tool = CatalogRequest(target, "call", tool) if target else TOOLS[tool]
        return call_mcp(provider, token, tool, arguments)
    runtime = GatewayRuntime(store, CognitoVault(settings, session_factory, http), transport, [provider],
                             portal_url=settings["portal_url"])

    class Connections(NativeConnections):
        connection_actions = NativeConnections.connection_actions | {"hac:reauthenticate"}

        async def async_process(self, *, req, resp, next):
            body = req.body
            actions = body.get("actions") or []
            retry = bool(actions and actions[0].get("action_id") in {"hac:retry_issue", "hac:delegate_issue"})
            if retry or body.get("event", {}).get("type") in ("message", "app_mention"):
                try:
                    event = body.get("event", {})
                    if event.get("type") == "app_mention" and settings.get("jira_workflow_channels"):
                        sender = super().identity(body, req.context)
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
                        return await wired[0].click(identity, body, client)
                    event = body.get("event", {})
                    if settings.get("jira_agent_account_enabled") is True:
                        issue = delegated_issue(event, identity, req.context.get("bot_user_id"))
                        if issue:
                            from slack_bolt.response import BoltResponse
                            channel = event["channel"]
                            if (len(self.tasks) >= 32 or wired[0].adapter._early_reject_unauthorized(
                                    identity.member, channel, channel.startswith("D"), thread_id=event.get("thread_ts"))):
                                return BoltResponse(status=403, body="")
                            task = asyncio.create_task(self.safe(deliver(runtime, identity, event, issue, client)))
                            self.tasks.add(task)
                            task.add_done_callback(self.tasks.discard)
                            return BoltResponse(status=200, body="")
                    wired[0].observe(identity, body, client)
                except (KeyError, ValueError, TypeError):
                    if retry:
                        from slack_bolt.response import BoltResponse
                        return BoltResponse(status=403, body="")
            return await super().async_process(req=req, resp=resp, next=next)

        def identity(self, body, context):
            identity = super().identity(body, context)
            if identity.member not in settings["allowed_users"]:
                raise ValueError("Unapproved Slack member")
            return identity

        def __init__(self, runtime, workspaces):
            super().__init__(runtime, workspaces)
            self.watchers = {}
            self.publish_locks = WeakValueDictionary()

        async def watch(self, client, pending):
            delay = 3
            try:
                while True:
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 15)
                    try:
                        outcome = await asyncio.to_thread(runtime.poll_binding, pending)
                    except Exception:
                        if runtime.clock() < pending.expires:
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
            state, pending = await asyncio.to_thread(runtime.home_state, identity)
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
                buttons = [button("Tools Consent Portal", "open", "primary", url=settings["portal_url"]),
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
                    await asyncio.to_thread(runtime.connect, identity, name)
                elif action == "hac:reauthenticate":
                    await asyncio.to_thread(runtime.reauthenticate, identity, name)
                elif action == "hac:disconnect":
                    await asyncio.to_thread(runtime.disconnect, identity, name)
                else:
                    raise ValueError("Unsupported action")
                await self.home(client, identity)
            except Exception:
                await self.home(client, identity, "Sign-in failed or expired. Start again.")

    wired = []
    def wire(app, adapter):
        if wired:
            raise RuntimeError("Only one Slack adapter is supported")
        wired.append(ChatRetry(runtime, adapter, delegation_enabled=settings.get("jira_agent_account_enabled") is True))
        app.use(Connections(runtime, settings["workspace_ids"]))
    def shutdown():
        http.close()
        store.close()
    atexit.register(shutdown)
    ctx.register_platform_handler("slack", wire)
    def requester():
        identity = task_identity(settings["workspace_ids"])
        if identity.member not in settings["allowed_users"]:
            raise ValueError("Unapproved user")
        return identity

    if target:
        register_catalog(ctx, target, requester, runtime)

    def execute(args, **kwargs):
        try:
            if not isinstance(args, dict) or set(args) != {"tool", "arguments"}:
                return json.dumps({"error": "invalid_arguments"})
            identity = requester()
            if wired:
                return json.dumps(wired[0].execute(identity, args["tool"], args["arguments"]))
            return json.dumps(runtime.execute(identity, "gateway", args["tool"], args["arguments"]))
        except Exception:
            return json.dumps({"error": "identity_unavailable"})
    ctx.register_tool(name="agentcore_jira_read", toolset="agentcore", handler=execute,
        schema={"name": "agentcore_jira_read", "description": "Read Jira through AgentCore Gateway as the current Slack user. If tool_authorization_required is returned, show the authorization_portal_url link and ask the user to connect Jira / Atlassian, then retry. If action_required is returned, tell the user to use the private Slack buttons or open app Home and ask again.",
            "parameters": {"type": "object", "additionalProperties": False, "required": ["tool", "arguments"],
                "properties": {"tool": {"type": "string", "enum": list(TOOLS)}, "arguments": {"type": "object"}}}})
    return runtime
