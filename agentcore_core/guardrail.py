"""Evaluate turn text once at each boundary. Never log prompts or assessments."""
import logging
import re

LOG = logging.getLogger("agentcore.guardrail")


def validate_guardrail(config):
    if not isinstance(config, dict) or config.keys() - {"enabled", "id", "version"}:
        raise ValueError("Invalid guardrail settings")
    if not isinstance(config.get("enabled", True), bool):
        raise ValueError("guardrail.enabled must be a boolean")
    if not config.get("enabled", True):
        return
    if (not {"id", "version"} <= config.keys()
            or not isinstance(config["id"], str) or not re.fullmatch(r"[a-z0-9]{1,64}", config["id"])
            or not isinstance(config["version"], str) or not re.fullmatch(r"[1-9][0-9]{0,7}", config["version"])):
        raise ValueError("Configure a Bedrock guardrail ID and published version")


def guardrail_enabled(settings):
    # A configured guardrail stays active unless explicitly disabled.
    return "guardrail" in settings and settings["guardrail"].get("enabled", True)


def register_guardrail(ctx, client, config):
    def check(platform, direction, text):
        if platform not in ("slack", "cron"):
            return None
        outcome = "unavailable"
        try:
            if isinstance(text, str) and text.strip():
                result = client.apply_guardrail(
                    guardrailIdentifier=config["id"],
                    guardrailVersion=config["version"],
                    # The prompt-attack filter evaluates INPUT only. Inspect the
                    # reply as untrusted text too, before another agent can read it.
                    source="INPUT",
                    content=[{"text": {"text": text, "qualifiers": ["query"]}}],
                )
                if result.get("action") == "NONE":
                    outcome = "allowed"
                elif result.get("action") == "GUARDRAIL_INTERVENED":
                    outcome = "blocked"
        except Exception:
            # SDK errors can contain request data. Never relay them to a model.
            outcome = "unavailable"
        LOG.log(logging.INFO if outcome == "allowed" else logging.WARNING,
                "guardrail platform=%s direction=%s outcome=%s", platform, direction, outcome)
        if outcome == "allowed":
            return None
        if outcome == "unavailable":
            return "Message withheld because the safety check was unavailable."
        return "Message withheld by the safety policy."

    def before_turn(*, platform, user_message, **_):
        notice = check(platform, "input", user_message)
        if notice:
            return {"action": "block", "message": notice}

    def before_delivery(*, platform, response_text, **_):
        # None lets later presentation hooks format an approved reply.
        return check(platform, "reply", response_text)

    ctx.register_hook("pre_llm_call", before_turn)
    ctx.register_hook("transform_llm_output", before_delivery, hold_stream=True)
