"""Version identity and chronological evidence for shared writing.

Display codes are never sufficient to update a head. A selection is tied to
an immutable root in this subject, conversation and generation.
"""

import json
import re
import secrets

from .conversation_quality import direct
from . import conversation_document_evidence as evidence
from .conversation_presentation import delivered

MORE = re.compile(r"(?:请)?(?:继续查看|下一页)文稿版本(?: *(\d{1,18}))?")
_NAME_CHARS = r"[\w ·-]{1,32}"
_QUOTED_NAME = (
    rf"(?:「(?P<q1>{_NAME_CHARS})」|“(?P<q2>{_NAME_CHARS})”|《(?P<q3>{_NAME_CHARS})》"
    rf"|『(?P<q4>{_NAME_CHARS})』|\"(?P<q5>{_NAME_CHARS})\"|'(?P<q6>{_NAME_CHARS})')"
)
RENAME = re.compile(rf"(?:请)?(?:将|把)?(?:当前|这份|本份)?文稿(?:重?命名|改名)为{_QUOTED_NAME}")
TITLE = re.compile(
    rf"(?:文稿|稿件|通知|邮件|周报|报告|备忘录|备忘|函件|公告|方案){_QUOTED_NAME}|《(?P<q7>{_NAME_CHARS})》"
)
RESELECT = "文稿或当前版本已变化，请查看文稿版本后重新选择。"


def matched_name(match):
    if not match:
        return None
    for key in ("q1", "q2", "q3", "q4", "q5", "q6", "q7"):
        value = match.groupdict().get(key)
        if value is not None:
            return value
    return None


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS conversation_document_meta(
        root TEXT PRIMARY KEY, title TEXT, revision INTEGER NOT NULL)""")


def new_code(db):
    # Legacy ordinals are unique per display code across all owners.
    for _ in range(16):
        code = secrets.token_hex(4).upper()
        if not db.execute("SELECT 1 FROM conversation_documents WHERE document=?", (code,)).fetchone():
            return code
    raise ValueError("No unused document code")


def root(db, row, document):
    found = db.execute(
        """SELECT v.turn, m.title, coalesce(m.revision,0) AS revision,
                json_extract(c.options,'$.documentProof.kind') AS kind
           FROM conversation_documents v JOIN conversation_turns t ON t.id=v.turn
           LEFT JOIN conversation_document_meta m ON m.root=v.turn
           LEFT JOIN conversation_turn_contexts c ON c.turn=v.turn
           WHERE t.subject=? AND t.conversation=? AND t.epoch=? AND v.document=?
           AND v.parent IS NULL AND t.state='answered' AND v.state!='pending' LIMIT 2""",
        (row["subject"], row["conversation"], row["epoch"], document),
    ).fetchall()
    if len(found) != 1:
        return None
    return found[0]


def bump(db, root_id, title=None):
    db.execute(
        """INSERT INTO conversation_document_meta(root,title,revision) VALUES(?,?,1)
           ON CONFLICT(root) DO UPDATE SET revision=revision+1,title=coalesce(excluded.title,title)""",
        (root_id, title),
    )


def capture(db, row, options, seen):
    """Only visible heads can be replaced. Capture a revision even for A → B → A."""
    if not seen:
        return
    heads, lists = {}, {}
    for r in db.execute(
        """SELECT t.id,t.ticket,v.document,v.state,json_extract(c.options,'$.versionList') AS version_list
           FROM conversation_turns t LEFT JOIN conversation_documents v ON v.turn=t.id
           LEFT JOIN conversation_turn_contexts c ON c.turn=t.id
           WHERE t.subject=? AND t.conversation=? AND t.epoch=? AND t.state='answered'
             AND t.ticket IN (SELECT value FROM json_each(?))
             AND (v.state='current' OR json_type(c.options,'$.versionList') IS NOT NULL)""",
        (row["subject"], row["conversation"], row["epoch"], json.dumps([n for n, _ in seen])),
    ):
        if r["state"] == "current":
            key = root(db, row, r["document"])
            if key:
                heads[r["document"]] = [key["turn"], r["id"], key["revision"]]
        summary = r["version_list"] and json.loads(r["version_list"])
        if isinstance(summary, dict) and evidence.page_valid(r["id"], summary):
            lists[str(r["ticket"])] = {k: summary[k] for k in ("before", "heads")}
    if heads:
        options["documentHeads"] = heads
    if lists:
        # Only the last visible list is an implicit continuation. Do not copy
        # a chain of prior lists into each new question.
        options["documentPage"] = lists[max(lists, key=int)]


def seen(row):
    return set(row["context"]["seen"])


def expected(db, row, base, versions):
    key = root(db, row, base["document"])
    if not key:
        return None
    doc = base["document"]
    head = next((r for r in versions if r["document"] == doc and r["version_state"] == "current"), None)
    if not head:
        return None
    options = row["context"]["options"]
    frozen = options.get("documentHeads", {}).get(doc)
    if not frozen:
        frozen = options.get("documentPage", {}).get("heads", {}).get(doc)
    if frozen != [key["turn"], head["id"], key["revision"]]:
        return None
    return head["id"]


def page(db, service, row, versions, more):
    from .conversation_documents import _digest
    from .conversation_decisions import permitted
    from .conversation_memory import scope
    cache = scope(row)
    boundary = row["ticket"]
    if more:
        previous = row["context"]["options"].get("documentPage") or {}
        boundary = previous.get("before")
        if not boundary or (more[1] and int(more[1]) != boundary):
            return direct("请先查看文稿版本，再按列表提示继续翻页。", "reselect", "document_page", purpose="document")
    rows = [v for v in versions if v["ticket"] < boundary][:31]
    if not rows:
        text = "当前会话还没有可查看的文稿。" if not more else "没有更早的可用版本。"
        return direct(text, "continue", "document_empty", purpose="document")
    labels = {"current": "当前", "alternative": "待选择", "previous": "历史"}
    result = ["文稿版本（从新到旧）"]
    heads, entries = {}, []
    for item in rows[:30]:
        code = item["document"]
        key = root(db, row, code)
        if not key:
            continue
        sources = [item]
        name = evidence.title_source(db, row, key["turn"]) if key["title"] else None
        label = ""
        if name and permitted(db, service, name, cache):
            label = "「" + key["title"] + "」"
            sources.append(name)
        entries.append({"sources": [[x["id"], _digest(x)] for x in sources]})
        result.append(f"文稿 {code} 第 {item['ordinal']} 版 · {labels[item['version_state']]}{label}")
        if item["version_state"] == "current":
            heads[code] = [key["turn"], item["id"], key["revision"]]
    before = rows[29]["ticket"] if len(rows) > 30 else None
    if before:
        result.append("继续查看文稿版本 " + str(before))
    result.append("发送「查看文稿 编号 第 2 版正文」核对，或引用对应完整回复。")
    text = "\n".join(result)
    evidence.save_page(db, row, text, entries, [v["ticket"] for v in rows[:30]], heads, before)
    return direct(text, "continue", "document_versions", purpose="document")


def choose(db, row, base):
    key = root(db, row, base["document"])
    if not key:
        raise ValueError("Unverified root")
    db.execute(
        """UPDATE conversation_documents SET state=CASE WHEN turn=? THEN 'current' ELSE 'previous' END
           WHERE document=? AND state!='pending' AND turn IN (SELECT id FROM conversation_turns
             WHERE subject=? AND conversation=? AND epoch=? AND state='answered')""",
        (base["id"], base["document"], row["subject"], row["conversation"], row["epoch"]),
    )
    bump(db, key["turn"])
