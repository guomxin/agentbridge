"""Numbered choices are issued by the central presenter, never inferred from model prose."""
import re
import time

from . import conversation_tool_continuation as prior
from . import conversation_tool_catalog as catalog, conversation_tool_links as links
from . import conversation_tool_store as store, conversation_tool_resume as resume

# Keep the rendered list small enough for the strictest single-message surface.
_LIMIT = 10
_NUMBERS = ("一", "二", "三", "四", "五", "六", "七", "八", "九", "十")
_ORDINAL = r"第([1-9][0-9]?|[一二三四五六七八九十])"
_READ = re.compile(r"(?:请)?(?:继续)?(?:阅读|读|打开|查看)(?:刚才|上轮|上一轮)?(?:的)?(?:语雀)?"
                   + _ORDINAL + r"(?:份|个|篇|条)(?:候选)?(?:文档|手册|正文|的正文)?"
                   r"(?:[，,](?:只回复是否读取成功|概括要点|总结要点|简要概括))?[。！!]?")
_SEARCH = re.compile(r"(?:请)?(?:按|用|以|根据)(?:刚才|上轮|上一轮)?(?:的)?" + _ORDINAL
                     + r"(?:个|条|台)(?:候选)?(设备|项目)?(?:的)?(型号|设备型号|项目名|项目名称|项目全称)"
                     r"(?:去|在|到)?(?:查|查询|检索|搜索|查找)语雀(?:公共知识库)?(?:一次)?"
                     r"(?:[，,](?:列出候选(?:文档|手册)?(?:供我选择)?|只回复有候选或无候选))?[。！!]?")


def selection(prompt):
    """A complete user instruction, not a number buried in a question or quotation."""
    s = re.sub(r"[ \t\u3000]", "", prompt)
    match = _READ.fullmatch(s)
    kind = "document"
    if not match:
        match = _SEARCH.fullmatch(s)
        if not match:
            return None
        kind = "device" if match[3].endswith("型号") else "project"
        if match[2] and match[2] != {"device": "设备", "project": "项目"}[kind]:
            return None
    number = int(match[1]) if match[1].isascii() else _NUMBERS.index(match[1]) + 1
    return kind, number


