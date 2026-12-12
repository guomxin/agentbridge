"""Closed OA pending-list intent, shared by Workspace and standalone hosts."""

import re
import unicodedata

# Keep this closed grammar in sync with workspace_quick_query.mjs. Only a
# request for the list itself can be answered by the fixed result card.
CURRENT_OWN_OA_PENDING = frozenset(
    f"{prefix}{verb}{scope}oa待办"
    for prefix in ("", "请", "帮我", "请帮我")
    for verb in ("查", "查下", "查一下", "查查", "查询", "查询一下", "查看", "看看", "看下", "看一下", "列出", "列一下")
    for scope in ("", "我的", "当前", "目前", "我当前的", "我现在的", "本人", "本人当前")
)
_PENDING_QUESTIONS = frozenset({
    "我有哪些oa待办", "我现在有哪些oa待办", "我目前有哪些oa待办", "我当前有哪些oa待办",
    "目前有哪些oa待办", "当前有哪些oa待办", "现在有哪些oa待办",
    "oa有哪些待办", "oa里有哪些待办", "我的oa有哪些待办", "我的oa里有哪些待办",
})


def is_current_own_pending_query(message: object) -> bool:
    if not isinstance(message, str) or len(message) > 80:
        return False
    plain = unicodedata.normalize("NFKC", message).strip(" \t\r\n").replace(" ", "").replace("\t", "")
    plain = re.sub(r"[。.!?]$", "", plain).lower()
    if plain.endswith("有哪些"):
        return plain.removesuffix("有哪些").removesuffix("事项") in {
            "oa待办", "我的oa待办", "当前oa待办", "我当前的oa待办", "我现在的oa待办",
        }
    return (plain.removesuffix("事项") in _PENDING_QUESTIONS
            or plain.removesuffix("列表").removesuffix("事项") in CURRENT_OWN_OA_PENDING)
