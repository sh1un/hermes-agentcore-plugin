# Gateway integration acceptance

The default Vault Gateway client needs no Jira modules or target names.
Use the sample configuration in `examples/vault-gateway.toml` with test values.

| Scenario | Expected result |
| --- | --- |
| Remove the Jira modules and chat retry code | Slack sign-in, tool listing, schema lookup, tool calls and sign-out still work. Only `agentcore_gateway` is registered. |
| Two targets publish `search` | Both qualified names appear. A call goes to the exact tool the user selected. |
| Change a user's grants between list and call | The call checks the current user's catalog again. A missing tool is never called. |
| The catalog exceeds the model result limit | The caller can retrieve every visible tool with bounded pages. No server cursor reaches the model. |
| A downstream service needs consent | Return the fixed portal entry point. Keep the Gateway connection and never use another account. |
| Use the single-target compatibility setting | Preserve short names and the target boundary. No implicit Jira shortcut. |
| Opt into the issue shortcut | Register the extra read tool and Slack retry actions. Generic writes never enter the retry path. |
| Disable discovery and supply the old static read mapping | Keep the read-only interface. Do not expand it into catalog access. |
| Configure an excluded target | List, describe, call and shortcuts all respect the exclusion. |
| Check the profile with doctor | Verify every configured tool, including optional shortcuts, without fetching credentials. |

Run the suite from the repository root:

```sh
uv run --no-project --python 3.14 --with-requirements tests/requirements.txt -m unittest discover -s tests -v
```

The tests mock the network. For live acceptance, use a test workspace and
two test users with different grants. Check Slack sign-in and sign-out, compare
each user's list against the corresponding Gateway session, and call a
read-only tool on each target. Change one grant and repeat in the same chat.
Use a disposable sandbox for any write test.
