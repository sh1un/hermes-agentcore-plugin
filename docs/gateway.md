# Gateway setup

Start with the [Hermes setup](../README.md#set-up-hermes) and
[example configuration](../examples/hermes-agentcore-plugin.toml).
One configuration connects a Slack workspace to a Gateway. A Gateway can
serve many targets.

## What the operator supplies

| Setting | Purpose |
| --- | --- |
| `region`, `workload`, `credential_provider` | Identify the registered workload and its Cognito credential provider in AgentCore Identity. |
| `agent_role_arn` | IAM role that the Hermes runtime assumes to access Identity and register pending sign-ins. |
| `binding_api_url`, `return_url` | Platform endpoints that register a sign-in and receive the browser callback. Both use the same API Gateway host. |
| `gateway_url`, `portal_url` | MCP endpoint for tool calls and the browser entry point for downstream consent. |
| `scopes`, `custom_parameters` | OAuth scopes and sign-in options. Use the same values on subsequent token requests. |
| `workspace_ids`, `allowed_users` | One Slack workspace and the Slack member IDs allowed to sign in. |
| `data_dir` | Writable directory for local connection metadata. Give each running instance its own private SQLite store. |

The Hermes host must authenticate Slack events and provide the workspace and
member IDs in the current task's Slack context. Personal tools reject requests
that lack this context, including scheduled jobs.

Keep the agent role scoped to the workload,
provider and users it may represent. Give the binding service its own role.
Only the binding service should be able to complete a binding.

## What happens at sign-in

1. The user selects **Sign in** in Slack. The plugin takes the workspace and
   member IDs from the authenticated event and calls
   `GetWorkloadAccessTokenForUserId`. It uses that workload token to call
   `GetResourceOauth2Token`.
2. Identity can reuse an existing grant. When a new grant is needed, the
   plugin registers the pending session with the binding service before it
   shows **Open sign-in** in Slack. The signed HTTP `POST` to `binding_api_url`
   sends `user_id`, `session_uri` and `state` as JSON strings. The service
   returns HTTP 201 after storing the request.
3. The browser completes Cognito login. The binding service independently
   verifies the Slack identity and matches both workspace and member IDs
   against the initiator before calling `CompleteResourceTokenAuth`. It owns
   expiry and replay checks. Hermes needs no inbound callback port.
4. While a request is pending, the plugin polls Identity and updates Home
   when it receives an access token. Authorization links stay in Slack UI.
   Identity manages refresh tokens.

The binding check proves that the same Slack member completed the flow.
It does not compare the email of the Cognito account with the Slack email.
The runtime remains trusted to identify the caller when it requests an
existing grant. Protect access to its role and host.

**Sign out** closes the local connection. Provider grants remain active, so
a later sign-in can finish immediately. **Sign in again** starts a new
authorization with `forceAuthentication=true` on the initial request only.
A browser with an active SSO session may skip the password prompt.

## Discover and call tools

Hermes registers one general tool, `agentcore_gateway`. Ask for a list first.
Use the returned qualified name to distinguish tools with the same operation
on different targets, such as `Files___search` and `Messages___search`.

```jsonl
{"action":"list","limit":100}
{"action":"describe","tool":"Files___search"}
{"action":"call","tool":"Files___search","arguments":{"query":"example"}}
```

Pass `next_offset` back as `offset` until the response omits it. The default
page size is 100 names and the maximum is 200. Each request reads the current
catalog. Restart at offset zero if grants or targets change during paging.

Use the input schema from `describe`. Each call checks visibility again in
the caller's MCP session before invoking the exact tool. If a write times
out, check the downstream result before trying again.

Set `gateway_excluded_targets = ["Automation"]` at the top level of the TOML
file to hide specific targets in this plugin. Enforce permissions at Gateway
for every client. A missing grant never causes a generic call to retry under
another account.

## Optional Jira shortcut

To add `agentcore_jira_read`, set `jira_read_target = "Issues"` before
`[custom_parameters]`. Replace `Issues` with a target that exposes
`getAccessibleAtlassianResources` and `getJiraIssue`. Other targets remain
available through `agentcore_gateway`.

Ask for a single issue, for example “Read TEST-123.” If the user needs to
sign in or connect Jira, the plugin can send a private Slack prompt.
Complete the requested step and choose **Retry lookup**. Retry buttons
expire after 20 minutes. If the agent restarts or the prompt disappears,
use Home and ask again.

### Agent’s Account

Enable this option only if people may receive issue summaries visible to
the agent account. It requires a separate machine client and a Gateway
target named `AgentAccountJira` for issue reads. The plugin excludes it from
personal discovery. Restrict that target to the machine client in Gateway
policy, and limit what the account can read in Jira. Set `jira_agent_account_enabled = true`
and supply the Secrets Manager ARN in `jira_agent_account_client_secret_arn`.
Keep the secret value in Secrets Manager.

A signed-in user can send `delegate jira TEST-123` in a DM or after a mention,
or select **Use Agent’s Account** when offered. The result goes to the user
by DM. The plugin checks the user against the blocked subjects for the
machine client. The lookup audit records the requester, issue key, request ID
and delivery outcome. Limit access to these logs. A repeated event can
produce another DM.

For automation, `jira_workflow_channels` maps each approved Slack sender ID
to a channel ID. A matching app mention with a single issue key uses the
agent account without a personal sign-in. The summary and status appear in
the original thread. Only configure channels where everyone may see that
information.
