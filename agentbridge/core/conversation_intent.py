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
_TITLE = re.compile(r"(?:文稿|稿件)[「“]([^」”]+)[」”]")
_TARGET = re.compile(r"(?:办理|处理)(?:(?:刚才|最近|最新|刚刚|我的|那份|的|OA|待办|清单|列表|中|里)*)"
                     r"(?:第[^，。,；;\n]{1,12}?[条项]|[该这][条项])", re.I)
_NEGATE_EDIT = re.compile(r"(?:不要|不必|无需|不用|禁止|请勿|别|暂不|不准|不再|不想|不(?=改|修改)).*?" + _EDIT)
_SPLIT = re.compile(r"[，,。；;\n]|然后|同时|顺便|并且|接着|并(?=把|将|办理|处理|提交|修改|润色)")
_SUBMIT = re.compile(r"(?<!不要)(?<!不必)(?<!不用)(?<!禁止)(?<!无需)(?<!不)(?<!别)提交")


@dataclass(frozen=True)
class Intent:
    actions: tuple
    document_kind: str | None
    forbid_edit: bool
    target: bool
    task_selection: oa.Selection | None
    limited: bool
    conflict: bool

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
    raw = unicodedata.normalize("NFKC", message)
    text = re.sub(r"[^\S\n]+", "", raw)
    actions, kinds = [], set()
    deny = False
    versions = {(code.upper() if code else "", n or v) for code, n, v in VERSION.findall(raw)}
    titles = set(_TITLE.findall(raw))
    targets = _TARGET.findall(text)
    for part in _SPLIT.split(text):
        if BUSINESS.search(part) or _HOURS.search(part) or _TARGET.search(part):
            actions.append("task")
        if _FACT.search(part):
            actions.append("fact")
        content = _TITLE.sub("文稿", part)
        if ((_DOCUMENT.search(content) and CHANGE.search(content))
                or re.search("切回文稿|切换文稿|文稿命名|撤回这次修改|起草一份通知", content)):
            if _NEGATE_EDIT.search(content):
                deny = True
            else:
                actions.append("document")
                kinds.update(_TYPED.findall(content))
        if READ.search(part) and re.search(r"日志|评论|附件", part):
            actions.append("read")
        if re.match("(?:请|帮我)?(?:记住|删除记忆|清除记忆)", part):
            actions.append("memory")
    # Clauses may separate a topic, its predicate and the scope of a
    # prohibition. Quoted titles are data, never extra document types.
    whole = _TITLE.sub("文稿", text)
    if CHANGE.search(whole):
        if _DOCUMENT.search(whole):
            deny |= any(_NEGATE_EDIT.search(clause) for clause in _SPLIT.split(whole))
            kinds.update(_TYPED.findall(whole))
            if not deny and "document" not in actions:
                actions.append("document")
    groups = set(actions)
    conflict = len(groups) > 1
    if groups == {"memory", "fact"} and not re.search(r"同时|然后|并且|另[外再]", text):
        conflict = False
    if targets and (_SUBMIT.search(text) or len(set(targets)) > 1):
        conflict = True
    if len(kinds) > 1 or len(versions) > 1 or len(titles) > 1 or (deny and "document" in actions):
        conflict = True
    # Telegram encodes the same one-turn selector that Web sends separately.
    # Inspect the payload only for closed syntax. Skill resolution still receives
    # the complete message to enforce version, profile and assignment.
    payload = selector_payload(raw.strip()) if targets else None
    selection = oa.selection(message if payload is None else payload) if targets else None
    return Intent(tuple(actions), next(iter(kinds), None), deny, bool(targets),
                  selection, only_current(message), conflict)


def incompatible(message):
    return parse(message).conflict
