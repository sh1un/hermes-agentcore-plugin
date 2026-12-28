"""Configure the Hermes plugin and connect user sessions to AgentCore Gateway."""
import atexit
from pathlib import Path
import re
from urllib.parse import urlsplit

from .catalog import CatalogRequest, register_catalog
from .connections import LazyStore, Store, SlackIdentity
from .gateway_config import resolve_tools
from .guardrail import guardrail_enabled, register_guardrail, validate_guardrail
from .identity import AgentCoreIdentity
from .integrations import OPTIONAL_SETTINGS
from .runtime import GatewayRuntime, Provider


def configured_tools(settings):
    return _validate(settings)[1].names


def _validate(raw):
    s = dict(raw)
    required = ("region", "workload", "credential_provider", "agent_role_arn", "return_url",
                "binding_api_url", "gateway_url", "portal_url", "workspace_ids", "allowed_users", "data_dir", "scopes")
    optional = OPTIONAL_SETTINGS | {"custom_parameters", "gateway_excluded_targets", "guardrail"}
    if s.keys() - set(required) - optional:
        raise ValueError("Unsupported plugin settings. Check examples/hermes-agentcore-plugin.toml")
    if any(not s.get(key) for key in required):
        raise ValueError("Missing AgentCore settings")
    if not isinstance(s["data_dir"], str) or not s["data_dir"].strip():
        raise ValueError("Expected a local data directory")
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
    if not isinstance(params, dict) or set(params) - {"identity_provider"} or any(
            not isinstance(v, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,32}", v) for v in params.values()):
        raise ValueError("Configure a stable identity provider name")
    scopes = s["scopes"]
    if (not isinstance(scopes, list) or not 1 <= len(scopes) <= 32 or "openid" not in scopes
            or any(not isinstance(scope, str) or not re.fullmatch(r"[\x21\x23-\x5b\x5d-\x7e]{1,256}", scope) for scope in scopes)
            or len(set(scopes)) != len(scopes)):
        raise ValueError("Configure explicit OAuth scopes supplied by the platform operator")
    if "guardrail" in s:
        validate_guardrail(s["guardrail"])
    return s, resolve_tools(s)


def validate_settings(raw):
    settings, _ = _validate(raw)
    return settings


def enable(ctx, raw):
    import boto3
    from botocore.config import Config
    import httpx
    from .host import task_identity
    from .gateway_ui import GatewayConnections
    from .transport import call_mcp
    from gateway import session_context as sc
    settings, tools = _validate(raw)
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

    if guardrail_enabled(settings):
        # Use the host task role directly. No per-message STS call or user credentials.
        bedrock = boto3.client("bedrock-runtime", region_name=settings["region"],
                               config=Config(connect_timeout=1, read_timeout=4, retries={"total_max_attempts": 1}))
        register_guardrail(ctx, bedrock, settings["guardrail"])

    http = httpx.Client(timeout=10, follow_redirects=False, trust_env=False)
    store = LazyStore(lambda: Store(Path(settings["data_dir"]).expanduser() / "connections.sqlite",
                  settings["region"] + ":" + settings["workload"], frozenset({"gateway"})))
    provider = Provider("gateway", settings["credential_provider"], settings["gateway_url"], tuple(settings["scopes"]))

    def transport(provider, token, tool, arguments):
        if isinstance(tool, CatalogRequest):
            if tool.excluded_targets != tools.excluded_targets:
                raise ValueError("Invalid discovery route")
        elif tools.shortcut:
            tool = tools.shortcut.route(tool)
        else:
            raise ValueError("No read shortcut configured")
        return call_mcp(provider, token, tool, arguments)

    runtime = GatewayRuntime(
        store, AgentCoreIdentity(settings, session_factory, http), transport, [provider],
        portal_url=settings["portal_url"],
        read_arguments=tools.shortcut.read_arguments if tools.shortcut else None,
    )

    def shutdown():
        http.close()
        store.close()

    atexit.register(shutdown)

    def requester():
        identity = task_identity(settings["workspace_ids"])
        if identity.member not in settings["allowed_users"]:
            raise ValueError("Unapproved user")
        return identity

    register_catalog(ctx, requester, runtime, excluded_targets=tools.excluded_targets)

    create_ui = tools.shortcut.register(ctx, runtime, settings, requester) if tools.shortcut else None
    wired = False

    def wire(app, adapter):
        nonlocal wired
        if wired:
            raise RuntimeError("Only one Slack adapter is supported")
        ui = create_ui(adapter) if create_ui else GatewayConnections(runtime, settings)
        app.use(ui)
        wired = True

    ctx.register_platform_handler("slack", wire)
    return runtime
