"""Handle explicit service-account requests outside model-visible chat history."""
import asyncio
import base64
import hashlib
import json
import logging
import re
import time

from .integrations import AGENT_ACCOUNT_PREFIX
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


def workflow_mention(settings, identity, event, bot_user_id):
    return (settings.get("jira_agent_account_enabled") is True
            and identity.workspace in settings["workspace_ids"]
            and event.get("type") == "app_mention"
            and event.get("subtype") in (None, "bot_message")
            and event.get("user") == identity.member
            and bot_user_id and identity.member != bot_user_id
            and f"<@{bot_user_id}>" in event.get("text", "")
            and settings.get("jira_workflow_channels", {}).get(identity.member) == event["channel"])


def approved_subject(session, token, policy, blocked):
    user = session.client("cognito-idp").get_user(AccessToken=token)
    subject = next(a["Value"] for a in user["UserAttributes"] if a["Name"] == "sub")
    payload = token.split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    if (not subject or subject in blocked
            or claims.get("sub") != subject or claims.get("iss") != policy["issuer"]
            or claims.get("token_use") != "access" or claims.get("client_id") != policy["user_client_id"]
            or policy["user_scope"] not in claims.get("scope", "").split()):
        raise PermissionError("Delegation unavailable")
    return subject


def read_card(runtime, policy, key):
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
    result = call_mcp(runtime.providers["gateway"], token, f"{policy['target']}___getJiraIssue", {
        "cloudId": policy["cloud_id"], "issueIdOrKey": key, "fields": ["summary", "status"]})
    if result.get("isError"):
        raise ValueError("Delegated lookup failed")
    return parse_issue_result(result, key)


class IssueResponseError(ValueError):
    """A safe diagnostic label. Never include upstream text or field values."""


def parse_issue_result(result, key):
    issue = result.get("structuredContent")
    if issue is None or issue == {}:
        content = result.get("content")
        if not isinstance(content, list) or len(content) != 1 or not isinstance(content[0], dict):
            raise IssueResponseError("content_shape")
        block = content[0]
        if block.get("type") != "text" or not isinstance(block.get("text"), str):
            raise IssueResponseError("content_type")
        try:
            issue = json.loads(block["text"])
        except ValueError:
            raise IssueResponseError("content_not_json") from None
    if not isinstance(issue, dict):
        raise IssueResponseError("issue_object_missing")
    if "error" in issue or issue.get("errorMessages"):
        raise IssueResponseError("upstream_error_envelope")
    if "issue" in issue and "key" not in issue:
        issue = issue["issue"]
    if not isinstance(issue, dict) or "key" not in issue:
        raise IssueResponseError("issue_key_missing")
    if issue["key"] != key:
        raise PermissionError("Delegation unavailable")
    fields = issue.get("fields")
    if not isinstance(fields, dict):
        raise IssueResponseError("fields_missing")
    summary = fields.get("summary")
    status = fields.get("status")
    if not isinstance(summary, str) or not 0 < len(summary) <= 512:
        raise IssueResponseError("summary_invalid")
    if not isinstance(status, dict) or not isinstance(status.get("name"), str) or not 0 < len(status["name"]) <= 512:
        raise IssueResponseError("status_name_invalid")
    status = status["name"]
    return {"key": key, "summary": summary, "status": status}


def record_outcome(audit, outcome):
    logging.getLogger(__name__).info(json.dumps({**audit, "outcome": outcome}))


