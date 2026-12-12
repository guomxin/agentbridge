"""Verify the original Telegram message from a persisted legacy NanoBot receipt."""

import hashlib
import json
import re


def timeline_message_key(host, instance, endpoint, request_key, role):
    """Preserve the existing role-specific idempotency key across upgrades."""
    material = json.dumps([instance, endpoint, request_key, role], separators=(",", ":")).encode()
    return host + ":telegram:" + hashlib.sha256(material).hexdigest()


def telegram_legacy_message(host, scope_json, endpoint, role, message_key):
    """For diagnostics only. The caller also groups by receipt authority and full scope."""
    if host != "nanobot" or role not in ("user", "assistant") or not endpoint:
        return False
    try:
        scope = json.loads(scope_json)
    except (TypeError, ValueError, RecursionError):
        return False
    if not isinstance(scope, list) or len(scope) != 12 or scope[10:] != [None, None]:
        return False
    subject, owner, instance, token, route_key, sender, bot, conversation, route, message = scope[:10]
    if (owner != host or not all(isinstance(s, str) and s for s in
            (subject, instance, token, route_key, sender, bot, conversation))
            or not all(re.fullmatch("[1-9][0-9]{0,15}", s) for s in (bot, sender))
            or type(message) is not int or not 0 < message < 2**53
            or route_key != f"telegram:{bot}:{sender}"
            or route != {"channel": "telegram", "accountId": bot, "to": sender}):
        return False
    return message_key == timeline_message_key(host, instance, endpoint, f"tg:{bot}:{sender}:{message}", role)
