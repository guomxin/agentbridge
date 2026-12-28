"""Version published text, never the contents of trusted cards.

A revision names exactly one original answer. Its parent and alternative heads
are durable across hosts. A stale editor produces a choice, never a lost update.
"""

import re

from .conversation_quality import direct
from .conversation_intent import CHANGE, CODE, VERSION, document_text
from .conversation_controls import enabled
from . import conversation_document_evidence as evidence
from . import conversation_document_output as output
from . import conversation_context as intake
from . import conversation_document_scope as scope
from . import conversation_compaction as compaction
from . import conversation_memory as memory
from . import conversations as conv

_CREATE = re.compile(r"(?:起草|拟一份|拟写|草拟|(?:另|新)?写一[份封篇段]|另写|生成一份|写个)(?!审批意见)")
_ROOT = re.compile(r"(?<!起草)(?<!写)(?<!一份)初稿|(?:最初|初始|原始|第一)(?:的)?(?:版本|版|稿)")
_LAST = re.compile(r"(?:上一|上个|上一个|刚才那一|当前|最新)(?:份|个)?(?:版本|版|稿|文稿)")
_SAVE = re.compile(
    r"(?:请)?(?:把|将)?(?:上面|刚才|这条|这段|此条)?(?:的)?(?:回复|回答|内容)?(?:保存|保留|存)为文稿"
)
_LIST = re.compile(r"(?:请)?(?:查看|列出|显示|看看)(?:所有|全部)?(?:文稿|稿件)(?:的)?版本(?:列表)?")
_UNAVAILABLE = "未能核实指定原文，请在当前会话引用一条仍可查看的完整回复。"
_CHOICE = "这份文稿有并行版本。请先查看文稿版本，再指定文稿编号和版本或直接引用一版。"


