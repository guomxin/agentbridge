"""Resolve an explicit, exclusive skill choice against the entire assigned catalog."""
import re
import unicodedata


_PREFIX = re.compile(
    r"^(?:请(?:你)?\s*)?(?:(?:这次|本次|本轮)\s*)?"
    r"(?P<only>只(?:能|准|允许)?|仅(?:限|能|允许)?|务必只)?"
    r"(?:使用|调用|选用|启用|用)\s*"
    r"(?P<account>(?:我(?:的)?(?:账号|帐号|账户|个人目录)(?:中|里)?(?:的)?|我的|名为|名称为)\s*)?"
)
_STOP = re.compile(r"(?:没|无|未|不)[^。！？\n]{0,24}(?:停(?:下|止)|别用其他|不要(?:继续|替代|改用))")
_MATERIAL = re.compile(r"^(?:这|那|以下|上述|上面|下面|所给|我给|我提供|原文|材料|附件|数据|两句|提供的)")
_ID = re.compile(r"^(?:(?:技能|助手)\s*)?(?:ID\s*[=:：]?\s*)?([a-z0-9]+(?:[-_.][a-z0-9]+)+)(?![a-z0-9_.-])", re.I)
_NOUN = re.compile(r"^([^，,。;；：:\n“”「」《》\"’‘]{1,90}?(?:助手|助理|技能))")
_ACTION = re.compile(r"^(?:[，,。;；：:！!？?]|$|来|帮|为|去|把|给|对|将|写|处|做|整|查|生|完|执|预|填|提|根|按|汇|分|核|起草|编|出|看|回答|总结)")
_QUOTED = re.compile(r'^(?:助手|技能)?\s*(?:“([^”]+)”|「([^」]+)」|《([^》]+)》|"([^"]+)"|\x60([^\x60]+)\x60)')
_ENGLISH = re.compile(r"""^(?:please\s+)?(?:only\s+use|use\s+only)\s+(?:the\s+)?(?:(?:skill|assistant)\s+)?(?:["']([^"']+)["']|([\w.-]+)\s+(?:skill|assistant)\b)""", re.I)
_UNKNOWN = "无法核实你点名的助手，请提供目录中的完整名称或技能 ID。已停止。"


def exclusive_selection(request, catalog):
    text = unicodedata.normalize("NFKC", request.strip())
    quoted_material = False
    en = _ENGLISH.match(text)
    if en:
        name = next(value for value in en.groups() if value)
    else:
        prefix = _PREFIX.match(text)
        if not prefix or not (prefix['only'] or _STOP.search(text)):
            return {"status": "ordinary"}
        target = text[prefix.end():].lstrip()
        quoted = _QUOTED.match(target)
        ident = _ID.match(target)
        noun = _NOUN.match(target)
        if not (quoted or ident or noun) or (_MATERIAL.match(target) and not quoted):
            return {"status": "ordinary"}
        match = quoted or ident or noun
        quoted_material = bool(quoted and not prefix["account"] and not _STOP.search(text)
                               and not re.search(r"助手|助理|技能", target[:match.end()]))
        name = next(value for value in match.groups() if value).strip()
        if noun and match is noun and not _ACTION.match(target[match.end():].lstrip()):
            return {"status": "stop", "message": _UNKNOWN}
        if len(name) > 128 or re.match(r"\s*(?:或(?:者)?|以及|和|、)\s*[^。\n]{0,80}(?:助手|助理|技能)",target[match.end():]):
            return {"status": "stop", "message": _UNKNOWN}
    if catalog.get("has_more") or not isinstance(catalog.get("items"), list):
        return {"status": "stop", "message": _UNKNOWN}
    def same(value):
        return isinstance(value, str) and unicodedata.normalize("NFKC", value.strip()) == name
    items = [item for item in catalog["items"] if item.get("assigned") is True
             and (same(item.get("id")) or same(item.get("name")))]
    if not items:
        if quoted_material:
            return {"status": "ordinary"}
        return {"status": "stop", "message": "当前账号未分配你点名的助手。已按要求停止。"}
    if len(items) != 1:
        return {"status": "stop", "message": "当前账号有多个同名助手，请指定目录中的技能 ID。已停止。"}
    item = items[0]
    profiles = item.get("profiles") or {}
    if item.get("status") == "disabled" or not any(
        profile.get("available") or profile.get("needs_source") for profile in profiles.values()
    ):
        return {"status": "stop", "message": "当前账号下，你点名的助手暂不可用。已按要求停止。"}
    return {"status": "selected", "id": item["id"], "version": item["version"]}
