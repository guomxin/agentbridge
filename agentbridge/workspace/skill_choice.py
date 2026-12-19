"""Persist a chat selection separately from the user's original words."""
import re

from agentbridge.core.business_skills import skill_catalog


_FIELDS = {
    "skill_id": r"[a-z][a-z0-9-]{0,63}",
    "version": r"[0-9]+\.[0-9]+\.[0-9]+",
    "profile": r"[a-z][a-z0-9_]{0,31}",
    "source_id": r"[a-z][a-z0-9_-]{0,63}",
}


def normalize_choice(value):
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("助手选择无效，请重新选择。")
    if set(value) == {"disabled"} and value["disabled"] is True:
        return {"disabled": True}
    if not {"skill_id", "version"} <= value.keys() <= _FIELDS.keys():
        raise ValueError("请选择明确的助手及版本。")
    for key, field in value.items():
        if not isinstance(field, str) or len(field) > 128 or not re.fullmatch(_FIELDS[key], field):
            raise ValueError("助手、版本、模式或来源标识无效。")
    return dict(value)


def verify_choice(service, subject, choice):
    if choice.get("disabled"):
        return
    _verify_catalog(skill_catalog(service, subject), choice)


def verify_shared_choice(service, subject, choice):
    if choice.get("disabled"):
        return
    from agentbridge.core.conversation_skills import shared_catalog
    _verify_catalog(shared_catalog(service,subject), choice)


def _verify_catalog(catalog, choice):
    item = next((row for row in catalog["items"] if row["id"] == choice["skill_id"]), None)
    if not item or not item["assigned"] or item["status"] == "disabled" or item["version"] != choice["version"]:
        raise ValueError("所选助手已变更或不可用，请刷新目录重新选择。")
    for mode, state in item["profiles"].items():
        if "profile" in choice and choice["profile"] != mode:
            continue
        if "source_id" in choice and choice["source_id"] not in state["sources"]:
            continue
        if state["available"] or state["needs_source"]:
            return
    raise ValueError("所选助手的功能或来源不可用，请重新选择。")


def host_message(choice, text):
    """Encode only validated identifiers for the three existing host chat transports."""
    if choice.get("disabled"):
        return "本轮不使用任何助手，请求：" + text
    parts = [f"只使用技能 ID：{choice['skill_id']}@{choice['version']}"]
    if "profile" in choice:
        parts.append("模式：" + choice["profile"])
    if "source_id" in choice:
        parts.append("来源：" + choice["source_id"])
    return "，".join([*parts, "请求：" + text])