def initialize(db):
    scope.initialize(db)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS conversation_documents(
            turn TEXT PRIMARY KEY, document TEXT NOT NULL, ordinal INTEGER NOT NULL, parent TEXT,
            state TEXT NOT NULL, digest TEXT, expected_head TEXT,
            UNIQUE(document,ordinal));
        CREATE INDEX IF NOT EXISTS conversation_document_heads
            ON conversation_documents(document,state);
        CREATE TABLE IF NOT EXISTS conversation_references(
            turn TEXT PRIMARY KEY, source TEXT NOT NULL, digest TEXT NOT NULL, kind TEXT NOT NULL);
    """)


def erase(db, cid):
    db.execute(
        "DELETE FROM conversation_document_meta WHERE root IN (SELECT id FROM conversation_turns WHERE conversation=?)",
        (cid,),
    )
    for table in ("conversation_documents", "conversation_references"):
        db.execute(
            f"DELETE FROM {table} WHERE turn IN (SELECT id FROM conversation_turns WHERE conversation=?)",
            (cid,),
        )


def _digest(t):
    return conv.digest(t["subject"], t["conversation"], t["epoch"], t["id"], t["prompt"], t["answer"])


def _text(db, service, row, ticket, *, weekly_draft=False):
    from .conversation_decisions import permitted

    turn = intake.source(db, row, ticket)
    from . import conversation_media

    if (
        not turn
        or turn["task_id"]
        or db.execute("""SELECT 1 FROM conversation_turn_contexts WHERE turn=?
                         AND json_type(options,'$.approvalObservation') IS NOT NULL""", (turn["id"],)).fetchone()
        or conversation_media.restricted(db, turn["id"])
        or not permitted(db, service, turn, memory.scope(row))
        or output.blocked(db, turn)
    ):
        return None
    read = db.execute("SELECT source FROM conversation_references WHERE turn=? AND kind='read'",
                      (turn["id"],)).fetchone()
    if read:
        original = db.execute("SELECT * FROM conversation_turns WHERE id=?", (read[0],)).fetchone()
        if (not original or original["answer"] != turn["answer"] or not describe(db, original)
                or not scope.delivered(db, row, original)
                or not permitted(db, service, original, memory.scope(row))):
            return None
        return original
    if (
        not describe(db, turn)
        and db.execute(
            "SELECT 1 FROM conversation_decisions WHERE turn=? AND reply_hash IS NOT NULL", (turn["id"],)
        ).fetchone()
    ):
        # Direct receipts normally cannot become writing material. Only a
        # quoted nonempty draft whose signed read was revalidated above can
        # feed the explicit text-only weekly writer.
        if weekly_draft and db.execute(
            """SELECT 1 FROM conversation_decisions d
               JOIN conversation_provenance p ON p.turn=d.turn AND p.source=d.turn
               WHERE d.turn=? AND json_extract(d.skill,'$.id')='log-review'
               AND json_extract(d.proof,'$.weekly.mode')='draft'
               AND json_array_length(d.proof,'$.weekly.visible')>0
               AND d.reply_hash=json_extract(d.proof,'$.weekly.answer_sha256')""",
            (turn["id"],),
        ).fetchone():
            return turn
        return None
    return turn


def describe(db, turn):
    entry = db.execute(
        """SELECT * FROM conversation_documents WHERE turn=? AND state!='pending'""", (turn["id"],)
    ).fetchone()
    if entry and entry["digest"] == _digest(turn) and not output.blocked(db, turn):
        return {"id": entry["document"], "version": entry["ordinal"], "state": entry["state"]}


def _versions(db, service, row, doc=None):
    from .conversation_decisions import permitted

    visible = {}
    cache = memory.scope(row)
    for r in db.execute(
        """SELECT t.*,v.document,v.ordinal,v.digest,v.state AS version_state,v.parent
        FROM conversation_documents v JOIN conversation_turns t ON t.id=v.turn
        WHERE t.subject=? AND t.conversation=? AND t.epoch=? AND t.ticket<? AND t.state='answered'
          AND v.state!='pending' AND (? IS NULL OR v.document=?)
        ORDER BY t.ticket""",
        (row["subject"], row["conversation"], row["epoch"], row["ticket"], doc, doc),
    ):
        if r["parent"]:
            parent = visible.get(r["parent"])
            if not parent or parent["document"] != r["document"] or parent["ordinal"] >= r["ordinal"]:
                continue
        if _digest(r) == r["digest"] and permitted(db, service, r, cache):
            visible[r["id"]] = r
    return list(reversed(visible.values()))


def _reserve(db, turn, parent=None, *, expected=None):
    document = parent["document"] if parent else scope.new_code(db)
    number = db.execute(
        "SELECT coalesce(max(ordinal),0)+1 FROM conversation_documents WHERE document=?", (document,)
    ).fetchone()[0]
    db.execute(
        "INSERT INTO conversation_documents VALUES(?,?,?,?,'pending',NULL,?)",
        (turn, document, number, parent and parent["id"], expected),
    )


def draft(db, service, row, parent):
    """Only the accepted final answer can occupy a version, never tool calls."""
    if not enabled("document-edit"):
        raise PermissionError
    if parent:
        row = dict(row, context=intake.at_head(db, row))
        versions = _versions(db, service, row)
        base = next((v for v in versions if v["id"] == parent), None)
        if not base or not scope.delivered(db, row, base):
            raise PermissionError
        expected = scope.expected(db, row, base, versions)
        _point(db, row, base, "edit")
        _reserve(db, row["id"], base, expected=expected if expected == parent else None)
    else:
        _reserve(db, row["id"])
    db.execute("""UPDATE conversation_turn_contexts SET options=json_set(options,'$.nativeDocument',1)
                  WHERE turn=?""", (row["id"],))


def completed(db, row, answer):
    v = db.execute(
        "SELECT * FROM conversation_documents WHERE turn=? AND state='pending'", (row["id"],)
    ).fetchone()
    if not v:
        return
    if not output.native(db, row["id"]) and row["state"] == "running" and row["attempt"] and (
        output.no_draft(answer) or output.lost_identifiers(db, row, v, answer)
    ):
        output.decline(db, row["id"])
        return
    evidence.bind(db, row, v, _digest(dict(row, answer=answer)))
    state = "current"
    if v["parent"]:
        changed = db.execute(
            """UPDATE conversation_documents SET state='previous'
                               WHERE document=? AND turn=? AND state='current'""",
            (v["document"], v["expected_head"]),
        ).rowcount
        if not changed:
            state = "alternative"
    if v["parent"] and state == "current":
        key = scope.root(db, row, v["document"])
        if not key:
            raise ValueError("Unknown document root")
        scope.bump(db, key["turn"])
    db.execute(
        "UPDATE conversation_documents SET state=?,digest=? WHERE turn=?",
        (state, _digest(dict(row, answer=answer)), row["id"]),
    )


def _point(db, row, original, kind):
    db.execute(
        "INSERT INTO conversation_references VALUES(?,?,?,?)",
        (row["id"], original["id"], _digest(original), kind),
    )


def plan(db, service, claim, *, writer=False):
    """Resolve a quote/version before admitting any model work. Return a direct decision or one exact pair."""
    row = claim.row
    ctx = row.get("context")
    if not ctx:
        return None, None
    text = document_text(claim.message).strip().removesuffix("。")
    routing = getattr(claim, "intent", None)
    selected = ctx["selected"]
    autonomous = bool((row.get("tool_route") or {}).get("autonomy") and not writer)
    # A comparison may mention several versions, or forbid edits explicitly.
    # Let the host inspect delivered versions via search_context/read_context.
    # Never reserve a version, switch heads, or replace the user's question.
    readonly = bool(routing and (routing.forbid_edit or routing.negated_change
                                 or autonomous and routing.revision_conflict))
    if readonly and (not autonomous or not selected):
        return None, None
    create, edit = bool(_CREATE.search(text)), bool(CHANGE.search(text))
    if selected:
        quoted = intake.source(db, row, selected)
        if not quoted:
            return direct(_UNAVAILABLE, "reselect", "reference_unavailable", purpose="document"), None
        if quoted["task_id"]:
            from . import conversation_opinions, conversation_skills
            if conversation_skills.native_choice(claim) and conversation_opinions.context_request(row, text):
                return None, None
            if ctx["selection"] == "reply":
                return direct("这是业务回执。请在原任务查看材料，或单独发送相应的续办指令。", "decline", "task_receipt", purpose="document"), None
            return None, None
        if output.blocked(db, quoted):
            return direct(output.NO_DRAFT, "reselect", "document_reselect", purpose="document"), None
    weekly_draft = (writer and ctx["selection"] == "reply" and enabled("derived-read")
                    and re.fullmatch(r"(?:请)?写(?:一份)?周报[，,]只根据我引用的原文", text))
    quote = _text(db, service, row, selected, weekly_draft=weekly_draft) if selected else None
    if selected and not quote:
        return direct(_UNAVAILABLE, "reselect", "reference_unavailable", purpose="document"), None
    if selected:
        selected = quote["ticket"]
    if readonly:
        _point(db, row, quote, "quote")
        return None, quote
    if (autonomous and not create and not edit and not selected
            and not text.startswith(("查看文稿", "请查看文稿", "切回文稿", "切换文稿", "选择文稿",
                                     "请切回文稿", "请使用文稿", "使用文稿", "请选择文稿"))
            and not (scope.RENAME.fullmatch(text) or _SAVE.fullmatch(text) or _LIST.fullmatch(text)
                     or scope.MORE.fullmatch(text) or text == "恢复上一版")):
        # Mentioned names, titles and ordinals are searchable data. They do
        # not designate an exclusive source, nor imply a mutation.
        return None, None
    if (create or edit or scope.RENAME.fullmatch(text) or _SAVE.fullmatch(text)
            or text.startswith(("切回文稿", "恢复上一版"))) and not enabled("document-edit"):
        return direct("文稿编辑已暂停。", "decline", "document_paused"), None
    only = compaction.only_current(text)
    if only and selected:
        return direct("本轮限定只用当前文字，请取消引用或明确改用所选原文。", "clarify", "reference_conflict", purpose="document"), None
    if only:
        if create:
            _reserve(db, row["id"])
        return None, None
    rename, title = scope.RENAME.fullmatch(text), scope.TITLE.search(text)
    if title and title.groupdict().get("q7") is not None and not (
        edit or re.search("文稿|稿件|切回|切换|选择|使用|查看|恢复|改|润色|扩写|精简|缩短|重写", text)
    ):
        title = None
    more = scope.MORE.fullmatch(text)
    if rename:
        edit = False
    # A project declaration is not an edit of the last unrelated draft.
    if (
        not selected
        and not re.search("稿|通知|邮件|一版|版本|原文|正文|报告", text)
        and not ((row.get("tool_route") or {}).get("autonomy") and "周报" in text)
        and re.search("项目|交付日|统计周期|例会日|估算单位", text)
    ):
        edit = False
    if (
        not selected
        and not create
        and re.fullmatch(
            r"(?:请|帮我)?(?:再)?(?:解释|复述|概括|总结|重述)(?:一下)?(?:刚才|上面|之前|上条|上一条)(?:的)?(?:结论|回答|回复|内容|总结|答复|结果)?[!？?]?",
            text,
        )
    ):
        previous = _text(db, service, row, intake.previous_ticket(row))
        if not previous:
            return direct(_UNAVAILABLE, "reselect", "reference_unavailable", purpose="document"), None
        _point(db, row, previous, "quote")
        return None, previous
    identity = None if title else CODE.search(text)
    first = bool(_ROOT.search(text))
    last = bool(_LAST.search(text))
    named = (
        VERSION.search(text) if "文稿" in text or "稿件" in text or "第" in text and "版" in text else None
    )
    show, save = _LIST.fullmatch(text), _SAVE.fullmatch(text)
    if (edit or save or first or last or rename) and not (selected or create or identity or title or named):
        prior = intake.source(db, row, intake.previous_ticket(row))
        if output.blocked(db, prior):
            return direct(output.NO_DRAFT, "reselect", "document_reselect", purpose="document"), None
    if not (
        more
        or rename
        or title
        or selected
        or first
        or last
        or named
        or identity
        or show
        or save
        or edit
        or create
        or text == "恢复上一版"
    ):
        return None, None
    if (
        (first or last or save or edit)
        and not selected
        and not named
        and ctx["selection"] in ("incomplete", "unavailable")
    ):
        return direct(_UNAVAILABLE, "reselect", "reference_unavailable", purpose="document"), None
    if save:
        saved = quote or _text(db, service, row, intake.previous_ticket(row))
        if not saved:
            return direct(_UNAVAILABLE, "reselect", "reference_unavailable", purpose="document"), None
        if output.blocked(db, saved):
            return direct(output.NO_DRAFT, "reselect", "document_reselect", purpose="document"), None
        entry = describe(db, saved)
        if not entry:
            _reserve(db, saved["id"])
            completed(db, saved, saved["answer"])
            entry = describe(db, saved)
        _point(db, row, saved, "select")
        return direct(
            f"已保留为文稿 {entry['id']} 第 {entry['version']} 版。",
            "continue", "document_saved", purpose="document",
        ), saved
    if create and not (first or last or named or title or identity) and (not edit or not selected or "另写" in text):
        if not quote:
            ctx["options"]["newDocument"] = True
        _reserve(db, row["id"])
        if quote:
            _point(db, row, quote, "quote")
        return None, quote
    versions = _versions(db, service, row, doc=identity[1].upper() if identity else None)
    if show or more:
        listed = [v for v in versions if scope.delivered(db, row, v) and not output.blocked(db, v)]
        return scope.page(db, service, row, listed, more), None
    visible = scope.seen(row)
    # A generic "再简短些" after a non-document must remain ordinary chat.
    prior = selected or intake.previous_ticket(row)
    base = next((v for v in versions if v["ticket"] == prior), None)
    if not base and prior:
        pointer = db.execute(
            """SELECT r.source FROM conversation_references r JOIN conversation_turns t ON t.id=r.turn
                               WHERE t.ticket=? AND r.kind IN ('select','read') AND t.state='answered'""",
            (prior,),
        ).fetchone()
        if pointer:
            base = next((v for v in versions if v["id"] == pointer[0]), None)
    kind = routing and routing.document_kind
    frozen_heads = ctx["options"].get("documentHeads", {})

    def _intake_head(version):
        frozen = frozen_heads.get(version["document"])
        return version["id"] == frozen[1] if frozen else version["version_state"] == "current"

    if identity and not named:
        heads = [v for v in versions if v["version_state"] == "current"]
        if len(heads) != 1 or selected and heads[0]["ticket"] != selected:
            return direct(_UNAVAILABLE, "reselect", "document_version", purpose="document"), None
        base = heads[0]
    if edit and kind and not (title or named or identity):
        candidates = [
            head for head in versions
            if head["ticket"] in visible and (head["ticket"] == selected if selected else _intake_head(head))
            and (key := scope.root(db, row, head["document"]))
            and (kind in ("文稿", "稿件") or key["kind"] == kind)
        ]
        if len(candidates) != 1:
            return direct("请查看文稿版本，按唯一文稿编号和版本选择。", "clarify", "document_choice", purpose="document"), None
        base = candidates[0]
    if title and not rename:
        target_title = scope.matched_name(title)
        matches = [
            v
            for v in versions
            if v["ticket"] in visible
            and _intake_head(v)
            and (key := scope.root(db, row, v["document"]))
            and key["title"] == target_title
            and _usable_title(db, service, row, key)
        ]
        if len(matches) != 1 or (selected and selected != matches[0]["ticket"]) or named:
            return direct("请查看文稿版本，按唯一文稿编号和版本选择。", "clarify", "document_choice", purpose="document"), None
        base = matches[0]
    if rename:
        if not base or base["ticket"] not in visible or output.blocked(db, base) or not scope.expected(db, row, base, versions):
            return direct(scope.RESELECT, "reselect", "document_changed", purpose="document"), None
        key = scope.root(db, row, base["document"])
        new_name = scope.matched_name(rename) or ""
        if not new_name.strip() or re.search("密码|口令|密钥|验证码|令牌", new_name):
            return direct("请使用不含敏感信息的简短名称。", "decline", "document_label", purpose="document"), None
        scope.bump(db, key["turn"], new_name.strip())
        evidence.naming(db, row, key["turn"])
        _point(db, row, base, "select")
        return direct("已命名文稿 " + base["document"] + "。", "continue", "document_named", purpose="document"), base
    if named:
        code, num = named[1], int(named[2] or named[3])
        rows = [
            v for v in versions
            if v["ordinal"] == num
            and (not code or v["document"] == code.upper())
            and (
                code
                or not kind
                or kind in ("文稿", "稿件")
                or ((rkey := scope.root(db, row, v["document"])) and rkey["kind"] == kind)
            )
        ]
        if (
            len(rows) != 1
            or not scope.delivered(db, row, rows[0])
            or selected
            and rows[0]["ticket"] != selected
        ):
            return direct("请核对文稿编号和版本，或发送「查看文稿版本」。", "reselect", "document_version", purpose="document"), None
        base = rows[0]
    elif (first or last) and not base:
        heads = [v for v in versions if v["ticket"] in ctx["seen"] and _intake_head(v)]
        if len(heads) != 1 or quote:
            if len(heads) > 1:
                return direct(_UNAVAILABLE, "clarify", "document_choice", purpose="document"), None
            return direct(_UNAVAILABLE, "reselect", "reference_unavailable", purpose="document"), None
        base = heads[0]
    if not base:
        if text in ("撤回这次修改", "恢复上一版"):
            return direct(_UNAVAILABLE, "reselect", "reference_unavailable", purpose="document"), None
        if quote:
            _point(db, row, quote, "quote")
            if edit:
                _reserve(db, row["id"])
        return None, quote
    key = scope.root(db, row, base["document"])
    if not key or not scope.delivered(db, row, base):
        return direct(_UNAVAILABLE, "reselect", "reference_unavailable", purpose="document"), None
    if output.blocked(db, base):
        return direct(output.NO_DRAFT, "reselect", "document_reselect", purpose="document"), None
    if kind and kind not in ("文稿", "稿件") and key["kind"] != kind:
        return direct("请核对文稿类型与引用的版本。", "clarify", "document_choice"), None
    if named and text.startswith(("查看文稿", "请查看文稿")) and text[named.end():] in ("", "正文"):
        if len(base["answer"]) > 12000:
            return direct("请在网页打开原文核对。", "decline", "document_budget"), None
        _point(db, row, base, "read")
        return direct(base["answer"], "continue", "document_read", purpose="document"), base
    if first:
        base = next((v for v in versions if v["id"] == key["turn"]), None)
        if not base or not scope.delivered(db, row, base) or output.blocked(db, base):
            return direct(_UNAVAILABLE, "reselect", "reference_unavailable", purpose="document"), None
    expected = scope.expected(db, row, base, versions)
    restore = text in ("撤回这次修改", "恢复上一版")
    if restore:
        original = next((v for v in versions if v["id"] == base["parent"]), None)
        if (not original or not scope.delivered(db, row, original) or output.blocked(db, original)
                or base["version_state"] != "current" or expected != base["id"]):
            return direct(_UNAVAILABLE, "reselect", "reference_unavailable", purpose="document"), None
        edit, base = True, original
    explicit = bool(selected or named or first or text in ("撤回这次修改", "恢复上一版"))
    if not explicit and any(
        v["document"] == base["document"] and v["version_state"] == "alternative" for v in versions
    ):
        return direct(_CHOICE, "clarify", "document_branches", purpose="document"), None
    if (
        (named or title or identity)
        and re.match(r"(?:请)?(?:选择|切回|使用)文稿", text)
        and (named or title or identity).end() == len(text)
    ):
        if not expected:
            return direct(scope.RESELECT, "reselect", "document_changed", purpose="document"), None
        scope.choose(db, row, base)
        _point(db, row, base, "select")
        return direct(
            f"已切回文稿 {base['document']} 第 {base['ordinal']} 版。",
            "continue", "document_selected", purpose="document",
        ), base
    if restore:
        if len(base["answer"]) > 12000:
            return direct("原文较长，请在网页查看原版并明确选择版本。", "decline", "document_budget", purpose="document"), None
        _reserve(db, row["id"], base, expected=expected)
        _point(db, row, base, "restore")
        return direct(base["answer"], "continue", "document_restored", purpose="document"), base
    if create and re.search("另写|另起|作为新稿", text):
        _reserve(db, row["id"])
        _point(db, row, base, "quote")
        return None, base
    if edit:
        _reserve(
            db, row["id"], base, expected=expected if (first or named or expected == base["id"]) else None
        )
    _point(db, row, base, "edit" if edit else "quote")
    return None, base


def _usable_title(db, service, row, key):
    from .conversation_decisions import permitted
    name = evidence.title_source(db, row, key["turn"])
    return name and permitted(db, service, name, memory.scope(row))


def valid(db, row, cache):
    """No recursion. The set of source permissions is also copied to every derived turn."""
    if not evidence.chain(db, row, cache):
        return False
    ref = db.execute("SELECT * FROM conversation_references WHERE turn=?", (row["id"],)).fetchone()
    if ref:
        r = db.execute(
            """SELECT * FROM conversation_turns WHERE id=? AND subject=? AND conversation=?
                        AND epoch=? AND state='answered' AND ticket<?""",
            (ref["source"], row["subject"], row["conversation"], row["epoch"], row["ticket"]),
        ).fetchone()
        if not r or ref["digest"] != _digest(r) or not evidence.chain(db, r, cache):
            return False
    return True
