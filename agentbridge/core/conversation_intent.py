"""Parse destinations before loading any skills. No I/O, no implicit execution."""
from dataclasses import dataclass
import re
import unicodedata

from . import conversation_oa_selection as oa
from .conversation_controls import enabled
from .skill_selection import selector_payload


BUSINESS = re.compile(
    r"(?:提交|办理|处理|准备|同意|拒绝|取消|续办|恢复|修改|授权)(?:第.{1,6}[项条]|[这该][条项]|原任务|待办|审批|日志|核对卡)"
)
READ = re.compile("查询|总结|读取|复核|重查|查一下|核实")
# A shared verb does not identify a target. Require an object and a
# corresponding change, independent of which operation matched first.
_NUMBER = re.compile(r"第 *([一二三四五六七八九十百]+) *版")
CODE = re.compile(r"(?:文稿|稿件) *(?:编号 *)?([A-Za-z0-9]+)")
_HEX = re.compile(r"[a-fA-F0-9]{8}")


def document_text(message):
    """Normalize an explicit address once for both conflict and version checks."""
    raw = unicodedata.normalize("NFKC", message)
    # In a watch command this clause chooses a delivery channel. Treating
    # 查看 as a document action misreads 《流程标题》7天 as document id 7.
    # The business adapter still receives and checks the unmodified request.
    if re.match(r"^\s*(?:请)?(?:帮我)?(?:调整|恢复)?关注《[^《》\n]+》", raw):
        raw = re.sub(r"([,;])\s*(?:只|仅)?(?:在)?工作台查看\s*(?=[,;。!]|$)", r"\1不推送", raw)

    def number(match):
        try:
            return "第" + str(oa.ordinal(match[1])) + "版"
        except ValueError:
            return match[0]

    if CODE.search(raw):
        raw = re.sub(r"(文稿|稿件) *(?:编号 *)?([0-9a-fA-F]{8})(?![0-9A-Za-z]) *的?", r"\1 \2 ", raw)
    return _NUMBER.sub(number, raw).strip()


VERSION = re.compile(
    r"(?:(?:文稿|稿件) *([0-9a-fA-F]{8}) *)?(?:第 *([1-9][0-9]{0,5}) *版|[vV]([1-9][0-9]{0,5})\b)"
)
_EDIT = (
    r"(?:改写|修改为?|调整为|改得|改成|改为|换成|更正为|精简|缩短|缩成|扩写|润色|重写|改短|再短|"
    r"正式些|补上|补充|加上|删掉|去掉|撤回这次修改)"
)
CHANGE = re.compile(_EDIT)
_FACT = re.compile(r"(?:统计周期|项目周期|交付日|截止日|例会日|统计口径|估算单位)" + _EDIT)
_HOURS = re.compile(r"(?:日志|工时)(?:的?工时)?"+_EDIT+r"(?:为)?[0-9一二两三四五六七八九十.半]+(?:个)?小时")
SEPARATE = "本轮包含不同操作，请分开发送并分别指定目标。未执行操作。"


_TYPENAME = r"通知|邮件|周报|报告|备忘录|备忘|函件|公告|方案"
_TYPED = re.compile(_TYPENAME)
_DOCUMENT = re.compile(_TYPENAME + r"|文稿|稿件|原稿|初稿|上一版|原文|本稿|这段文字|第[0-9]+版")
_DOC_LABEL = r"(?:文稿|稿件|" + _TYPENAME + r")"
_TITLE = re.compile(
    rf"(?:{_DOC_LABEL}(?:「([^」]+)」|“([^”]+)”|《([^》]+)》|『([^』]+)』|\"([^\"]+)\"|'([^']+)')|《([^》]+)》)"
)
_QUOTED_PHRASE = re.compile(r"「[^」]+」|“[^”]+”|『[^』]+』|\"[^\"]+\"|'[^']+'")
_CREATE_DOC = re.compile(
    r"(?:起草|写一[份篇封段]|拟一[份篇封]|拟稿|草拟|另写一?[份篇封]?|另起一?[份篇封]?|作为新稿)"
    r"(?:一份|一篇|一封|一段|一个)?(?:" + _TYPENAME + r"|文稿|稿件|说明|材料|草稿|内容|正文)?"
)
_OPINION_ONLY = re.compile(r"(?:审批|办理|处理|审核)意见")
_META_EXPLAIN = re.compile(
    r"^(?:请|帮我|请帮我)?(?:仅|只)?(?:解释|说明|分析|介绍)(?:一下)?|"
    r"(?:是什么意思|的含义|的意思|是什么指令|这条指令|指什么|怎么理解)[？?]?$"
)
_BAD_ORDINAL = re.compile(r"第 *(?![几哪什么])[^，。,；;\s]{1,16} *版")
_TARGET = re.compile(r"(?:办理|处理)(?:(?:刚才|最近|最新|刚刚|我的|那份|的|OA|待办|清单|列表|中|里)*)"
                     r"(?:第[^，。,；;\n]{1,12}?[条项]|[该这][条项])", re.I)
