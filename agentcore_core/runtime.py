"""Native OAuth lifecycle and per-user tool dispatch."""
from dataclasses import dataclass
import re
import json
import secrets
import threading
import time

from .connections import Connection, ConnectionRejected, SlackIdentity
from .transport import ToolAuthorizationRequired


@dataclass(frozen=True)
class Provider:
    name: str
    credential_provider: str
    endpoint: str
    scopes: tuple[str, ...]


@dataclass(repr=False)
class Pending:
    identity: SlackIdentity
    name: str
    generation: int
    state: str
    session: str
    url: str
    expires: float


class GatewayRuntime:
    def __init__(self, store, backend, transport, providers, clock=time.monotonic, *, portal_url, read_arguments=None):
        self.portal_url = portal_url
        self.read_arguments = read_arguments or {}
        self.store, self.backend, self.transport = store, backend, transport
        self.providers = {p.name: p for p in providers}
        self.clock = clock
        self.pending = {}
        self.lock = threading.RLock()

    def _purge(self):
        for key, p in list(self.pending.items()):
            if p.expires <= self.clock():
                if self.store.status(p.identity, p.name) == Connection("connecting", p.generation):
                    self.store.disconnect(p.identity, p.name)
                del self.pending[key]

    def _current(self, p):
        if self.store.status(p.identity, p.name) != Connection("connecting", p.generation):
            raise ConnectionRejected("Invalid authorization session")

    def status(self, identity):
        with self.lock:
            self._purge()
            return {name: self.store.status(identity, name).state for name in self.providers}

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

    def catalog(self, identity, request, arguments):
        return self._dispatch(identity, "gateway", request, arguments)

    def disconnect(self, identity, name):
        with self.lock:
            self.store.disconnect(identity, name)
            self.pending = {k: p for k, p in self.pending.items()
                            if not (p.identity == identity and p.name == name)}
            return {"local": "disconnected", "remote_revocation": "not_supported"}

    def execute(self, identity, name, tool, arguments):
        # Explicit read-only allowlist. No caller-chosen host, subject or auth parameters.
        if (not isinstance(tool, str) or tool not in self.read_arguments or not isinstance(arguments, dict)
                or set(arguments) != self.read_arguments[tool]
                or any(not isinstance(v, str) or not v or len(v) > 256 for v in arguments.values())):
            return {"error": "invalid_arguments"}
        return self._dispatch(identity, name, tool, arguments)

    def _dispatch(self, identity, name, tool, arguments):
        """Run a validated request under the current connection generation."""
        with self.lock:
            connection = self.store.status(identity, name)
            try:
                provider = self.providers[name]
                def call():
                    response = self.backend.token(identity, provider)
                    token = response.get("accessToken")
                    if not token:
                        # Never expose SDK URLs or errors to the model.
                        raise ConnectionRejected("Connection required")
                    value = self.transport(provider, token, tool, arguments)
                    if value == {"error": "tool_unavailable"}:
                        return value
                    if value.get("isError"):
                        return {"error": "downstream_error"}
                    encoded = json.dumps(value)
                    if len(encoded) > 65536:
                        return {"error": "result_too_large"}
                    # Defense against an upstream unexpectedly echoing auth metadata.
                    if any(secret in encoded for secret in (token, "authorizationUrl",
                            "workloadAccessToken", "refreshToken", "confirmation_code",
                            "identities/oauth2/authorize", "HAC-", "authorization_url",
                            "access_token", "refresh_token", "client_secret", "accessToken")):
                        return {"error": "unsafe_result"}
                    return {"result": value}
                return self.store.dispatch(identity, name, connection.generation, call)
            except ToolAuthorizationRequired:
                # Only return the configured portal, never a one-time URL from an RPC error.
                return {"error": "tool_authorization_required", "authorization_portal_url": self.portal_url,
                        "message": "Tool authorization is required. Open Slack app Home > Tools Consent Portal, connect your account, then retry."}
            except ConnectionRejected:
                if connection.state == "connected":
                    self.disconnect(identity, name)
                return {"error": "connection_required", "message": "Sign in from Slack app Home."}
            except Exception:
                return {"error": "service_unavailable"}
