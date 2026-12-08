"""Handle explicit service-account requests outside model-visible chat history."""
import asyncio
import base64
import hashlib
import json
import time
import re

from botocore.exceptions import ClientError

from .transport import call_mcp


def delegated_issue(event, identity, bot_user_id):
    if event.get("user") != identity.member or event.get("bot_id") or event.get("subtype"):
        return None
    text = event.get("text", "").strip()
    if event.get("type") == "app_mention" and bot_user_id:
        prefix = f"<@{bot_user_id}>"
        if not text.startswith(prefix):
            return None
        text = text[len(prefix):].strip()
    elif event.get("type") != "message" or event.get("channel_type") != "im":
        return None
    match = re.fullmatch(r"delegate jira ([A-Z][A-Z0-9_]*-[1-9][0-9]*)", text, re.ASCII)
    return match.group(1) if match else None


def approved_subject(session, token, policy, member):
    user = session.client("cognito-idp").get_user(AccessToken=token)
    subject = next(a["Value"] for a in user["UserAttributes"] if a["Name"] == "sub")
    payload = token.split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    if (not subject or subject != policy["members"].get(member) or subject in policy["blocked"]
            or claims.get("sub") != subject or claims.get("iss") != policy["issuer"]
            or claims.get("token_use") != "access" or claims.get("client_id") != policy["user_client_id"]
            or policy["user_scope"] not in claims.get("scope", "").split()):
        raise PermissionError("Delegation unavailable")
    return subject


def read_card(runtime, policy, key, issue_id):
    backend = runtime.backend
    domain = re.escape(backend.region)
    if not re.fullmatch(r"https://[a-z0-9-]+\.auth\." + domain + r"\.amazoncognito\.com/oauth2/token",
                        policy["token_endpoint"]):
        raise ValueError("Invalid machine token endpoint")
    response = backend.http.post(policy["token_endpoint"], auth=(policy["client_id"], policy["client_secret"]),
                                 data={"grant_type": "client_credentials", "scope": policy["scope"]})
    response.raise_for_status()
    token = response.json()["access_token"]
    if not isinstance(token, str) or not token:
        raise PermissionError("Machine authorization failed")
    result = call_mcp(runtime.providers["gateway"], token, "AgentAccountJira___getJiraIssue", {
        "cloudId": policy["cloud_id"], "issueIdOrKey": issue_id, "fields": ["summary", "status", "security"]})
    if result.get("isError"):
        raise ValueError("Delegated lookup failed")
    issue = result.get("structuredContent")
    if issue is None:
        content = result["content"]
        if len(content) != 1 or content[0].get("type") != "text":
            raise ValueError("Unexpected issue response")
        issue = json.loads(content[0]["text"])
    fields = issue["fields"]
    if issue["id"] != issue_id or issue["key"] != key or fields["security"] is not None:
        raise PermissionError("Delegation unavailable")
    summary, status = fields["summary"], fields["status"]["name"]
    if not all(isinstance(v, str) and 0 < len(v) <= 512 for v in (summary, status)):
        raise ValueError("Unexpected issue fields")
    return {"key": key, "summary": summary, "status": status}


def record_outcome(table, request_id, previous, outcome):
    table.update_item(Key={"request_id": request_id}, UpdateExpression="SET outcome = :new",
                      ConditionExpression="outcome = :old",
                      ExpressionAttributeValues={":old": previous, ":new": outcome})


def lookup(runtime, identity, event, key):
    backend = runtime.backend
    channel, timestamp = event["channel"], event["ts"]
    if (backend.settings.get("jira_agent_account_enabled") is not True
            or identity.workspace not in backend.settings["workspace_ids"]
            or identity.member not in backend.settings["allowed_users"]
            or not re.fullmatch(r"[CDG][A-Z0-9]+", channel)
            or not re.fullmatch(r"[0-9]{10}\.[0-9]{6}", timestamp)
            or not 0 <= time.time() - float(timestamp) < 1200
            or runtime.store.status(identity, "gateway").state != "connected"):
        raise PermissionError("Delegation unavailable")
    session = backend.session_factory()
    secret = session.client("secretsmanager").get_secret_value(SecretId=backend.settings["jira_agent_account_client_secret_arn"])
    policy = json.loads(secret["SecretString"])
    if (policy["enabled"] is not True or policy["workspace"] != identity.workspace
            or not policy["issues"].get(key) or identity.member not in policy["members"]):
        raise PermissionError("Delegation unavailable")
    token = backend.token(identity, runtime.providers["gateway"])["accessToken"]
    subject = approved_subject(session, token, policy, identity.member)
    origin = [identity.workspace, identity.member, channel, timestamp]
    request_id = hashlib.sha256(json.dumps(origin).encode()).hexdigest()
    table = session.table(policy["audit_table"])
    issue_id = policy["issues"][key]
    try:
        table.put_item(Item={
            "request_id": request_id, "workspace": identity.workspace, "member": identity.member,
            "channel": channel, "message": timestamp, "dm_recipient": identity.member,
            "cognito_sub": subject, "issue_key": key, "issue_id": issue_id, "cloud_id": policy["cloud_id"],
            "target": "AgentAccountJira", "credential_source": "service_account", "policy_version": policy["policy_version"],
            "created_at": int(time.time()), "outcome": "started"},
            ConditionExpression="attribute_not_exists(request_id)")
    except ClientError as error:
        if error.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return None
        raise
    try:
        card = read_card(runtime, policy, key, issue_id)
    except Exception:
        record_outcome(table, request_id, "started", "failed")
        raise
    record_outcome(table, request_id, "started", "awaiting_dm")
    return table, request_id, card


async def deliver(runtime, identity, event, key, client):
    try:
        reply = await asyncio.to_thread(lookup, runtime, identity, event, key)
        if reply is None:
            return
        table, request_id, card = reply
        text = f"Agent's Account lookup · {key}\n{card['summary']}\nStatus: {card['status']}"
    except Exception:
        await client.chat_postEphemeral(channel=event["channel"], user=identity.member,
            text="Delegated lookup unavailable. Check your gateway sign-in and delegation permissions.")
        return

    try:
        await client.chat_postMessage(channel=identity.member, text="Agent's Account lookup",
            blocks=[{"type": "section", "text": {"type": "plain_text", "text": text}}],
            unfurl_links=False, unfurl_media=False)
    except Exception:
        await asyncio.to_thread(record_outcome, table, request_id, "awaiting_dm", "delivery_unconfirmed")
        await client.chat_postEphemeral(channel=event["channel"], user=identity.member,
                                       text="Could not confirm delivery of the private lookup.")
        return
    await asyncio.to_thread(record_outcome, table, request_id, "awaiting_dm", "delivered")
    if not event["channel"].startswith("D"):
        await client.chat_postEphemeral(channel=event["channel"], user=identity.member,
                                       text="Sent the result from Agent's Account by direct message.")
