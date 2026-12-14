# Hermes AgentCore Plugin

Hermes plugin for native Slack account linking and per-user AWS Bedrock AgentCore access

## Gateway tools

Start with [the Vault Gateway configuration](examples/vault-gateway.toml).
The plugin registers `agentcore_gateway` for the signed-in Slack user.
It discovers tools across Gateway targets, reads their schemas and calls
them by name. New targets need no changes in this plugin.

**Upgrading from the read-only plugin?** Check your Gateway policies before
updating. Discovery can expose write operations. See the [migration options](docs/vault-gateway.md#upgrading)
and [acceptance tests](docs/gateway-acceptance.md).

The optional `jira_read_target` adds an issue shortcut and Slack retry buttons.
Other services use the same Gateway interface without service-specific settings.

[Version 0.2.0 release notes](docs/releases/v0.2.0.md)

## Earlier MVP

The first MVP release is `v0.1.0`. Pin plugin source to that Git tag or use
`ghcr.io/sh1un/hermes-agentcore-plugin:v0.1.0` for the bundled Hermes runtime.
Prefer the published digest for immutable deployments.
See [release notes and limitations](docs/releases/v0.1.0.md).

## Current status

Existing `mode=portal`: native Cognito login with PKCE, Slack account confirmation,
portal entry, and per-user read-only Jira dispatch through AgentCore Gateway

No OAuth artifacts are exposed by authorization tooling to
the LLM. In portal mode, Cognito access tokens live only in memory until expiry or
local sign-out; restart requires sign-in again. Vault Gateway mode retrieves them
from Identity instead. Local sign-out does not revoke provider grants

Live integration behavior, Gateway Policy outcomes and compatibility with each
host deployment require separate acceptance testing. Unit tests are not production acceptance

[Consent portal design](docs/consent-portal.md) and [portal setup](docs/portal-installation.md)

Portal tool dispatch now uses immutable per-request login snapshots, bounded
concurrency and stale-result rejection after sign-out, expiry or account change.
See [requester dispatch design and native MCP limitations](docs/requester-dispatch.md).
This does not cancel already admitted upstream requests or add generic MCP tools.

The original direct Rovo PoC remains available for existing configurations

[Installation and acceptance test](docs/installation.md)

See the [compatibility audit](docs/compatibility-audit.md) for host API requirements
and integration gaps

## Development

```bash
uv run --no-project --python 3.14 --with-requirements tests/requirements.txt -m unittest discover -s tests -v
```

Directory plugin layout uses `plugin.yaml` and `__init__.py` with `register(ctx)`
`hermes agentcore doctor` checks the current profile's configuration, tool
registration, Slack toolset selection, and uncollapsed model catalog. It exits
with an error if any configured tool is unavailable, without printing config
values or requesting tokens. This is a local process check, not proof of what a
running Gateway chat has loaded. `--discovery-only` checks directory-plugin
discovery for image builds without runtime settings. OAuth actions run only
through native Slack UI

Vault Gateway opens its single-owner connection store only when a connection
is used. Plugin registration and doctor checks leave the database closed.
Listing tools opens the user's connection store. Actual operations still require
exclusive ownership; this does not enable a second runtime to share a login.

The host must authenticate Slack events before constructing a `SlackIdentity`
ID syntax validation is not authentication

Legacy direct mode uses a dedicated SQLite metadata store. Portal mode does not
use that store and never imports legacy connection state automatically

## Design

[Technical design and acceptance criteria](docs/technical-design.md)

Commit messages are English and follow Conventional Commits 1.0.0-beta.4

## Vault Gateway mode

With [`mode=vault_gateway`](docs/vault-gateway.md), Identity stores Cognito tokens
and your platform handles browser session binding. Hermes runs in your existing
agent deployment and calls Gateway without a local callback listener.
Start with [`examples/vault-gateway.toml`](examples/vault-gateway.toml).

Gateway sign-in and downstream service consent are separate. If a tool needs consent, the plugin
returns `tool_authorization_required` with the fixed `authorization_portal_url`.
Open that portal with the same account, connect the requested service, and retry.
The plugin never forwards one-time OAuth URLs or state from Gateway errors.

## Host dependency compatibility

Image builds validate plugin pins against the pinned Hermes project, including its optional dependencies, before installing packages. They use Hermes' lock-aware installer and preserve its declared overrides. A standalone dependency check is insufficient: it can pass while Hermes later rejects the plugin's project requirements.

After validation, the image retains the plugin's source project metadata as `pyproject.build.toml`. The runtime payload is a prebuilt directory plugin, so Hermes does not treat it as a new source workspace or reinstall dependencies at startup. Builds reject a native doctor result that reports an out-of-sync environment.

## Optional Jira lookup

Set `jira_read_target` to the personal Jira target first. An operator can then enable `jira_agent_account_enabled = true` in a Vault Gateway
configuration after configuring a dedicated machine client and enforcing tool isolation on the shared Gateway. Set `jira_agent_account_client_secret_arn` to the machine client secret ARN. When a single-issue lookup
requires Jira consent, the private Slack prompt offers **Connect my Jira** and
**Use Agent’s Account**. After connecting, select **Retry lookup** to continue
with your own account. Selecting **Use Agent’s Account** requests a delegated
lookup for the displayed issue. You can also send
`delegate jira TEST-123` in a DM, or mention the bot followed by that exact command in
a channel. Sign in to the gateway first. If the personal issue read fails at Jira, the member can also choose **Use Agent’s Account**. Jira determines which issues this account can read. The plugin verifies workspace membership, sign-in and blocked subjects, logs the initiating member, issue key and request ID before calling Jira, and logs the DM outcome. A retried event can produce another DM. The bot sends the approved fields privately and labels the response as
an Agent's Account lookup. Ordinary Jira queries and personal authorization errors
continue through the personal connection.
