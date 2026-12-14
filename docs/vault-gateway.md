# Vault Gateway mode

Use `mode=vault_gateway` when your platform stores Cognito tokens in AgentCore
Identity and handles session binding separately. Hermes retrieves an access token
from Identity and uses it to call Gateway. Refresh tokens stay in Token Vault.

## Setup

Your platform operator supplies a workload identity, Cognito credential provider,
Gateway and consent portal URLs, and a binding API. The Agent Owner manages
the runtime IAM role and its AgentCore access policy. The binding service must
verify the browser user's identity independently before calling
`CompleteResourceTokenAuth`.

1. Create the access role and IAM policies in the Agent Owner repository. Allow
   the ECS Task Role to assume it. Scope access to the registered workload,
   credential provider and users; deny completing bindings or assuming the binder role.
2. Install this plugin and `requirements.txt` in your existing agent image.
   Commit-SHA runtime images are published for `linux/amd64` and `linux/arm64`.
   You can also copy `/opt/hermes/plugins/agentcore` from a digest-pinned image
   into your own Hermes image, install its requirements, and retain your entrypoint.
3. Copy `examples/vault-gateway.toml`, replace the example values, and mount it
   read-only in the task. Keep connection metadata in a task-local directory;
   multiple tasks must not share the same SQLite file. Set `scopes` to the exact
   scopes supplied by your platform operator; the plugin does not choose a
   platform-specific scope.
4. Merge this configuration with your existing Hermes settings:

   ```yaml
   plugins:
     enabled: [agentcore]
     entries:
       agentcore:
         settings:
           config_file: /etc/hermes/agentcore.toml
   platform_toolsets:
     slack: [agentcore]
   ```

Enable the Slack app's Home tab, interactivity, and `app_home_opened` events.
This mode needs no callback listener or inbound port on the agent.

## Sign in and use tools

Open app Home and select **Sign in**. Complete Cognito login and the platform's
browser identity check, then return to Home to see your sign-in status.
Hermes checks the pending session and enables tool calls when Identity returns
an access token. If a tool requires consent, connect its service in Tools Consent Portal
using the same Cognito account.

Each tool call retrieves a token from Identity and opens its own Gateway MCP
connection. Keep scopes and custom parameters consistent between calls.
Authorization links stay in native Slack UI; model tools receive no OAuth data.

After a task restart, connect again to reuse the existing Vault grant. Sign out
blocks local tool calls but leaves provider authorizations in place.

## Discover Gateway tools

By default the plugin registers one tool, `agentcore_gateway`. No target name
is required. A user can call the tools their Gateway session can see and the
platform allows. The plugin never retries a write or switches identities.

For example, two targets may both publish a tool named `search`.
Use the full name to choose one.

```json
{"action":"list","limit":100}
```

If the response contains `next_offset`, use it as `offset` in the next list request.
The default page size is 100 names, with a maximum of 200. Each request reads
the current catalog. Restart at offset zero if grants or targets change mid-list.

```jsonl
{"action":"list","offset":100}
{"action":"describe","tool":"Files___search"}
{"action":"call","tool":"Files___search","arguments":{"query":"example"}}
```

Use the input schema from `describe`. The plugin checks the exact tool name
again in the caller's MCP session before sending the call. Check the outcome
of an interrupted write before trying again.

Operators can hide extra targets from this client with
`gateway_excluded_targets = ["Automation"]`. The existing machine target
`AgentAccountJira` stays excluded even if the Jira extension is absent.
Enforce access on the Gateway for every client.

## Upgrading

Review the grants on each target before upgrading. A Vault configuration
without routing options now discovers all visible targets, including writes.
Choose the configuration that matches the deployment. Set these keys at the
top level of the TOML file, before any tables.

| Goal | Settings |
| --- | --- |
| Discover the full catalog | Omit routing options or set `gateway_discovery = true` |
| Add the Jira read shortcut and Slack retry buttons | Set `jira_read_target = "Issues"` to the personal target name |
| Keep only the issue shortcut on a synchronized target | Set `gateway_discovery = false` and `jira_read_target = "Issues"` |
| Keep short names for one target | Use `gateway_tool_target = "Files"` without `gateway_discovery`. Add `jira_read_target` with the same name only for an issue target. |

