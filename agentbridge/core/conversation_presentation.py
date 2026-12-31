"""A presentation is one complete immutable delivery, never an individual fragment."""

import hashlib
import json
import re
import time

from . import conversations as conv
from .conversation_controls import enabled


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS conversation_delivery_groups(
            turn TEXT PRIMARY KEY, surface TEXT NOT NULL, generation TEXT NOT NULL, version TEXT NOT NULL,
            messages TEXT NOT NULL, answer_hash TEXT NOT NULL, presented REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS conversation_renderings(
            turn TEXT NOT NULL, generation TEXT NOT NULL, page TEXT NOT NULL, sequence INTEGER NOT NULL,
            window INTEGER NOT NULL, view_id TEXT NOT NULL, version TEXT NOT NULL, presented REAL NOT NULL,
            PRIMARY KEY(turn,generation,page,version,window));
        CREATE INDEX IF NOT EXISTS conversation_renderings_presented
            ON conversation_renderings(presented);
    """)


def _hash(text):
    return hashlib.sha256(text.strip().encode()).hexdigest()


def _fragments(text, *, html=False):
    # OpenClaw escapes each code point before splitting. Never split an
    # entity or UTF-16 surrogate pair across two Telegram messages.
    total, size = 1, 0
    limit = 3500 if html else 4096
    for char in text:
        units = 1 if ord(char) <= 65535 else 2
        if html and char in "&<>":
            units = 5 if char == "&" else 4
        if units + size > limit:
            total += 1
            size = 0
        size += units
    return total


_TAILS = {
    "confirm": "请回到工作台原会话核对并确认或拒绝，生成的文件可在那里领取。",
    "cancellation": "请回到工作台原会话核对是否取消，尚未执行。",
    "login": "需要本人登录，请回到工作台原会话继续。",
    "notice": "请回到工作台原会话查看提示。",
}


_OA_READS = {
    "oa_workflow_detail_get": "正文", "oa_workflow_state_get": "流程状态",
    "oa_workflow_opinions_list": "审批意见", "oa_workflow_history_query": "历史查询",
    "oa_workflow_history_next": "历史续页",
}


def freeze(db, turn, items):
    # Only trusted, static copy enters the private reply. Even if an action
    # changes between parts, a receipt can only refer to its original revision.
    manifest = [[a["position"], a["revision"], None if a["kind"] == "login" and a["interaction_id"] else a["kind"]]
                for a in items]
    calls = {cid: _OA_READS[name] for cid, name in db.execute(
        "SELECT call_id,name FROM conversation_tool_calls WHERE turn=?", (turn,)) if name in _OA_READS}
    labels = {a["position"]: calls[a["call_id"]] for a in items
              if a["kind"] == "confirm" and a["call_id"] in calls}
    db.execute("""UPDATE conversation_turn_contexts
        SET options=json_insert(options,'$.telegramItems',json(?),'$.telegramOaReads',json(?))
        WHERE turn=? AND json_type(options,'$.telegramItems') IS NULL""",
        (json.dumps(manifest), json.dumps(labels), turn))


def _manifest(db, turn):
    row = db.execute("SELECT json_extract(options,'$.telegramItems') FROM conversation_turn_contexts WHERE turn=?",
                     (turn,)).fetchone()
    return json.loads(row[0]) if row and row[0] else []


def negotiate(db, row, data):
    if row["channel"] != "telegram" or _hash(row["answer"]) != data.get("answerHash"):
        return {"allowed": False}
    items = _manifest(db, row["id"])
    saved = db and db.execute("SELECT json_extract(options,'$.telegramOaReads') FROM conversation_turn_contexts WHERE turn=?",
                              (row["id"],)).fetchone()
    labels = json.loads(saved[0]) if saved and saved[0] else {}
    tails, reads = [], []
    for pos, _, kind in items:
        if kind == "confirm" and str(pos) in labels:
            reads.append(labels[str(pos)])
        elif kind in _TAILS:
            tails.append(f"第{len(tails)+1}项：{_TAILS[kind]}")
    if reads:
        names = "、".join(dict.fromkeys(reads))
        tails.append(f"OA 阅读（{names}）共 {len(reads)} 项，可能标为已读。仅可在工作台原会话逐项确认或拒绝，私聊回复无效。")
    version = data.get("presentationVersion")
    if "presentationVersion" in data and type(version) is not int:
        return {"allowed": False}
    if version == 3:
        if "partCount" in data:
            return {"allowed": False}
        answer = row["answer"].strip()
        # Only suppress a stand-alone misdirection. Never infer actions or
        # permissions from model prose, and keep mixed answers intact.
        only_route = len(reads) == len(items) and reads and re.fullmatch(
            r"(?:请|您可以|可以|请您)[^。！？!?\n]{0,40}(?:Telegram|TG|私聊|聊天窗口)"
            r"[^。！？!?\n]{0,38}(?:确认|拒绝|同意)(?:即可)?[。！!]?", answer, re.I)
        text = "\n\n".join(tails if only_route else [answer, *tails])
        return dict(allowed=True, presentationVersion=3, tails=tails,
                    **({"tailsOnly": True} if only_route else {}),
                    displayHash=hashlib.sha256(text.encode()).hexdigest(),
                    partCount=_fragments(text, html=row["host"] == "openclaw"))
    if tails or len(items) > 1:
        return {"allowed": False}
    if "presentationVersion" not in data:
        return {"allowed": True}
    parts = 1 if row["host"] == "openclaw" else _fragments(row["answer"])
    if version != 2 or type(data.get("partCount")) is not int or data["partCount"] != parts:
        return {"allowed": False}
    return dict(allowed=True, presentationVersion=2, partCount=parts)


def _matches(db, row, data):
    if data.get("presentationVersion") != 3:
        return "displayHash" not in data and negotiate(db, row, data)["allowed"]
    shown = negotiate(db, row, {"presentationVersion": data["presentationVersion"], "answerHash": data.get("answerHash")})
    return (shown["allowed"] and data.get("displayHash") == shown["displayHash"]
            and type(data.get("partCount")) is int and data["partCount"] == shown["partCount"])


def observe_incomplete(db, row, data):
    """Save the first proven shortfall, never a source, rendering or delivery grant."""
    ids = data.get("messageIds")
    state = data.get("deliveryState")
    if (data.get("complete") is not False or data.get("presentationVersion") not in (2, 3)
            or row["state"] != "answered" or row["run"] != data.get("runId")
            or not row["answer"] or _hash(row["answer"]) != data.get("answerHash")
            or not _matches(db, row, data) or not isinstance(ids, list)
            or len(ids) >= data["partCount"] or state != ("partial" if ids else "failed")
            or any(type(n) is not int or not 0 < n < 2**63 for n in ids)
            or ids != sorted(set(ids)) or ids and ids[0] <= int(row["request_key"].rsplit(":", 1)[1])):
        return False
    evidence = db.execute("""SELECT m.generation, json_extract(c.options,'$.deliveryDiagnostic') AS prior
        FROM conversation_turn_contexts c JOIN conversation_members m
        ON m.endpoint=? AND m.conversation=? AND m.generation=json_extract(c.options,'$.paired')
        WHERE c.turn=? AND c.version IS NOT NULL
        AND NOT EXISTS(SELECT 1 FROM conversation_delivery_groups WHERE turn=c.turn)
        AND NOT EXISTS(SELECT 1 FROM conversation_presentations p WHERE p.surface=m.endpoint
            AND p.generation=m.generation AND p.message_id IN (SELECT value FROM json_each(?)))""",
        (row["endpoint"], row["conversation"], row["id"], json.dumps(ids))).fetchone()
    if not evidence:
        return False
    # Retain only a digest of the confirmed prefix. A later report cannot
    # replace a confirmed part or move the historical cutoff forward.
    prior = json.loads(evidence["prior"] or "{}")
    def prefix(count):
        return conv.digest(row["id"], evidence["generation"], data["answerHash"], data["partCount"], ids[:count])
    if prior and (prior["state"] != state or prior["proof"] != prefix(prior.get("count", 1))):
        return False
    note = dict(state=state, proof=prefix(len(ids)), count=len(ids), at=prior.get("at", time.time()))
    db.execute("""UPDATE conversation_turn_contexts
        SET options=json_set(options,'$.deliveryDiagnostic',json(?)) WHERE turn=?""",
        (json.dumps(note), row["id"]))
    return True


def receipt(db, row, data):
    """Persist the approved send and its ordered message set in one transaction."""
    ids = data.get("messageIds")
    if (
        row["channel"] != "telegram"
        or "deliveryState" in data
        or row["state"] != "answered"
        or row["run"] != data.get("runId")
        or _hash(row["answer"]) != data.get("answerHash")
        or not isinstance(ids, list)
        or not 1 <= len(ids) <= 128
        or any(type(n) is not int or not 0 < n < 2**63 for n in ids)
        or ids != sorted(set(ids))
        or ids[0] <= int(row["request_key"].rsplit(":", 1)[1])
        or data.get("complete") is not True
    ):
        return False
    # Legacy clients may split earlier. A long answer can never be attested
    # by a single id, and a negotiated batch must match the exact split.
    if not _matches(db, row, data):
        return False
    modern = data.get("presentationVersion") == 3
    expected = data["partCount"] if modern else _fragments(row["answer"])
    if len(ids) < expected:
        return False
    if "partCount" in data and (type(data["partCount"]) is not int or data["partCount"] != len(ids)
                                or len(ids) != expected):
        return False
    if not modern and row["host"] == "openclaw" and (len(ids) != 1 or _fragments(row["answer"], html=True) > 1):
        return False
    ctx_meta = db.execute(
        """SELECT version, json_extract(options,'$.paired'), json_extract(options,'$.deliveryDiagnostic')
           FROM conversation_turn_contexts WHERE turn=?""",
        (row["id"],),
    ).fetchone()
    endpoint = row["endpoint"]
    member = db.execute("SELECT generation FROM conversation_members WHERE conversation=? AND endpoint=?",
                        (row["conversation"], endpoint)).fetchone()
    if not ctx_meta or not ctx_meta[0] or not member:
        return False
    generation = member[0]
    if ctx_meta[1] and ctx_meta[1] != generation:
        return False
    if ctx_meta[2]:
        try:
            diag = json.loads(ctx_meta[2])
        except (TypeError, ValueError):
            return False
        expected_proof = conv.digest(row["id"], generation, data["answerHash"], len(ids), ids[:diag.get("count", 1)])
        if diag.get("state") != "partial" or diag.get("proof") != expected_proof:
            return False
    prior = db.execute("SELECT * FROM conversation_delivery_groups WHERE turn=?", (row["id"],)).fetchone()
    if prior:
        return _verified(db, row, prior, generation) == ids
    if db.execute("""SELECT 1 FROM conversation_presentations
                     WHERE surface=? AND generation=? AND (turn=? OR message_id IN (SELECT value FROM json_each(?)))""",
                  (endpoint, generation, row["id"], json.dumps(ids))).fetchone():
        return False
    if db.execute("""SELECT 1 FROM conversation_item_receipts WHERE endpoint=? AND generation=?
                     AND message_id IN (SELECT value FROM json_each(?))""",
                  (endpoint, generation, json.dumps(ids))).fetchone():
        return False
    when = time.time()
    db.executemany("INSERT INTO conversation_presentations VALUES(?,?,?,?,?,?)",
                   [(row["id"], endpoint, generation, n, when, ctx_meta[0]) for n in ids])
    db.execute("INSERT INTO conversation_delivery_groups VALUES(?,?,?,?,?,?,?)",
               (row["id"], endpoint, generation, ctx_meta[0], json.dumps(ids), data["answerHash"], when))
    if modern:
        db.executemany("""UPDATE conversation_item_receipts SET state='presented',updated=?
            WHERE turn=? AND endpoint=? AND generation=? AND position=? AND revision=? AND kind=? AND state='pending'""",
            [(when, row["id"], endpoint, generation, pos, rev, kind)
             for pos, rev, kind in _manifest(db, row["id"]) if kind in _TAILS])
    return True


def _verified(db, row, group, generation):
    expected=row["endpoint"]
    if group and row["channel"]=="web":
        mirror=db.execute("SELECT destination FROM conversation_mirrors WHERE turn=?",(row["id"],)).fetchone()
        if not mirror:
            return
        expected=mirror[0]
    if (not group or group["surface"] != expected or group["generation"] != generation
            or not row["answer"] or group["answer_hash"] != _hash(row["answer"])):
        return
    rows = db.execute("""SELECT p.message_id,p.presented,p.version,c.version
        FROM conversation_presentations p JOIN conversation_turn_contexts c ON p.turn=c.turn
        WHERE p.turn=? AND p.surface=? AND p.generation=? ORDER BY p.message_id""",
        (row["id"], group["surface"], generation)).fetchall()
    ids = [r[0] for r in rows]
    if (ids and json.dumps(ids) == group["messages"]
            and all(r[1] == group["presented"] and r[2] == r[3] == group["version"] for r in rows)):
        return ids


def _web(db, turn, before):
    return db.execute("""SELECT version FROM conversation_renderings WHERE turn=? AND presented<?
                         ORDER BY presented DESC LIMIT 1""", (turn, before)).fetchone()


def origin_status(db, turn, *, as_of=None):
    """Origin delivery for quality accounting. Subsequent visits are not acknowledgments."""
    row = (db.execute("SELECT * FROM conversation_turns WHERE id=?", (turn,)).fetchone()
           if isinstance(turn, str) else turn)
    if not row or row["state"] != "answered":
        return "unknown"
    cutoff = time.time() if as_of is None else as_of
    if row["channel"] == "web":
        shown = db.execute("""SELECT 1 FROM conversation_renderings
            WHERE turn=? AND generation=? AND window=0 AND presented<=?""",
            (row["id"], str(row["cursor_revision"]), cutoff)).fetchone()
        return "complete" if shown else "unknown"
    # Audit the pairing frozen at intake. The current membership is consulted
    # independently in _eligible when deciding whether reuse is allowed today.
    group = db.execute("""SELECT g.*,json_extract(c.options,'$.paired') AS paired
        FROM conversation_delivery_groups g JOIN conversation_turn_contexts c ON c.turn=g.turn
        WHERE g.turn=? AND g.presented<=?""", (row["id"], cutoff)).fetchone()
    if not group:
        note = db.execute("""SELECT json_extract(options,'$.deliveryDiagnostic.state')
            FROM conversation_turn_contexts WHERE turn=?
            AND json_extract(options,'$.deliveryDiagnostic.at')<=?""", (row["id"], cutoff)).fetchone()
        if note and note[0] in ("partial", "failed"):
            return note[0]
        return "unknown"
    return "complete" if _verified(db, row, group, group["paired"]) else "partial"


def origin(db, turn, *, as_of=None):
    return origin_status(db, turn, as_of=as_of) == "complete"


def _eligible(db, source, endpoint, generation, incoming, before, target=None):
    """Same-endpoint id order wins even if Telegram clocks or web receipts disagree."""
    group = db.execute("""SELECT g.*,m.generation AS paired FROM conversation_delivery_groups g
        JOIN conversation_members m ON m.endpoint=g.surface AND m.conversation=? WHERE g.turn=?""",
        (source["conversation"], source["id"])).fetchone()
    ids = group and _verified(db, source, group, group["paired"])
    same = source["endpoint"] == endpoint and source["channel"] == "telegram"
    if group and source["channel"]=="web" and group["surface"]==endpoint:
        if ids and group["generation"]==generation and ids[-1]<incoming and (target is None or target in ids):
            return group["version"]
        if target is not None:
            return None
        ids=None
    if same and group:
        if (ids and group["generation"] == generation and ids[-1] < incoming
                and (target is None or target in ids)):
            return group["version"]
        return None
    if target is not None:
        return None
    web = _web(db, source["id"], before)
    if web and (not ids or web[0] != group["version"]):
        return web[0]
    if ids and group["presented"] < before:
        return group["version"]
    return web and web[0]


def delivered(db, row, item):
    """Check one older, explicitly requested version without a rolling-window shortcut."""
    ctx = row["context"]
    if not enabled("presentation-use"):
        return False
    if item["ticket"] in ctx["seen"]:
        if row["channel"] != "web" or item["ticket"] in (ctx.get("options") or {}).get("webRendered", ()):
            return True
    opts = ctx["options"]
    before = opts.get("presentedBefore")
    if not before:
        return False
    source = db.execute("""SELECT * FROM conversation_turns WHERE id=? AND ticket=? AND subject=?
        AND conversation=? AND epoch=? AND ticket<? AND state='answered'""",
        (item["id"], item["ticket"], row["subject"], row["conversation"], row["epoch"], row["ticket"])).fetchone()
    if not source:
        return False
    group = db.execute("SELECT presented FROM conversation_delivery_groups WHERE turn=?", (item["id"],)).fetchone()
    if group and group[0] >= row["created"] and source["endpoint"] == row["endpoint"]:
        return False  # Never let a late receipt add a same-chat candidate to an older intake.
    return bool(_eligible(db, source, row["endpoint"], opts.get("paired"), opts.get("inbound", 0), before))


def private(db, row, data, route, options):
    generation = conv.turn_generation(db, row["id"], route)
    original = int(data["requestKey"].rsplit(":", 1)[1])
    before = min(row["created"], data["receivedAt"])
    options.update(inbound=original, paired=generation, presentedBefore=before)
    target = data.get("replyTo")
    selected = None
    seen = {}
    scope = (row["subject"], row["conversation"], row["epoch"], row["ticket"])
    base = """SELECT t.* FROM conversation_turns t WHERE t.subject=? AND t.conversation=? AND t.epoch=?
              AND t.ticket<? AND t.state='answered'"""
    # Read whole groups before applying the visible-turn limit. An explicit
    # reply may point further back and must still pass the same checks.
    last = None
    for source in db.execute(base + " ORDER BY t.ticket DESC", scope):
        if not last:
            last = source["ticket"]
        version = _eligible(db, source, route["id"], generation, original, before)
        if version:
            seen[source["ticket"]] = version
            if len(seen) == 100:
                break
    if target is not None:
        source = db.execute(base + """ AND t.id=(SELECT turn FROM conversation_presentations
            WHERE surface=? AND generation=? AND message_id=?)""", (*scope, route["id"], generation, target)).fetchone()
        version = source and _eligible(db, source, route["id"], generation, original, before, target)
        if not version:
            options["unmatchedReply"] = target
            return [], None, "unavailable"
        selected = source["ticket"]
        seen[selected] = version
    if last and last not in seen and not selected:
        return sorted(seen.items()), None, "incomplete"
    return sorted(seen.items()), selected, "reply" if selected else None
