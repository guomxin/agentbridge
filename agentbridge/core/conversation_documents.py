"""Version published text, never the contents of trusted cards.

A revision names exactly one original answer. Its parent and alternative heads
are durable across hosts. A stale editor produces a choice, never a lost update.
"""

import re
import secrets
import unicodedata

from . import conversation_context as intake
from . import conversation_memory as memory
from . import conversations as conv

_CREATE = re.compile(r"(?:起草|拟一份|拟写|草拟|写一[份封篇段]|生成一份|写个)(?!审批意见)")
_CHANGE = re.compile(
    r"(?:改写|修改|改得|改成|改为|精简|缩短|缩成|扩写|润色|重写|改短|再短|正式些|补上|补充|加上|删掉|去掉|撤回这次修改)"
)
_VERSION = re.compile(
    r"(?:(?:文稿|稿件) *([0-9a-fA-F]{8}) *)?(?:第 *([1-9][0-9]{0,5}) *版|[vV]([1-9][0-9]{0,5})\b)"
)
_ROOT = re.compile(r"(?:最初|初始|原始|第一)(?:的)?(?:版本|版|稿)")
_LAST = re.compile(r"(?:上一|上个|上一个|刚才那一|当前|最新)(?:份|个)?(?:版本|版|稿|文稿)")
_SAVE = re.compile(
    r"(?:请)?(?:把|将)?(?:上面|刚才|这条|这段|此条)?(?:的)?(?:回复|回答|内容)?(?:保存|保留|存)为文稿"
)
_LIST = re.compile(r"(?:请)?(?:查看|列出|显示|看看)(?:所有|全部)?(?:文稿|稿件)(?:的)?版本(?:列表)?")
_UNAVAILABLE = "未能核实指定原文，请在当前会话引用一条仍可查看的完整回复。"
_CHOICE = "这份文稿有并行版本。请先查看文稿版本，再指定文稿编号和版本或直接引用一版。"


def initialize(db):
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
    for table in ("conversation_documents", "conversation_references"):
        db.execute(
            f"DELETE FROM {table} WHERE turn IN (SELECT id FROM conversation_turns WHERE conversation=?)",
            (cid,),
        )


def _digest(t):
    return conv.digest(t["subject"], t["conversation"], t["epoch"], t["id"], t["prompt"], t["answer"])


def _text(db, service, row, ticket):
    from .conversation_decisions import permitted

    turn = intake.source(db, row, ticket)
    from . import conversation_media
    if not turn or turn["task_id"] or conversation_media.restricted(db,turn["id"]) or not permitted(db, service, turn, memory.scope(row)):
        return None
    if (
        not describe(db, turn)
        and db.execute(
            "SELECT 1 FROM conversation_decisions WHERE turn=? AND reply_hash IS NOT NULL", (turn["id"],)
        ).fetchone()
    ):
        return None
    return turn


def describe(db, turn):
    entry = db.execute(
        """SELECT * FROM conversation_documents WHERE turn=? AND state!='pending'""", (turn["id"],)
    ).fetchone()
    if entry and entry["digest"] == _digest(turn):
        return {"id": entry["document"], "version": entry["ordinal"], "state": entry["state"]}


def _versions(db, service, row, doc=None):
    from .conversation_decisions import permitted

    visible = []
    cache = memory.scope(row)
    for r in db.execute(
        """SELECT t.*,v.document,v.ordinal,v.digest,v.state AS version_state,v.parent
        FROM conversation_documents v JOIN conversation_turns t ON t.id=v.turn
        WHERE t.subject=? AND t.conversation=? AND t.epoch=? AND t.ticket<? AND t.state='answered'
          AND v.state!='pending' AND (? IS NULL OR v.document=?)
        ORDER BY t.ticket DESC LIMIT 200""",
        (row["subject"], row["conversation"], row["epoch"], row["ticket"], doc, doc),
    ):
        if _digest(r) == r["digest"] and permitted(db, service, r,cache):
            visible.append(r)
    return visible


def _reserve(db, turn, parent=None, *, select=False):
    document = parent["document"] if parent else secrets.token_hex(4).upper()
    number = db.execute(
        "SELECT coalesce(max(ordinal),0)+1 FROM conversation_documents WHERE document=?", (document,)
    ).fetchone()[0]
    expected = None
    if parent:
        expected = parent["id"]
        if select:
            head = db.execute(
                "SELECT turn FROM conversation_documents WHERE document=? AND state='current'", (document,)
            ).fetchone()
            expected = head[0] if head else None
    db.execute(
        "INSERT INTO conversation_documents VALUES(?,?,?,?,'pending',NULL,?)",
        (turn, document, number, parent and parent["id"], expected),
    )


def completed(db, row, answer):
    v = db.execute(
        "SELECT * FROM conversation_documents WHERE turn=? AND state='pending'", (row["id"],)
    ).fetchone()
    if not v:
        return
    state = "current"
    if v["parent"]:
        changed = db.execute(
            """UPDATE conversation_documents SET state='previous'
                               WHERE document=? AND turn=? AND state='current'""",
            (v["document"], v["expected_head"]),
        ).rowcount
        if not changed:
            state = "alternative"
    db.execute(
        "UPDATE conversation_documents SET state=?,digest=? WHERE turn=?",
        (state, _digest(dict(row, answer=answer)), row["id"]),
    )


def _point(db, row, original, kind):
    db.execute(
        "INSERT INTO conversation_references VALUES(?,?,?,?)",
        (row["id"], original["id"], _digest(original), kind),
    )


