# Gateway diagnostics

Run `hermes agentcore doctor` in the affected Hermes profile. It checks
configuration, tool registration and Slack toolset selection. During an
image build, `hermes agentcore doctor --discovery-only` checks that Hermes
can discover the plugin without runtime settings.

A successful local check does not prove that an existing chat has loaded
the tool. Verify the running image and profile, then try a read-only request
from Slack.

## Check the container image

If Hermes reports an out-of-sync install, compare the plugin requirements
with the Hermes project's pinned packages and lockfile overrides. Rebuild
the image with compatible versions. The [runtime image build](../.ci/hermes-plugin/Dockerfile)
runs the host dependency check and installs the plugin in the same environment
as Hermes.

## Find the failing step

Look for `gateway_diagnostic` records from the `agentcore.gateway` logger
around the time of the request. For a local Docker deployment, run

```sh
docker logs --since 5m YOUR_HERMES_CONTAINER 2>&1 | grep 'gateway_diagnostic'
```

| Stage | What to check |
| --- | --- |
| `connect` | Can the host reach the configured Gateway endpoint? |
| `initialize` | Did the client and Gateway negotiate a supported MCP version? A failure here precedes any tool call. |
| `list_tools` | Does the current user see the expected target and qualified tool name? Check policy and local target exclusions. |
| `call_tool` | Check both HTTP status and the MCP result. HTTP 200 can carry an RPC error. |
| `filter` | The plugin withheld a result. Check the reported error before trying a smaller read. |

When the plugin returns `tool_authorization_required`, open **Tools Consent
Portal** and connect the downstream service with the same account. A generic
failure alone gives no evidence that the user should reconnect. If a write
may have reached the service, verify its outcome before repeating it.

The diagnostic logger records stage and outcome. It can include HTTP status,
integer RPC code, AWS request ID and negotiated MCP version. Keep OAuth links,
tokens, request headers, raw responses and SDK debug logs out of chat.