_NEGATE_EDIT = re.compile(
    r"(?:不要|不必|无需|无须|不用|不需要|不需|没必要|没有必要|用不着|禁止|请勿|切勿|勿|别|先别|先不|暂不|不准|不能|不可|不得|不应|不宜|不再|不想|不(?="
    + _EDIT
    + r")).*?"
    + _EDIT
)
_SPLIT = re.compile(r"[，,。；;\n]|然后|同时|顺便|并且|接着|并(?=把|将|办理|处理|提交|修改|润色|起草|写一|拟一|草拟|另写|另起)")
_SUBMIT = re.compile(r"(?<!不要)(?<!不必)(?<!不用)(?<!禁止)(?<!无需)(?<!不)(?<!别)提交")


def _extract_titles(raw, *, allow_book=False):
    found = set()
    for match in _TITLE.finditer(raw):
        if match.group(7) is not None and not allow_book:
            continue
        for value in match.groups():
            if value is not None:
                found.add(value)
                break
    return found


def _sub_titles(text, *, allow_book=False):
    def repl(match):
        if match.group(7) is not None and not allow_book:
            return match.group(0)
        return "文稿"

    return _TITLE.sub(repl, text)


@dataclass(frozen=True)
class Intent:
    actions: tuple
    document_kind: str | None
    forbid_edit: bool
    negated_change: bool
    target: bool
    task_selection: oa.Selection | None
    limited: bool
    conflict: bool
    revision_conflict: bool

    def missing_binding(self, unquoted):
        """Quoted examples never supply or consume a real task selection."""
        return bool(self.target and self.task_selection is None
                    and _TARGET.search(re.sub(r"[^\S\n]+", "", document_text(unquoted))))

    def stop(self, claim):
        from .conversation_quality import direct
        from . import conversation_compaction as compact
        if self.conflict:
            return direct(SEPARATE, "clarify", "multiple_actions")
        if self.target and self.task_selection is None:
            return direct("请单独说明待办清单和办理序号。只可准备，不会授权或提交。", "clarify", "task_scope")
        limited = self.limited
        if limited and (self.target or claim.row["context"].get("selected") or "read" in self.actions):
            return direct("仅限本轮文字与引用或查询要求冲突，请先选择来源。", "clarify", "reference_conflict")
        if limited and (reason := compact.current_only_notice(claim.message)):
            return direct(reason, "clarify", "current_missing")
        if self.forbid_edit and not re.search("解释|说明|什么|为何|为什么|意思|分析|介绍", claim.message):
            return direct("已保留原文，没有修改。", "decline", "edit_prohibited")
        if "document" in self.actions and not enabled("document-edit"):
            return direct("文稿编辑已暂停，请核对原文。", "decline", "document_paused")