def plan(db, service, claim):
    """Resolve a quote/version before admitting any model work. Return fixed text or one exact pair."""
    row = claim.row
    ctx = row.get("context")
    if not ctx:
        return None, None
    text = unicodedata.normalize("NFKC", claim.message).strip().removesuffix("。")
    selected = ctx["selected"]
    if selected:
        quoted = intake.source(db, row, selected)
        if not quoted:
            return _UNAVAILABLE, None
        if quoted["task_id"]:
            if ctx["selection"] == "reply":
                return "这是业务回执。请在原任务查看材料，或单独发送相应的续办指令。", None
            return None, None
    quote = _text(db, service, row, selected) if selected else None
    if selected and not quote:
        return _UNAVAILABLE, None
    create, edit = bool(_CREATE.search(text)), bool(_CHANGE.search(text))
    first = bool(_ROOT.search(text))
    last = bool(_LAST.search(text))
    named = (
        _VERSION.search(text) if "文稿" in text or "稿件" in text or "第" in text and "版" in text else None
    )
    show, save = _LIST.fullmatch(text), _SAVE.fullmatch(text)
    if not (selected or first or last or named or show or save or edit or create or text == "恢复上一版"):
        return None, None
    if (
        (first or last or save or edit)
        and not selected
        and not named
        and ctx["selection"] in ("incomplete", "unavailable")
    ):
        return _UNAVAILABLE, None
    if save:
        saved = quote or _text(db, service, row, intake.previous_ticket(row))
        if not saved:
            return _UNAVAILABLE, None
        entry = describe(db, saved)
        if not entry:
            _reserve(db, saved["id"])
            completed(db, saved, saved["answer"])
            entry = describe(db, saved)
        _point(db, row, saved, "select")
        return f"已保留为文稿 {entry['id']} 第 {entry['version']} 版。", None
    if create and not (first or last or named or edit):
        _reserve(db, row["id"])
        if quote:
            _point(db, row, quote, "quote")
        return None, quote
    versions = _versions(db, service, row)
    if show:
        if not versions:
            return "当前会话还没有可查看的文稿。", None
        labels = {"current": "当前", "alternative": "待选择", "previous": "历史"}
        lines = [
            f"文稿 {r['document']} 第 {r['ordinal']} 版 · {labels[r['version_state']]}" for r in versions[:30]
        ]
        return "\n".join(["最近的文稿版本", *lines, "发送「切回文稿 编号 第 2 版」或引用对应回复。"]), None
    # A generic "再简短些" after a non-document must remain ordinary chat.
    prior = intake.previous_ticket(row)
    base = next((v for v in versions if v["ticket"] == prior), None)
    if not base and prior:
        pointer = db.execute(
            """SELECT r.source FROM conversation_references r JOIN conversation_turns t ON t.id=r.turn
                               WHERE t.ticket=? AND r.kind='select' AND t.state='answered'""",
            (prior,),
        ).fetchone()
        if pointer:
            base = next((v for v in versions if v["id"] == pointer[0]), None)
    if named:
        code, num = named[1], int(named[2] or named[3])
        rows = [v for v in versions if v["ordinal"] == num and (not code or v["document"] == code.upper())]
        if len(rows) != 1 or selected and rows[0]["ticket"] != selected:
            return "请核对文稿编号和版本，或发送「查看文稿版本」。", None
        base = rows[0]
    elif (first or last) and not base:
        heads = [v for v in versions if v["ticket"] in ctx["seen"] and v["version_state"] == "current"]
        if len(heads) != 1 or quote:
            return _UNAVAILABLE, None
        base = heads[0]
    if not base:
        if text in ("撤回这次修改", "恢复上一版"):
            return _UNAVAILABLE, None
        if quote:
            _point(db, row, quote, "quote")
            if edit:
                _reserve(db, row["id"])
        return None, quote
    if first:
        base = next((v for v in versions if v["document"] == base["document"] and not v["parent"]), None)
        if not base:
            return _UNAVAILABLE, None
    restore = text in ("撤回这次修改", "恢复上一版")
    if restore:
        original = next((v for v in versions if v["id"] == base["parent"]), None)
        if not original or base["version_state"] != "current":
            return _UNAVAILABLE, None
        edit, base = True, original
    explicit = bool(selected or named or first or text in ("撤回这次修改", "恢复上一版"))
    if not explicit and any(
        v["document"] == base["document"] and v["version_state"] == "alternative" for v in versions
    ):
        return _CHOICE, None
    if named and re.match(r"(?:请)?(?:选择|切回|使用)文稿", text) and named.end() == len(text):
        db.execute(
            """UPDATE conversation_documents SET state=CASE WHEN turn=? THEN 'current' ELSE 'previous' END
                      WHERE document=? AND state!='pending'""",
            (base["id"], base["document"]),
        )
        _point(db, row, base, "select")
        return f"已切回文稿 {base['document']} 第 {base['ordinal']} 版。", None
    if restore:
        if len(base["answer"]) > 12000:
            return "原文较长，请在网页查看原版并明确选择版本。", None
        _reserve(db, row["id"], base, select=True)
        _point(db, row, base, "restore")
        return base["answer"], base
    if edit:
        _reserve(db, row["id"], base, select=explicit and bool(first or named))
    _point(db, row, base, "edit" if edit else "quote")
    return None, base


def valid(db, row):
    """No recursion. The set of source permissions is also copied to every derived turn."""
    ref = db.execute("SELECT * FROM conversation_references WHERE turn=?", (row["id"],)).fetchone()
    if ref:
        r = db.execute(
            """SELECT * FROM conversation_turns WHERE id=? AND subject=? AND conversation=?
                        AND epoch=? AND state='answered' AND ticket<?""",
            (ref["source"], row["subject"], row["conversation"], row["epoch"], row["ticket"]),
        ).fetchone()
        if not r or ref["digest"] != _digest(r):
            return False
    return True