def lookup(runtime, identity, event, key, *, workflow_bot_user_id=None):
    backend = runtime.backend
    channel, timestamp = event["channel"], event["ts"]
    workflow = workflow_bot_user_id is not None
    if workflow and not workflow_mention(backend.settings, identity, event, workflow_bot_user_id):
        raise PermissionError("Unapproved workflow")
    if (not isinstance(key, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]*-[1-9][0-9]*", key, re.ASCII)
            or backend.settings.get("jira_agent_account_enabled") is not True
            or backend.settings["workspace_ids"] != [identity.workspace]
            or (not workflow and identity.member not in backend.settings["allowed_users"])
            or not re.fullmatch(r"[CDG][A-Z0-9]+", channel)
            or not re.fullmatch(r"[0-9]{10}\.[0-9]{6}", timestamp)
            or not 0 <= time.time() - float(timestamp) < 1200
            or (not workflow and runtime.store.status(identity, "gateway").state != "connected")):
        raise PermissionError("Delegation unavailable")
    session = backend.session_factory()
    secret = session.client("secretsmanager").get_secret_value(SecretId=backend.settings["jira_agent_account_client_secret_id"])
    policy = json.loads(secret["SecretString"])
    expected = {"target", "cloud_id", "issuer", "user_client_id", "user_scope",
                "token_endpoint", "client_id", "client_secret", "scope"}
    if (not isinstance(policy, dict) or policy.keys() != expected
            or not all(isinstance(value, str) and value.strip() for value in policy.values())
            or not re.fullmatch(AGENT_ACCOUNT_PREFIX + r"-[a-z][a-z0-9-]{0,23}", policy["target"])):
        raise PermissionError("Delegation unavailable")
    actor = {"trigger": "workflow_mention"}
    if not workflow:
        token = backend.token(identity, runtime.providers["gateway"])["accessToken"]
        blocked = backend.settings.get("jira_agent_account_blocked_subjects", [])
        actor = {"dm_recipient": identity.member, "cognito_sub": approved_subject(session, token, policy, blocked)}
    origin = [identity.workspace, identity.member, channel, timestamp]
    request_id = hashlib.sha256(json.dumps(origin).encode()).hexdigest()
    audit = {
        "event": "jira_agent_account_lookup", "request_id": request_id,
        "workspace": identity.workspace, "member": identity.member, "channel": channel,
        "message": timestamp, **actor,
        "issue_key": key, "cloud_id": policy["cloud_id"],
        "target": policy["target"], "credential_source": "agent_account",
    }
    record_outcome(audit, "started")
    try:
        card = read_card(runtime, policy, key)
    except IssueResponseError as error:
        logging.getLogger(__name__).warning("Agent account issue response: %s", error)
        record_outcome(audit, "failed")
        raise
    except Exception:
        record_outcome(audit, "failed")
        raise
    return audit, card


async def deliver(runtime, identity, event, key, client):
    try:
        audit, card = await asyncio.to_thread(lookup, runtime, identity, event, key)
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
        record_outcome(audit, "delivery_unconfirmed")
        await client.chat_postEphemeral(channel=event["channel"], user=identity.member,
                                       text="Could not confirm delivery of the private lookup.")
        return
    record_outcome(audit, "delivered")
    if not event["channel"].startswith("D"):
        await client.chat_postEphemeral(channel=event["channel"], user=identity.member,
                                       text="Sent the result from Agent's Account by direct message.")


async def deliver_workflow(runtime, identity, event, bot_user_id, client):
    keys = set(re.findall(r"(?<![A-Za-z0-9_])[A-Z][A-Z0-9_]*-[1-9][0-9]*(?![A-Za-z0-9_])", event["text"]))
    thread = {"channel": event["channel"], "thread_ts": event.get("thread_ts") or event["ts"]}
    if len(keys) != 1:
        await client.chat_postMessage(**thread, text="Include one Jira issue key for this lookup.")
        return
    try:
        audit, card = await asyncio.to_thread(lookup, runtime, identity, event, keys.pop(),
                                              workflow_bot_user_id=bot_user_id)
    except IssueResponseError:
        await client.chat_postMessage(**thread, text="The Jira tool returned a response without a readable issue.")
        return
    except Exception as error:
        logging.getLogger(__name__).warning("Workflow lookup failed (%s)", type(error).__name__)
        await client.chat_postMessage(**thread, text="Agent's Account could not read this issue.")
        return
    text = f"Agent's Account lookup · {card['key']}\n{card['summary']}\nStatus: {card['status']}"
    await client.chat_postMessage(**thread, text="Agent's Account lookup",
                                  blocks=[{"type": "section", "text": {"type": "plain_text", "text": text}}],
                                  unfurl_links=False, unfurl_media=False)
    record_outcome(audit, "delivered")
