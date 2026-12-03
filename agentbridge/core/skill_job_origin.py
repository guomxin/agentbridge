"""Small public provenance for skill jobs; never project a private host binding."""
import re


def public_model_origin(route):
    if not isinstance(route, dict):
        return None
    host, instance = route.get("host_type"), route.get("instance_id")
    if host not in {"openclaw", "nanobot", "pi"} or not isinstance(instance, str) or not re.fullmatch(r"[a-z][a-z0-9_.-]{0,79}", instance):
        return None
    origin = route.get("telegram_origin")
    channel = origin.get("channel", "telegram") if isinstance(origin, dict) else "workspace"
    if channel not in {"telegram", "workspace"}:
        return None
    return {"channel": channel, "host": host, "instance": instance}
