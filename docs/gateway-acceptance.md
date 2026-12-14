# Gateway integration checks

Use the [sample configuration](../examples/hermes-agentcore-plugin.toml)
with test values. Run the suite from the repository root.

```sh
uv run --no-project --python 3.14 --with-requirements tests/requirements.txt -m unittest discover -s tests -v
```

The tests mock the network. For live checks, use a test workspace with two
users who have different grants. Compare each user's list with a Gateway
session for that user. Use a disposable sandbox for writes.

| Scenario | Expected result |
| --- | --- |
| Install without optional integrations | Sign-in, tool listing, schema lookup, calls and sign-out work with only `agentcore_gateway`. |
| Two users sign in at once | Each user sees their own connection state and tools. The second user cannot complete the first user's binding. |
| Sign out, then request a tool | Calls stay blocked locally until the requester signs in again. Other users keep their connections. |
| Two targets publish `search` | Both qualified names appear. Calls use the exact name selected. |
| Add a target to Gateway | The next list includes its permitted tools without editing the plugin configuration. |
| Change a user's grants after listing | A call checks the current catalog again. A missing tool is never invoked. |
| List a large catalog | Follow `next_offset` to retrieve every visible name. The model receives no server cursor. |
| A downstream service needs consent | Return the fixed portal entry point. Keep the Gateway connection and the user's identity. |
| Exclude a target | List, describe and call respect the exclusion. An excluded target cannot serve a shortcut. |
| Enable the Jira shortcut | Register the extra read tool and Slack retry actions. Generic writes never enter the retry path. |
| Check the profile with doctor | Validate every configured tool without fetching credentials. |