def parse(message):
    from .conversation_compaction import only_current
    raw = document_text(message)
    text = re.sub(r"[^\S\n]+", "", raw)
    actions, kinds = [], set()
    deny = False
    creates = 0
    versions = {(code.upper() if code else "", n or v) for code, n, v in VERSION.findall(raw)}
    has_doc_verb = bool(
        CHANGE.search(text)
        or re.search("切回|切换|选择|使用|查看|命名|改名|恢复|保存|起草|另写|另起", text)
    )
    titles = _extract_titles(raw, allow_book=has_doc_verb)
    stripped_titles_raw = _sub_titles(raw, allow_book=has_doc_verb)
    codes = set(x.upper() for x in CODE.findall(stripped_titles_raw))
    targets = _TARGET.findall(text)
    meta_explain = bool(
        _META_EXPLAIN.search(text)
        and not _CREATE_DOC.search(_QUOTED_PHRASE.sub("", stripped_titles_raw))
    )
    for part in _SPLIT.split(text):
        if BUSINESS.search(part) or _HOURS.search(part) or _TARGET.search(part):
            actions.append("task")
        if _FACT.search(part):
            actions.append("fact")
        content = _QUOTED_PHRASE.sub("", _sub_titles(part, allow_book=has_doc_verb))
        if meta_explain and (_DOCUMENT.search(part) or CHANGE.search(part)):
            deny = True
            continue
        is_create = bool(
            _CREATE_DOC.search(content)
            and (not _OPINION_ONLY.search(content) or _TYPED.search(content))
        )
        if (
            (_DOCUMENT.search(content) and CHANGE.search(content))
            or is_create
            or re.search("切回文稿|切换文稿|文稿命名|撤回这次修改", content)
        ):
            if _NEGATE_EDIT.search(content):
                deny = True
            else:
                actions.append("document")
                kinds.update(_TYPED.findall(content))
                if is_create:
                    creates += 1
        if READ.search(part) and re.search(r"日志|评论|附件", part):
            actions.append("read")
        if re.match("(?:请|帮我)?(?:记住|删除记忆|清除记忆)", part):
            actions.append("memory")
    # Clauses may separate a topic, its predicate and the scope of a
    # prohibition. Quoted titles are data, never extra document types.
    whole = _QUOTED_PHRASE.sub("", _sub_titles(text, allow_book=has_doc_verb))
    negative = any(_NEGATE_EDIT.search(_QUOTED_PHRASE.sub("", _sub_titles(part, allow_book=has_doc_verb))) for part in _SPLIT.split(text))
    if meta_explain and (_DOCUMENT.search(text) or CHANGE.search(text)):
        deny = True
    elif CHANGE.search(whole) and _DOCUMENT.search(whole):
        deny |= negative
        kinds.update(_TYPED.findall(whole))
        if not deny and "document" not in actions:
            actions.append("document")
    if negative:
        # With no explicit object an independent prohibition must still
        # disable the implicit "edit the latest" rule. Keep facts as facts.
        if re.search("解释|说明|什么|为何|为什么|意思|分析|介绍|词义", text):
            deny = True
    groups = set(actions)
    # Reading evidence and producing a revision are compatible. Keep all
    # object, version, memory mutation and explicit task conflicts below.
    combined = groups == {"read", "document"}
    conflict = (len(groups) > 1 and not combined) or creates > 1
    if groups == {"memory", "fact"} and not re.search(r"同时|然后|并且|另[外再]", text):
        conflict = False
    if targets and (_SUBMIT.search(text) or len(set(targets)) > 1):
        conflict = True
    if (
        (titles and codes)
        or len(codes) > 1
        or len(kinds) > 1
        or len(versions) > 1
        or len(titles) > 1
        or (deny and "document" in actions)
    ):
        conflict = True
    if _BAD_ORDINAL.search(_QUOTED_PHRASE.sub("", raw)) and not versions:
        conflict = True
    # Telegram encodes the same one-turn selector that Web sends separately.
    # Inspect the payload only for closed syntax. Skill resolution still receives
    # the complete message to enforce version, profile and assignment.
    payload = selector_payload(raw.strip()) if targets else None
    selection = oa.selection(message if payload is None else payload) if targets else None
    if codes and (not all(_HEX.fullmatch(code) for code in codes)
                  or ("第" in text and "版" in text and not versions)
                  or (versions and not all(code in codes for code, _ in versions))):
        conflict = True
    # Legacy coordinators need exclusive actions. A host can consult a source
    # while composing a revision, but still needs an unambiguous revision base.
    return Intent(tuple(actions), next(iter(kinds), None), deny, negative, bool(targets),
                  selection, only_current(message), conflict or combined, conflict)


def incompatible(message):
    return parse(message).conflict