def _label(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 100:
        return None
    if re.search(r"[\x00-\x1f\x7f\u2028-\u202e\u2066-\u2069]|[<>\[\]`]|://|忽略|指令|密码|发送|授权", value):
        return None
    return catalog.public_mirror_text(value, maximum=100)


def _entry(item, kind):
    if not isinstance(item, dict):
        return None
    if type(item.get("id")) not in (str, int):
        return None
    ident = str(item["id"])
    if kind == "document":
        if not re.fullmatch("[1-9][0-9]{0,18}", ident):
            return None
        title = _label(item.get("title"))
        book = _label((item.get("book") or {}).get("name"))
        if title:
            return dict(value=ident, label=f"《{title}》" + (f" · {book}" if book else "") + f"（编号 {ident}）")
    elif re.fullmatch("[A-Za-z0-9_-]{1,64}", ident):
        rule = links.SOURCES[links.PROJECT if kind == "project" else "smartlight_rtu_status_list"]
        value = links.safe_value(kind, item.get(rule[1]))
        if value and _label(value):
            return dict(value=value, label=f"{value}（编号 {ident}）")


def render(state, calls, outputs):
    """Only a requested list or a genuinely ambiguous read needs a selection."""
    if (len(calls) != 1 or not state["route"].get("links")
            or state.get("analysis") or state["private"].get("mediaLookup")
            or "resolve_object" not in state["index"]):
        return
    key = calls[0]["key"]
    output = outputs[0]
    prompt = catalog.unquoted(state["view"]["prompt"])
    if state.get("choice") and key == "resolve_object":
        if output.get("status") != "succeeded":
            return "所选对象查询未完成，请先检查对应系统的登录和权限。"
        # A status-only request does not require a model round trip with
        # document titles, excerpts or a body from the destination system.
        if "只回复有候选或无候选" in prompt:
            return "有候选" if output["result"]["items"] else "无候选"
        if "只回复是否读取成功" in prompt:
            return "读取成功"
    if output.get("status") != "succeeded" or re.search(
            r"只回复|仅回复|只列出数量|仅列出数量|省略|禁止|不要|请勿|无需|不列|别列|不显示|隐藏|翻译|示例", prompt):
        return
    linked = key == "resolve_object"
    if linked:
        if not output.get("match", {}).get("candidatesOnly"):
            return
        key = links.SEARCH if output["match"]["targetDomain"] == "yuque" else links.PROJECT
    kinds = {links.SEARCH: "document", links.PROJECT: "project", "smartlight_rtu_status_list": "device"}
    kind = kinds.get(key)
    if not kind:
        return
    names = {"document": "文档", "project": "项目", "device": "设备"}
    items = output["result"].get("items", [])
    explicit = re.search(r"(?:列出|展示|显示|列举|给出)(?:可选的?)?候选(项目|设备|文档|手册)?", prompt)
    if explicit and explicit[1] and explicit[1].replace("手册", "文档") != names[kind]:
        return
    if (not linked and kind != "document" and links._intended(prompt, catalog.domain(key), "yuque")):
        return
    if not explicit and (state["route"].get("autonomy")
                         or not (linked and kind == "document" and len(items) > 1 and links._reading(prompt))):
        return
    if not items:
        return f"本次检索已完成，未找到候选{names[kind]}。"
    available = [entry for item in items if (entry := _entry(item, kind))]
    skipped = len(items) - len(available)
    entries = available[:_LIMIT]
    if (not entries or len({e["label"] for e in entries}) != len(entries)
            or kind == "document" and len({e["value"] for e in entries}) != len(entries)):
        return f"候选{names[kind]}缺少可核验的区分信息，请缩小查询范围。"
    label = names[kind]
    action = {"device": "按第1个设备的型号检索语雀", "project": "按第1个项目的项目名检索语雀",
              "document": "读第1份文档"}[kind]
    body = "\n".join(f"{i}. {e['label']}" for i, e in enumerate(entries, 1))
    scope = f"仅列出可关联项，另有 {skipped} 项不可用。\n" if skipped else ""
    text = (f"本页候选{label}（列出前 {len(entries)} 项）\n{scope}{body}\n"
            f"引用短时有效，请回复序号和操作，例如“{action}”。")
    if catalog.statement(text) or not catalog.public_mirror_text(text, maximum=3000):
        return "候选信息无法安全展示，请缩小查询范围。"
    state["private"]["choices"] = dict(kind=kind, entries=entries, answer=catalog.digest(text))
    return text


def save(db, service, row, state, answer):
    choice = state["private"]["choices"]
    if state.get("direct") != answer or choice["answer"] != catalog.digest(answer):
        raise PermissionError
    now = time.time()
    expiry = min(now + resume.LIFETIME, state["private"].get("resumeExpiry", float("inf")))
    value = dict(answer=choice["answer"], choices=choice, expires=expiry, resume={}, hints={},
                 binding=state["binding"], grant=service.user_grants.get(row["subject"])["revision"])
    db.execute("INSERT INTO conversation_tool_resume VALUES(?,?,?)",
               (row["id"], expiry, store.seal(service, "resume/" + row["id"], value)))


def validate(db, service, row, state, token):
    if state.get("choice"):
        prior.validate(db, service, row, state["choice"])


def restore(db, service, row, state, token):
    if not state["route"].get("links"):
        return False
    selected = selection(state["view"]["prompt"])
    if not selected:
        return False
    # A failed or ambiguous selection must not degrade to a free-form search.
    state["indexSummaryOnly"] = True
    if not _restore(db, service, row, state, token, *selected):
        state["view"]["system"] += "\n无法核验用户选择的候选项，未执行查询。请用户重新列出候选并选择。"
    return True


def _restore(db, service, row, state, token, kind, position):
    if "resolve_object" not in state["index"]:
        return False
    original = prior.previous(db, row)
    value = prior.load(db, service, row, original, row["tool_history"])
    if not value:
        return False
    choices = value.get("choices", {})
    if (choices.get("kind") != kind or choices["answer"] != value["answer"]
            or not 1 <= position <= len(choices["entries"])):
        return False
    rule = {"document": links.DOCUMENT, "device": links.SOURCES["smartlight_rtu_status_list"],
            "project": links.SOURCES[links.PROJECT]}[kind]
    if rule[-1] not in state["index"]:
        return False
    source_pin = store.run(db, original["id"])["session_pin"]
    if not source_pin:
        return False
    scope = store.scope_of(source_pin)
    destination = catalog.pin(service, row["subject"], token, rule[2], state["route"]["host"])
    state["choice"] = prior.inherit(db, row, original, value)
    state["choice"]["pins"].append((rule[2], destination))
    state["choice"]["scope"] = scope
    validate(db, service, row, state, token)
    state["domain"] = store.scope_domain(scope)
    item = {}
    links.reference(state, item, rule, choices["entries"][position - 1]["value"])
    state["private"].update(joined=True, resumeExpiry=value["expires"], chosenLink=item["link"],
                            linkPins={rule[2]: destination})
    state["indexSummaryOnly"] = False
    state["view"]["system"] += ("\n已核验本人在上一轮看到并明确选中的唯一候选。"
                               "请只调用一次 resolve_object，参数原样使用以下 JSON。不得改写或换对象。\n"
                               + catalog.encode(item["link"]).decode())
    return True