Existing direct and portal clients keep their original behavior. If you used
the original implicit read-only mapping and need to keep it, add this table at
the end of your configuration and omit discovery and target options.

```toml
[tools]
getAccessibleAtlassianResources = "JiraRovoTarget___getAccessibleAtlassianResources"
getJiraIssue = "JiraRovoTarget___getJiraIssue"
```

Run `hermes agentcore doctor` after updating. It checks the configured tools
in the local Slack profile. Follow the [acceptance checks](gateway-acceptance.md)
to verify an actual deployment.

## Optional Jira shortcut

With the shortcut enabled, ask for one issue by key, for example “Read TEST-123.” If sign-in is required,
the plugin sends a button in the DM or a private prompt in the channel. Select
**Retry lookup** after browser verification. If Jira still needs authorization,
select **Connect Jira**, then retry. The read resumes in the original conversation.

Retry buttons expire after 20 minutes. If the prompt disappears or the agent
restarts, use app Home and ask again. Requests without a single issue key or a
matching Slack message use the usual app Home instructions.

## Sign in again

To test a fresh platform authorization, select **Sign in again** in app Home
and confirm. Open the new **Open sign-in** link, complete Cognito login and the
platform's Slack identity verification, then return to Home.

The plugin sends `forceAuthentication=true` to `GetResourceOauth2Token` once,
when starting this flow. Identity clears the stored refresh token for that
user's Cognito grant and starts authorization again. Polling, ordinary sign-in,
and tool calls omit the flag. This replaces only the requester's local connection
and pending sign-in; other users keep their connections.

Gateway tools remain blocked locally until the new binding succeeds. If starting
sign-in fails, retry **Sign in again**. Authorization links stay in Slack UI and
are never returned to model tools.

This does not revoke access tokens already issued, disconnect downstream services in the consent
portal, or guarantee a password prompt: browser SSO sessions may still be reused.
See [Identity token storage](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/identity-authentication.html#automatic-refresh-token-storage)
and the [API parameter](https://docs.aws.amazon.com/bedrock-agentcore/latest/APIReference/API_GetResourceOauth2Token.html).

## v0.2.0 binding policy

Only the verified Slack identity that initiated a new authorization request may
complete its binding. The platform compares workspace and member IDs, not email.
Google login remains subject to the platform's ordinary account restrictions.

For a request initiated by Alice:

| Google login | Verified browser Slack identity | Result |
| --- | --- | --- |
| Alice | Alice | Allow |
| Bob | Bob | Reject |
| Bob | Alice | Allow |
| Bob | No valid Slack session | Reject |

The platform verifies the Slack OIDC ID token, matches it to the registered
initiator, then calls `CompleteResourceTokenAuth` with that verified user ID.
The OAuth callback URL alone is insufficient. No Google-to-Slack email mapping
or separate Slack **Confirm** click is required. An already signed-in browser
may reuse its Slack session; this flow does not prove a fresh, deliberate click.

The plugin automatically polls Identity for the original pending session. It cannot
complete binding or open the local tool gate while authorization is pending.
A different Slack user cannot refresh Alice's pending connection.

## Binding API

The plugin sends a SigV4-signed `POST` to `binding_api_url` with `user_id`,
`session_uri`, and `state` as JSON strings. The service must return HTTP 201 only
after storing the pending request. `return_url` must use the same API Gateway host.
The service owns browser authentication, expiry checks, and replay prevention.

## Trust boundary

`GetWorkloadAccessTokenForUserId` trusts the agent to supply the correct user ID
from authenticated Slack context. Independent binding protects new authorization
sessions; it cannot stop a compromised agent from retrieving existing tokens for
users it is already allowed to represent. This remains a trusted-agent PoC.

Verify login, refresh, revocation, user isolation, and Gateway calls in your
own deployment. Unit tests cover local behavior and mocked APIs.
