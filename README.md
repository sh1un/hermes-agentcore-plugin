# Hermes AgentCore Plugin

Use Amazon Bedrock AgentCore Gateway tools in Slack. Hermes discovers and
calls tools as the signed-in user. When you add a target to the Gateway,
users with access can discover its tools without editing the plugin config.

## Set up Hermes

1. Ask your platform operator for the Gateway endpoint, workload identity,
   credential provider, IAM role, session binding URLs, consent portal and scopes.
   [Gateway setup](docs/gateway.md) describes what each service does.
2. Use a tested digest of `ghcr.io/sh1un/hermes-agentcore-plugin` as your
   Hermes runtime. If you maintain your own image, copy
   `/opt/hermes/plugins/agentcore` from that image and install its requirements
   in the Hermes environment with the host's dependency constraints.
3. Copy [hermes-agentcore-plugin.toml](examples/hermes-agentcore-plugin.toml),
   replace the example values, and mount it read-only at
   `/etc/hermes/hermes-agentcore-plugin.toml`. Keep credentials out of this file.
4. Merge the following entries into Hermes `config.yaml`. Keep your existing
   plugins and Slack toolsets enabled.

   ```yaml
   plugins:
     enabled: [agentcore]
     entries:
       agentcore:
         settings:
           config_file: /etc/hermes/hermes-agentcore-plugin.toml
   platform_toolsets:
     slack: [agentcore]
   ```

5. Enable the Slack app's Home tab and interactivity. Subscribe to
   `app_home_opened`. Restart Hermes and run `hermes agentcore doctor` in the
   same profile. It checks local configuration and tool registration without
   signing anyone in.

## Try it in Slack

Open the app’s **Home** tab and select **Sign in**. If you see
**Open sign-in**, follow the link and finish verification in your browser.
Home updates automatically. Ask Hermes to list your available tools, then
try a read-only request. If a service needs your consent, open
**Tools Consent Portal** and connect it with the same sign-in account.

The plugin exposes `agentcore_gateway` for listing, describing and calling
tools. Review your Gateway policies before enabling access. The catalog can
include tools that change or delete data.

- [How sign-in, tool discovery and optional integrations work](docs/gateway.md)
- [Acceptance checks and test command](docs/gateway-acceptance.md)
- [Troubleshooting](docs/gateway-diagnostics.md)
