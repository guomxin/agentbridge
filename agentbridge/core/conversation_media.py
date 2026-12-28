"""Personal, expiring shared attachments. No timeline delivery or file URLs.

A source is the original authenticated turn and its ordinal, never a filename.
Keep bytes behind the conversation's admission checks. File content, replies
and labels do not become ordinary history, skills, summaries or memory.
"""

import base64
import hashlib
import json
import re
import secrets
import subprocess
import sys
import threading
import time
import unicodedata
from pathlib import Path

from . import conversation_context as intake
from . import conversation_media_exact as exact
from . import conversation_media_xlsx as xlsx
from . import conversations as conv
from .chat_mirror import public_mirror_text
from .conversation_controls import enabled
from .conversation_media_worker import (
    FORMATS,
    MAX_BYTES,
    MAX_PAGES,
    MAX_RENDER,
    VERSION,
)
from .conversation_quality import SelectionError, direct
from .timeline_attachments import RECEIVED_DOCUMENT_TYPES, _prepared_attachment

TEXT_TYPES = {key: {suffix} for key, suffix in RECEIVED_DOCUMENT_TYPES.items() if key != "application/pdf"}
for _mime, _extra in (("text/html", ".htm"), ("text/yaml", ".yml"), ("application/yaml", ".yml")):
    TEXT_TYPES[_mime].add(_extra)
EXTENDED = {*TEXT_TYPES, "image/webp"}
TEXT_ONLY = "文本文件只可按页提取、核对或确认后概括文字，不支持图片预览和业务查询。"

TTL = 24 * 3600
LIMIT = 4
MAX_TOTAL = 12 * 1024 * 1024
OWNER_LIMIT = 64 * 1024 * 1024
JOBS = threading.BoundedSemaphore(2)
DEADLINE = 22
PART = 192 * 1024
UNAVAILABLE = "无法核验原附件或授权已失效。请回到原会话，查看附件清单后重新选择。"
SHEET_ONLY = "表格仅支持核对设备字段后查询智慧照明，不支持预览、提取全文或发送原件。"
ERRORS = {
    "sheet": "支持单张工作表或最多 8 张可见工作表的纯文本 .xlsx，最多 256 KiB、共 32 行数据。首行须有设备编号或设备编码，移除公式和链接。",
    "type": "当前入口不支持这种共享附件，请改用 PNG、JPEG 或 PDF。",
    "text_length": "请拆分文本后上传。最多 60 页，按完整行分页，每页最多 4000 字符、12000 字节。",
    "size": "每个文件最多 6 MiB，每次最多 4 份共 12 MiB。",
    "invalid": "文件损坏或实际格式与声明不一致，未读取。",
    "encrypted": "不能读取加密 PDF，请勿发送密码。",
    "unavailable": "本地提取组件暂不可用，未发送给模型。",
    "sandbox": "无法建立隔离环境，未处理文件。",
    "pixels": "页面或图片尺寸过大，请先缩小后重试。",
    "animated": "仅支持静态图片。",
    "pages": "PDF 页数必须在 1 至 60 页之间。",
    "page": "页码超出了原文件范围，请重新指定。",
    "length": "本页文字或区域过多，请缩小范围后再试。未截取部分内容。",
    "render_size": "本页图像超过传输限额，未发送给模型。",
    "busy": "当前文件处理繁忙，请稍后再试。",
    "empty": "本页没有可识别的文字，请查看原页人工核对。",
    "unclear": "无法可靠识别本页，请查看原页人工核对。",
    "timeout": "本页处理超时，未保留部分结果。",
}


class Refused(SelectionError):
    def __init__(self, message, *, outcome="decline", reason="media_unavailable"):
        super().__init__(message, outcome=outcome, reason=reason)

    @classmethod
    def source_unavailable(cls):
        return cls(UNAVAILABLE, outcome="reselect", reason="media_source_unavailable")


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS conversation_media_origins(
          turn TEXT PRIMARY KEY, generation TEXT NOT NULL, album TEXT, platform_message INTEGER,
          received REAL NOT NULL, count INTEGER NOT NULL, expected TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS conversation_media_refs(
          id TEXT PRIMARY KEY, subject TEXT NOT NULL, conversation TEXT NOT NULL, epoch INTEGER NOT NULL,
          turn TEXT NOT NULL, ordinal INTEGER NOT NULL, slot INTEGER NOT NULL, name TEXT, mime TEXT NOT NULL,
          size INTEGER NOT NULL, sha TEXT NOT NULL, pages INTEGER NOT NULL, state TEXT NOT NULL, expires REAL NOT NULL,
          UNIQUE(turn,ordinal), UNIQUE(conversation,epoch,slot));
        CREATE INDEX IF NOT EXISTS conversation_media_expiry ON conversation_media_refs(expires,state);
        CREATE TABLE IF NOT EXISTS conversation_media_bytes(
          ref TEXT PRIMARY KEY, body BLOB NOT NULL);
        CREATE TABLE IF NOT EXISTS conversation_media_parts(
          turn TEXT NOT NULL, ordinal INTEGER NOT NULL, part INTEGER NOT NULL, body BLOB NOT NULL,
          PRIMARY KEY(turn,ordinal,part));
        CREATE TABLE IF NOT EXISTS conversation_media_uses(
          turn TEXT NOT NULL, ref TEXT NOT NULL, source_sha TEXT NOT NULL, page INTEGER NOT NULL,
          purpose TEXT NOT NULL, proof TEXT NOT NULL, PRIMARY KEY(turn,ref));
        CREATE INDEX IF NOT EXISTS conversation_media_source ON conversation_media_uses(ref);
        CREATE TABLE IF NOT EXISTS conversation_media_consents(
          turn TEXT PRIMARY KEY, selector TEXT NOT NULL, destination TEXT NOT NULL,
          purpose TEXT NOT NULL, expires REAL NOT NULL, consumed TEXT UNIQUE);
    """)


def erase(db, cid):
    db.execute(
        "DELETE FROM conversation_media_bytes WHERE ref IN (SELECT id FROM conversation_media_refs WHERE conversation=?)",
        (cid,),
    )
    for table in ("origins", "parts", "uses", "consents"):
        db.execute(
            f"DELETE FROM conversation_media_{table} WHERE turn IN (SELECT id FROM conversation_turns WHERE conversation=?)",
            (cid,),
        )
    db.execute("DELETE FROM conversation_media_refs WHERE conversation=?", (cid,))


def _revoke(db, ref):
    db.execute("DELETE FROM conversation_media_bytes WHERE ref=?", (ref,))
    db.execute("UPDATE conversation_media_refs SET name=NULL,state='revoked' WHERE id=?", (ref,))
    # Purge the text of derived turns, including pending confirmations. Never
    # splice a replacement attachment into a pre-existing slot or answer.
    conv.stop_turns(db, "id IN (SELECT turn FROM conversation_media_uses WHERE ref=?)", (ref,), revoke=True)


def sweep(db, now=None):
    now = time.time() if now is None else now
    for (ref,) in db.execute(
        """SELECT r.id FROM conversation_media_refs r JOIN conversation_turns t ON t.id=r.turn
            WHERE r.state!='revoked' AND (r.expires<=? OR t.state='stopped'
            OR r.state='pending' AND (t.state='answered' OR t.deadline<=?)) LIMIT 128""",
        (now, now),
    ).fetchall():
        _revoke(db, ref)
    db.execute(
        """DELETE FROM conversation_media_parts WHERE turn IN
               (SELECT id FROM conversation_turns WHERE deadline<=? OR state IN ('stopped','answered'))""",
        (now,),
    )


def _run(body, mime, page, op):
    if mime in TEXT_TYPES:
        if op not in ("inspect", "text"):
            raise Refused(TEXT_ONLY)
        mime = "text/plain"
    if mime == xlsx.MIME and (not 1 <= page <= xlsx.MAX_SHEETS or op not in ("inspect", "lookup", "inventory")
                             or len(body) > xlsx.MAX_BYTES):
        raise Refused(SHEET_ONLY)
    if (
        not 0 < DEADLINE <= 30
        or not 0 < len(body) <= MAX_BYTES
        or not 0 < MAX_PAGES <= 60
        or not 0 < MAX_RENDER <= 1024 * 1024
        or not JOBS.acquire(blocking=False)
    ):
        raise Refused(ERRORS["busy"])
    try:
        worker = Path(__file__).with_name("conversation_media_worker.py").resolve()
        command = [sys.executable, "-I", "-B", "-S", str(worker), op, mime, str(page)]
        result = subprocess.run(
            command,
            cwd="/",
            env={
                "OMP_NUM_THREADS": "1",
                "OPENBLAS_NUM_THREADS": "1",
                "VECLIB_MAXIMUM_THREADS": "1",
                "MKL_NUM_THREADS": "1",
                "LANG": "C.UTF-8",
            },
            input=body,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=DEADLINE,
            check=True,
            close_fds=True,
        )
        if len(result.stdout) > 2 * MAX_RENDER:
            raise Refused(ERRORS["length"])
        data = json.loads(result.stdout)
        if data.get("version") != VERSION:
            raise Refused(ERRORS.get(data.get("error"), ERRORS["unavailable"]))
        return data
    except subprocess.TimeoutExpired:
        raise Refused(ERRORS["timeout"]) from None
    except (OSError, subprocess.CalledProcessError, json.JSONDecodeError, AttributeError):
        raise Refused(ERRORS["unavailable"]) from None
    finally:
        JOBS.release()


def _name(value, mime, *, web=False):
    if (not isinstance(value, str) or not isinstance(mime, str)
            or mime not in FORMATS and not (web and mime == xlsx.MIME) and not (not web and mime in TEXT_TYPES)):
        raise Refused(ERRORS["type"])
    name = unicodedata.normalize("NFC", value.strip())
    if (
        not name
        or len(name) > 120
        or "/" in name
        or "\\" in name
        or name in {".", ".."}
        or any(unicodedata.category(c).startswith("C") for c in name)
        or not public_mirror_text(name, maximum=120)
    ):
        raise Refused("文件名不适合共享，请使用不含敏感信息的简短名称。")
    suffix = Path(name).suffix.lower()
    if mime == xlsx.MIME:
        if suffix != ".xlsx":
            raise Refused(ERRORS["sheet"])
        return name
    expected = {"image/png": {".png"}, "image/jpeg": {".jpg", ".jpeg"},
                "image/webp": {".webp"}, "application/pdf": {".pdf"}, **TEXT_TYPES}
    if suffix and suffix not in expected[mime]:
        raise Refused(ERRORS["invalid"])
    return name


def prepare(attachments):
    if not enabled("files"):
        raise Refused("共享附件已暂停。")
    if not isinstance(attachments, list) or not 1 <= len(attachments) <= LIMIT:
        raise Refused(ERRORS["size"])
    prepared = []
    for i, value in enumerate(attachments):
        if (
            not isinstance(value, dict)
            or not isinstance(value.get("content"), str)
            or len(value["content"]) > MAX_BYTES * 2
        ):
            raise Refused(ERRORS["size"])
        name = _name(value.get("fileName"), value.get("mimeType"), web=True)
        if value["mimeType"] == xlsx.MIME:
            if len(attachments) != 1 or len(value["content"]) > 4 * ((xlsx.MAX_BYTES + 2) // 3):
                raise Refused(ERRORS["sheet"])
            try:
                raw = base64.b64decode(value["content"], validate=True)
            except ValueError:
                raise Refused(ERRORS["sheet"]) from None
            if not raw.startswith(xlsx.SIGNATURE) or len(raw) > xlsx.MAX_BYTES:
                raise Refused(ERRORS["sheet"])
            entry = dict(ordinal=i, content_type=xlsx.MIME, body=raw, content_hash=_hash(raw))
        else:
            entry = _prepared_attachment(value, i, allow_documents=True)
        body = entry["body"]
        if len(body) > MAX_BYTES or sum(len(f["body"]) for f in prepared) + len(body) > MAX_TOTAL:
            raise Refused(ERRORS["size"])
        prepared.append(dict(entry, attachment_id="shared:" + str(i), filename=name))
    return prepared


def _hash(body):
    return hashlib.sha256(body).hexdigest()


def _room(db, subject, size):
    active = db.execute(
        """SELECT coalesce(sum(size),0) FROM conversation_media_refs WHERE subject=?
         AND expires>? AND state IN ('pending','ready')""",
        (subject, time.time()),
    ).fetchone()[0]
    if active + size > OWNER_LIMIT:
        raise Refused("当前共享附件已达到 64 MiB，请先移除不用的附件。")


def _reserve(db, row, ordinal, mime, body, name):
    _room(db, row["subject"], len(body))
    digest = _hash(body)
    existing = db.execute(
        "SELECT * FROM conversation_media_refs WHERE turn=? AND ordinal=?", (row["id"], ordinal)
    ).fetchone()
    if existing:
        if existing["sha"] != digest or existing["name"] != name or existing["mime"] != mime:
            raise Refused.source_unavailable()
        return
    now = db.execute("SELECT received FROM conversation_media_origins WHERE turn=?", (row["id"],)).fetchone()[
        0
    ]
    # Reserve all ordinals at authenticated intake, before any byte transfer.
    # Missing or rejected files leave a gap. Completing a later part first
    # must never give it the first file's stable number.
    slot = (
        1
        + ordinal
        + db.execute(
            """SELECT coalesce(sum(o.count),0) FROM conversation_media_origins o
                    JOIN conversation_turns t ON t.id=o.turn
                    WHERE t.conversation=? AND t.epoch=? AND t.ticket<?""",
            (row["conversation"], row["epoch"], row["ticket"]),
        ).fetchone()[0]
    )
    ref = secrets.token_hex(16)
    db.execute(
        "INSERT INTO conversation_media_refs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            ref,
            row["subject"],
            row["conversation"],
            row["epoch"],
            row["id"],
            ordinal,
            slot,
            name,
            mime,
            len(body),
            digest,
            0,
            "pending",
            min(now, time.time()) + TTL,
        ),
    )
    db.execute("INSERT INTO conversation_media_bytes VALUES(?,?)", (ref, body))


def sheet_allowed(db, subject, route):
    """Only an active Web binding with an approved native lookup route."""
    from . import conversation_media_lookup as lookup

    return bool(route and route["channel"] == "web"
                and conv.approved_tool_route(db, subject, route, "smartlight", "files", "links")
                and lookup._enabled({"channel": "web", "host": route["hostType"]}))


def webp_allowed(db, subject, route):
    return bool(route and route["channel"] == "web" and enabled("files")
                and conv.approved_tool_route(db, subject, route, "files"))


def web_upload(db, turn, route, files):
    if not files:
        return
    sweep(db)
    row = db.execute("SELECT * FROM conversation_turns WHERE id=?", (turn,)).fetchone()
    if any(item["content_type"] in EXTENDED for item in files):
        if (row["channel"] != "web" or row["endpoint"] != route["id"]
                or any(item["content_type"] in TEXT_TYPES for item in files)
                or not webp_allowed(db, row["subject"], route)):
            raise Refused(ERRORS["type"])
    if any(item["content_type"] == xlsx.MIME for item in files):
        if (len(files) != 1 or row["channel"] != "web" or row["endpoint"] != route["id"]
                or not sheet_allowed(db, row["subject"], route)):
            raise Refused(ERRORS["type"])
    db.execute(
        "INSERT INTO conversation_media_origins VALUES(?,?,NULL,NULL,?,?,?)",
        (
            turn,
            conv.turn_generation(db, turn, route),
            row["created"],
            len(files),
            conv.digest(*[f["content_hash"] for f in files]),
        ),
    )
    for i, item in enumerate(files):
        _reserve(db, row, i, item["content_type"], item["body"], item["filename"])


def telegram_receive(db, turn, route, data):
    sweep(db)
    count = data.get("count")
    album = data.get("album")
    if (
        type(count) is not int
        or not 1 <= count <= LIMIT
        or album is not None
        and (not isinstance(album, str) or not re.fullmatch(r"[0-9a-f]{64}", album))
        or time.time() >= data["receivedAt"] + TTL
    ):
        raise Refused.source_unavailable()
    db.execute(
        "INSERT INTO conversation_media_origins VALUES(?,?,?,?,?,?,?)",
        (
            turn,
            conv.turn_generation(db, turn, route),
            album,
            int(data["requestKey"].rsplit(":", 1)[1]),
            data["receivedAt"],
            count,
            data["inputHash"],
        ),
    )


def telegram_part(db, row, data, route):
    """Accept an immutable ordered chunk, tolerating retries and out-of-order arrival."""
    if (
        not enabled("files")
        or row["state"] != "queued"
        or row["channel"] != "telegram"
        or row["deadline"] <= time.time()
    ):
        return False
    origin = db.execute("SELECT * FROM conversation_media_origins WHERE turn=?", (row["id"],)).fetchone()
    ordinal, number, total, size = (data.get(k) for k in ("ordinal", "part", "parts", "size"))
    digest, mime, encoded = (data.get(k) for k in ("sha256", "mimeType", "content"))
    if (
        not origin
        or origin["generation"] != conv.turn_generation(db, row["id"], route)
        or origin["received"] + TTL <= time.time()
        or any(type(i) is not int for i in (ordinal, number, total, size))
        or not 0 <= ordinal < origin["count"]
        or not 0 < size <= MAX_BYTES
        or not 0 <= number < total
        or total != (size + PART - 1) // PART
        or not isinstance(encoded, str)
        or len(encoded) > PART * 2
        or not isinstance(digest, str)
        or not re.fullmatch("[0-9a-f]{64}", digest)
    ):
        return False
    name = _name(data.get("fileName"), mime)
    if mime in EXTENDED and (row["endpoint"] != route["id"]
                            or not conv.approved_tool_route(db, row["subject"], route, "files")):
        return False
    part = base64.b64decode(encoded, validate=True)
    if len(part) != min(PART, size - number * PART):
        return False
    ready = db.execute(
        "SELECT * FROM conversation_media_refs WHERE turn=? AND ordinal=?", (row["id"], ordinal)
    ).fetchone()
    if ready:
        if (ready["sha"], ready["name"], ready["mime"], ready["size"]) != (digest, name, mime, size):
            return False
        return _read(db, ready)[number * PART : number * PART + len(part)] == part
    prior = db.execute(
        "SELECT * FROM conversation_media_parts WHERE turn=? AND ordinal=? ORDER BY part",
        (row["id"], ordinal),
    ).fetchall()
    header = conv.digest(name, mime, size, digest).encode("ascii")
    if any(
        p["body"][: len(header)] != header or p["part"] == number and p["body"] != header + part
        for p in prior
    ):
        return False
    reserved = db.execute(
        """SELECT coalesce(sum(length(body)),0) FROM conversation_media_parts p
                     JOIN conversation_turns t ON p.turn=t.id WHERE t.subject=?""",
        (row["subject"],),
    ).fetchone()[0]
    _room(db, row["subject"], reserved + len(part))
    db.execute(
        "INSERT OR IGNORE INTO conversation_media_parts VALUES(?,?,?,?)",
        (row["id"], ordinal, number, header + part),
    )
    pieces = db.execute(
        "SELECT body FROM conversation_media_parts WHERE turn=? AND ordinal=? ORDER BY part",
        (row["id"], ordinal),
    ).fetchall()
    if len(pieces) == total:
        body = b"".join(item[0][len(header) :] for item in pieces)
        used = db.execute(
            "SELECT coalesce(sum(size),0) FROM conversation_media_refs WHERE turn=?", (row["id"],)
        ).fetchone()[0]
        if used + size > MAX_TOTAL or len(body) != size or _hash(body) != digest:
            raise Refused(ERRORS["invalid"])
        _reserve(db, row, ordinal, mime, body, name)
        db.execute("DELETE FROM conversation_media_parts WHERE turn=? AND ordinal=?", (row["id"], ordinal))
    return True


def _source(db, row, *, slot=None, ref=None, pending=False, removing=False, caption=False):
    source = db.execute(
        """SELECT r.*,t.ticket,t.endpoint,t.state AS turn_state,t.host,t.channel,
        o.generation,o.album,o.platform_message FROM conversation_media_refs r
        JOIN conversation_media_origins o ON r.turn=o.turn JOIN conversation_turns t ON t.id=r.turn
        JOIN conversation_members m ON t.conversation=m.conversation AND t.endpoint=m.endpoint
        WHERE t.subject=? AND t.conversation=? AND t.epoch=? AND r.subject=t.subject AND r.conversation=t.conversation
        AND r.epoch=t.epoch AND o.generation=m.generation AND (r.id=? OR r.slot=?) AND r.expires>?
        AND r.state=? AND (t.state=? OR (t.id=? AND t.state='running'))""",
        (
            row["subject"],
            row["conversation"],
            row["epoch"],
            ref,
            slot,
            time.time(),
            "pending" if pending else "ready",
            "running" if pending else "answered",
            row["id"] if caption else None,
        ),
    ).fetchone()
    if not source:
        raise Refused.source_unavailable()
    if source["mime"] in EXTENDED and not removing:
        routes = conv.endpoints(db, row["subject"])
        endpoints = {source["endpoint"]}
        if "endpoint" in row.keys():
            endpoints.add(row["endpoint"])
        for eid in endpoints:
            selected = row["tool_route"] if "tool_route" in row.keys() and eid == row["endpoint"] else None
            approval = conv.approved_tool_route(db, row["subject"], routes.get(eid), "files", selected=selected)
            if not approval or ("tool_route" in row.keys() and eid == row["endpoint"]
                                and row["tool_route"] != approval):
                raise Refused.source_unavailable()
    if source["mime"] == xlsx.MIME and not removing:
        route = conv.endpoints(db, row["subject"]).get(source["endpoint"])
        if source["channel"] != "web" or not sheet_allowed(db, row["subject"], route):
            raise Refused.source_unavailable()
    return source


def _read(db, source):
    data = db.execute("SELECT body FROM conversation_media_bytes WHERE ref=?", (source["id"],)).fetchone()
    if not data or len(data[0]) != source["size"] or _hash(data[0]) != source["sha"]:
        raise Refused.source_unavailable()
    return data[0]


def valid(db, row, cache=None):
    # The cache lives only for this SQLite snapshot. Recheck ownership and
    # expiry on each use, even if a list and three answers cite the same bytes.
    if not enabled("files") and restricted(db, row["id"]):
        return False
    if cache is None:
        cache = {}
    try:
        for use in db.execute("SELECT * FROM conversation_media_uses WHERE turn=?", (row["id"],)):
            if use["purpose"] in ("lookup-offer", "lookup"):
                from . import conversation_media_lookup
                if not conversation_media_lookup.valid(db, row, use):
                    return False
            if use["purpose"] in ("model", "proposal"):
                if not enabled("page-model", row=row):
                    return False
                if not enabled("extraction"):
                    detail = json.loads(use["proof"])
                    if detail.get("format", detail.get("sent", {}).get("format")) != "image":
                        return False
            if use["purpose"] == "local" and not enabled("extraction"):
                return False
            item = _source(db, row, ref=use["ref"], caption=use["purpose"] in ("lookup-offer", "proposal"))
            if item["mime"] in EXTENDED and use["purpose"] == "model":
                route = conv.endpoints(db, row["subject"]).get(row["endpoint"])
                approved = conv.approved_tool_route(db, row["subject"], route, "files",
                                                    model=json.loads(use["proof"])["sent"]["model"])
                if not approved or json.loads(use["proof"])["sent"]["model"] != approved["model"]:
                    return False
            if item["mime"] == xlsx.MIME and (
                use["purpose"] not in ("list", "lookup-offer", "lookup")
                or row["channel"] != "web" or row["endpoint"] != item["endpoint"]
            ):
                return False
            if item["sha"] != use["source_sha"] or not 0 <= use["page"] <= item["pages"]:
                return False
            key = ("file-verified", item["id"], item["sha"], item["size"])
            if key not in cache:
                _read(db, item)
                cache[key] = True
    except Refused:
        return False
    return True


def restricted(db, turn):
    return bool(
        db.execute(
            """SELECT 1 FROM conversation_media_uses WHERE turn=?
                              UNION ALL SELECT 1 FROM conversation_media_origins WHERE turn=?""",
            (turn, turn),
        ).fetchone()
    )


def _visible(db, row, item):
    # Direct numbering remains stable. A displayed receipt for this exact file
    # (including an explicitly requested list) proves what the user saw.
    ctx = row.get("context") or {}
    seen = ctx.get("seen") or {}
    allow_history = (
        ctx.get("selection") not in ("unavailable", "unavailable_view")
        and not (ctx.get("options") or {}).get("historyOnly")
    )
    if item["ticket"] in seen:
        if intake.source(db, row, item["ticket"]):
            return True
    elif allow_history and intake.presentation.delivered(
        db, row, {"id": item["turn"], "ticket": item["ticket"]}
    ):
        return True
    for link in db.execute(
        """SELECT t.id, t.ticket FROM conversation_media_uses u
            JOIN conversation_turns t ON u.turn=t.id WHERE u.ref=? AND u.source_sha=?
            AND t.subject=? AND t.conversation=? AND t.epoch=?
            AND t.state='answered' AND t.ticket<? ORDER BY t.ticket DESC LIMIT 100""",
        (item["id"], item["sha"], row["subject"], row["conversation"], row["epoch"], row["ticket"]),
    ):
        if link["ticket"] in seen:
            if intake.source(db, row, link["ticket"]):
                return True
        elif allow_history and intake.presentation.delivered(db, row, link):
            return True
    return False


def _link(db, row, item, page, purpose, proof):
    db.execute(
        "INSERT INTO conversation_media_uses VALUES(?,?,?,?,?,?)",
        (row["id"], item["id"], item["sha"], page, purpose, json.dumps(proof, separators=(",", ":"))),
    )


def _label(item):
    if item["mime"] in TEXT_TYPES:
        return f"第 {item['slot']} 个文件（UTF-8 文本，按行分为 {item['pages']} 页）"
    if item["mime"] == xlsx.MIME:
        return f"第 {item['slot']} 个文件（Excel，共 {item['pages']} 张工作表，仅核对设备字段）"
    return f"第 {item['slot']} 个文件" + (
        "（图片）" if item["mime"] != "application/pdf" else f"（PDF，共 {item['pages']} 页）"
    )


def _set(db, row, turn):
    return list(
        db.execute(
            """SELECT * FROM conversation_media_refs WHERE turn=? AND subject=?
               AND conversation=? AND epoch=? AND state='pending' ORDER BY ordinal""",
            (turn, row["subject"], row["conversation"], row["epoch"]),
        )
    )


def _album_status(db, item, endpoint, *, before=None):
    """Count only accepted files from the same bot and pairing, never fragments."""
    return db.execute(
        """SELECT count(*),sum((o.platform_message,r.ordinal) <= (?,?))
             FROM conversation_media_refs r
             JOIN conversation_media_origins o ON o.turn=r.turn
             JOIN conversation_turns t ON t.id=r.turn
             JOIN conversation_members m ON m.conversation=t.conversation AND m.endpoint=t.endpoint
             WHERE t.subject=? AND t.conversation=? AND t.epoch=? AND t.endpoint=?
             AND r.subject=t.subject AND r.conversation=t.conversation AND r.epoch=t.epoch
             AND o.album=? AND o.generation=? AND m.generation=o.generation
             AND r.state='ready' AND t.state='answered' AND r.expires>?
             AND (? IS NULL OR t.ticket<?)""",
        (
            item["platform_message"], item.get("ordinal", 0), item["subject"], item["conversation"],
            item["epoch"], endpoint, item["album"], item["generation"], time.time(), before, before,
        ),
    ).fetchone()


def _album_note(received):
    return f"相册目前已收 {received} 件，无法确认总数或是否收齐。请按会话文件编号选择。"


def _upload(db, row, origin):
    pending = _set(db, row, row["id"])
    if len(pending) != origin["count"] or any(i != f["ordinal"] for i, f in enumerate(pending)):
        raise Refused("附件未完整收到，未提取或转发。请重新发送所需文件。")
    return [(dict(f), _read(db, _source(db, row, ref=f["id"], pending=True))) for f in pending]


def _commit_upload(db, row, files, ready):
    for ref, raw in files:
        current = _source(db, row, ref=ref["id"], pending=True)
        if current["sha"] != _hash(raw) or _read(db, current) != raw:
            raise Refused.source_unavailable()
    if not ready:
        for ref, _ in files:
            _revoke(db, ref["id"])
        return
    for ref, _ in files:
        db.execute(
            "UPDATE conversation_media_refs SET pages=?,state='ready' WHERE id=?", (ref["pages"], ref["id"])
        )


def _catalog(db, row):
    result = []
    for item in db.execute(
        """SELECT r.id,r.mime,t.endpoint FROM conversation_media_refs r JOIN conversation_turns t ON t.id=r.turn
              WHERE r.subject=? AND r.conversation=? AND r.epoch=? AND r.expires>?
              AND r.state='ready' AND t.state='answered' AND t.ticket<? ORDER BY r.slot DESC LIMIT 21""",
        (row["subject"], row["conversation"], row["epoch"], time.time(), row["ticket"]),
    ):
        if item["mime"] == xlsx.MIME and item["endpoint"] != row["endpoint"]:
            continue
        try:
            result.append(_source(db, row, ref=item["id"]))
        except Refused:
            if item["mime"] != xlsx.MIME and item["mime"] not in EXTENDED:
                raise
    return result


def _list(db, row):
    items = _catalog(db, row)
    if not items:
        return "本会话没有可用附件。"
    lines = ["最近 20 份附件" if len(items) > 20 else "本会话的可用附件"]
    groups = {}
    for item in reversed(items[:20]):
        # Group only the displayed window, leaving admission slots untouched.
        key = (item["endpoint"], item["generation"], item["album"]) if item["album"] else item["id"]
        groups.setdefault(key, []).append(item)
    for group in groups.values():
        first = group[0]
        if first["album"]:
            count, _ = _album_status(db, dict(first), first["endpoint"], before=row["ticket"])
            lines.append(_album_note(count) + " 以下按已收原消息顺序排列。")
            group.sort(key=lambda f: (f["platform_message"], f["ordinal"]))
        for item in group:
            _link(db, row, item, 0, "list", {})
            order = f"原消息 {item['platform_message']} · " if item["album"] else ""
            lines.append(order + _label(item) + " · " + item["name"])
    if any(item["mime"] == xlsx.MIME for item in items):
        return "\n".join(lines) + "\n" + SHEET_ONLY
    return "\n".join(lines) + "\n请指定编号和页码，例如“提取第 2 个文件第 3 页”或“核对第 2 个文件第 3 页的数字”。不会自动发给模型。"


DIGITS = "一二三四五六七八九"
NUMBER = rf"(?:[1-9]\d{{0,4}}|[{DIGITS}]?十[{DIGITS}]?|[{DIGITS}两])"
LOCATION = rf"第?(?P<slot>{NUMBER})(?:个|份|张)?(?:文件|附件|文档|图片|图|PDF)(?:的)?(?:第?(?P<page>{NUMBER})页)?"
EXACT = exact.pattern(LOCATION)
QUOTED_PAGE = exact.pattern(r"(?:这页|这一页|本页|原页|该页)")
THIS_PAGE = re.compile(r"(?:请|帮我)?(?:提取|读取|查看|核对|核验)?(?:这页|这一页|本页|原页|该页)(?:呢|的文字)?[?]?")
ALBUM_PICK = re.compile(r"相册(?:中|里|内)?的?(?:第?[0-9一二三四五六七八九十两]+|首|最后|那|这)(?:个|张|份|件)?")
PICK = re.compile(
    rf"(?:请|帮我|请帮我)?(?P<op>查看|引用|看看|读取|识别|提取|提取文字|打开|分析|总结|解读|把|将|让模型查看|让模型分析)?(?:一下)?"
    rf"{LOCATION}"
    rf"(?P<how>的文字|的内容|的文本|提取文字|提取文本|识别文字|发给模型|交给模型分析|发送给模型|让模型分析|的文字发给模型|文字发给模型|的文字交给模型总结)?",
    re.IGNORECASE,
)
LIST = re.compile(
    r"(?:请)?(?:列出|打开|查看|看看|显示)?(?:本次|当前|本会话的?)?(?:已上传)?(?:文件|附件|图片)(?:列表|清单|有哪些)?[?]?"
)
MORE = re.compile(
    r"(?:再|请|帮我)?(?:读取|看看|提取|查看|分析|换成|核对|核验|那)?(?:上一页|下一页|前一页|后一页|本页|这页|那一页|这一页)"
    rf"(?:呢|的文字|(?:的)?(?:{exact.TARGET})(?:是什么|是多少)?)?[?]?"
)
CONFIRM = re.compile(r"(?:确认发送本页|确认发送|确认本次发送)([A-Fa-f0-9]{8})")
RESERVED = re.compile(
    r"确认发送(?:本页|[a-z0-9]{4})|确认本次发送|[0-9一二三四五六七八九十两]+(?:个|份|张)?(?:文件|附件|图片|PDF)"
    r"|第[0-9一二三四五六七八九十两 ]+(?:个|份|张)?(?:文档|图)(?:的)?(?:第|数字|字段|原文)"
    r"|(?:提取|发送|识别|上传|读取|查看|分析|核对|核验)(?:附件|文件|图片|PDF)"
    r"|同名(?:附件|文件|图片|PDF)|\.(?:pdf|png|jpe?g)(?=$|[^\w]|第|的|中|上|里)"
    r"|(?:这页|这一页|该页)(?:的|上|中|里)?(?:数字|字段|原文)",
    re.IGNORECASE,
)


def _compact_question(text):
    text = unicodedata.normalize("NFKC", text).strip().removesuffix("。")
    text = re.sub(
        r"(?<=[0-9A-Za-z])[ \t]+(?=[0-9A-Za-z])|(?<=[一二三四五六七八九十两])[ \t]+(?=[一二三四五六七八九十两])",
        " ",
        text,
    )
    return re.sub(
        r"(?<![0-9A-Za-z一二三四五六七八九十两])[ \t]+|[ \t]+(?![0-9A-Za-z一二三四五六七八九十两])",
        "",
        text,
    )


def _int(raw):
    if raw.isdecimal():
        return int(raw)
    if "十" in raw:
        a, b = raw.split("十")
        return (_int(a) if a else 1) * 10 + (_int(b) if b else 0)
    return 2 if raw == "两" else DIGITS.index(raw) + 1


def confirmation(prompt):
    from . import conversation_media_lookup as lookup
    text = _compact_question(prompt)
    return CONFIRM.fullmatch(text) or lookup.CONFIRM.fullmatch(text)


def control(db, row, prompt):
    """Reserve exact controls even on replay. Only the original handler grants access."""
    from . import conversation_media_lookup as lookup

    text = _compact_question(prompt)
    if confirmation(prompt) or any(p.fullmatch(text) for p in (PICK, EXACT, lookup.REQUEST, lookup.COMPOUND)):
        return True
    if QUOTED_PAGE.fullmatch(text) or THIS_PAGE.fullmatch(text) or MORE.fullmatch(text):
        return bool(db.execute("""SELECT 1 FROM conversation_turn_contexts c JOIN conversation_turns t
            ON t.ticket=c.selected WHERE c.turn=? AND c.selection='reply' AND t.subject=? AND t.conversation=?
            AND t.epoch=? AND EXISTS(SELECT 1 FROM conversation_media_uses WHERE turn=t.id)""",
            (row["id"], row["subject"], row["conversation"], row["epoch"])).fetchone())
    # A quantity, a quotation or a request to produce a table is not a selection.
    unquoted = lookup.catalog.unquoted(text)
    slot = lookup.tables._LOCATION.search(unquoted)
    if slot and not (slot[0].startswith("第") or slot["page"]):
        return False
    table = lookup.tables._TABLE.search(unquoted)
    sheet = not slot and table and table[0] not in ("文件", "附件") and (
        table[0].startswith(("这份", "上传的")) or unquoted[:table.start()].endswith(("这份", "上传的")))
    if not (slot or sheet or LIST.fullmatch(text) or ALBUM_PICK.fullmatch(text)):
        return False
    return bool(db.execute("""SELECT 1 FROM conversation_media_refs r JOIN conversation_turns t ON t.id=r.turn
        WHERE r.subject=? AND r.conversation=? AND r.epoch=? AND t.ticket<? AND r.slot=coalesce(?,r.slot)
        AND (?=0 OR (r.mime=? AND t.endpoint=?))""",
        (row["subject"], row["conversation"], row["epoch"], row["ticket"],
         _int(slot["slot"]) if slot else None, int(bool(sheet)), xlsx.MIME, row["endpoint"])).fetchone())


def _choice(db, row, match):
    item = _source(db, row, slot=_int(match["slot"]))
    if not _visible(db, row, item):
        raise Refused.source_unavailable()
    selected = row["context"]["selected"]
    if selected:
        target = intake.source(db, row, selected)
        if (
            not target
            or target["id"] != item["turn"]
            and not db.execute(
                "SELECT 1 FROM conversation_media_uses WHERE ref=? AND source_sha=? AND turn=?",
                (item["id"], item["sha"], target["id"]),
            ).fetchone()
        ):
            raise Refused("引用的消息与文件不一致，请先取消引用并重新选择。", outcome="clarify", reason="media_conflict")
    if not match["page"] and item["pages"] != 1:
        raise Refused(_label(item) + "。请明确指定其中一页。", outcome="clarify", reason="media_page_required")
    page = _int(match["page"] or "1")
    if page > item["pages"]:
        raise Refused(ERRORS["page"], outcome="decline", reason="media_page_invalid")
    if selected and db.execute(
        "SELECT 1 FROM conversation_media_uses WHERE ref=? AND turn=? AND page>0 AND page!=?",
        (item["id"], target["id"], page),
    ).fetchone():
        raise Refused("引用的页码与请求不一致，请先取消引用并重新选择。", outcome="clarify", reason="media_conflict")
    return item, page


def _quoted_page(db, row):
    # A Telegram reply or signed web quote can designate the same page. A
    # recent answer, an upload receipt or a pending proposal cannot.
    context = row["context"]
    if context["selection"] != "reply":
        raise Refused("请引用已提取或概括的单页回答，或明确写出文件编号和页码。", outcome="reselect", reason="media_reference")
    target = intake.source(db, row, context["selected"])
    if not target:
        raise Refused.source_unavailable()
    pages = db.execute(
        """SELECT ref,page FROM conversation_media_uses WHERE turn=?
        AND purpose IN ('local','model') AND page>0""",
        (target["id"],),
    ).fetchall()
    if len(pages) != 1 or not valid(db, target):
        raise Refused.source_unavailable()
    return _source(db, row, ref=pages[0]["ref"]), pages[0]["page"]


def _text_decision(item, page, result, request=None):
    plain = exact.screened_text(result.get("text"))
    if not plain:
        raise Refused("提取结果可能含敏感信息，未在聊天显示。请在原文件中核对。")
    proof = {k: v for k, v in result.items() if k != "text"}
    score = None
    review = False
    if result["method"] == "ocr":
        score = result.get("confidence")
        regions = result.get("regions")
        if (
            type(score) not in (float, int)
            or not 0 <= score <= 1
            or not isinstance(regions, list)
            or len(regions) != len(plain.split("\n"))
            or any(
                not isinstance(region, dict)
                or type(region.get("score")) not in (float, int)
                or not 0 <= region["score"] <= 1
                or type(region.get("review")) is not bool
                for region in regions
            )
            or score != min(region["score"] for region in regions)
        ):
            raise Refused(ERRORS["unclear"], outcome="decline", reason="media_uncertain")
        review = any(region["review"] for region in regions)
        display = "低于 95%" if score < exact.MIN_CONFIDENCE else f"{score:.1%}"
        label = f"本地图片识别，仅含识别区域，可能遗漏内容。最低置信度 {display}，请对照原件核对"
        if request is None and (review or score < 0.75):
            raise Refused(ERRORS["unclear"], outcome="decline", reason="media_uncertain")
    elif result["method"] == "utf8" and item["mime"] in TEXT_TYPES:
        label = "UTF-8 纯文本，按完整行分页，未解析文档格式"
    elif result["method"] == "pdf":
        label = "仅 PDF 文字层，未识别插图。图中字段可能遗漏或与文字冲突，请核对原页"
    else:
        raise Refused(ERRORS["unclear"], outcome="decline", reason="media_uncertain")
    if request is not None:
        content, proof["excerpt"] = exact.excerpt(plain, request, score, review, regions=result.get("regions"))
    else:
        content = f"以下为本地提取结果，仅供核对\n\n{plain}"
    return {
        "reply": f"第 {item['slot']} 个文件 · 第 {page} 页 · {label}\n{content}",
        "evidence": (item, page, "local", proof),
    }


def _select(db, claim, question):
    row = claim.row
    if LIST.fullmatch(question):
        return direct(_list(db, row), "continue", "media_list", purpose="attachment")
    quoted = QUOTED_PAGE.fullmatch(question)
    if THIS_PAGE.fullmatch(question) and row["context"]["selection"] == "reply":
        quoted = QUOTED_PAGE.fullmatch("核对这页的原文")
    if not quoted and (MORE.fullmatch(question) or THIS_PAGE.fullmatch(question)):
        return direct(
            "需要重新选择页面。请明确写出文件编号和页码，例如“提取第二个文件第 3 页”。",
            "reselect", "media_reference", purpose="attachment",
        )
    if match := CONFIRM.fullmatch(question):
        from . import conversation_media_consent

        return conversation_media_consent.confirm(db, claim, match[1].upper())
    from . import conversation_media_lookup
    if requested := conversation_media_lookup.select(db, claim, question):
        return requested
    request = quoted or EXACT.fullmatch(question)
    if match := request or PICK.fullmatch(question):
        item, page = _quoted_page(db, row) if quoted else _choice(db, row, match)
        if item["mime"] == xlsx.MIME:
            raise Refused(SHEET_ONLY)
        if not request and (
            match["op"] in ("分析", "总结", "解读", "让模型查看", "让模型分析", "把", "将")
            or "模型" in (match["how"] or "")
        ):
            from . import conversation_media_consent

            as_text = "文字" in (match["how"] or "")
            return conversation_media_consent.propose(claim, item, page, as_text)
        if not enabled("extraction"):
            raise Refused("文字提取已暂停。仍可在网页预览所选页。")
        return {"job": ("text", dict(item), page, _read(db, item)), "excerpt": request}
    # A location in an open-ended question is a material selector, not an
    # instruction to replace the question with a generic summary.
    from . import conversation_media_consent as consent
    locations = list(re.finditer(LOCATION, question, re.I))
    if len(locations) == 1 and consent.can_ask(claim):
        item, page = _choice(db, row, locations[0])
        if item["mime"] == xlsx.MIME:
            raise Refused(SHEET_ONLY)
        as_text = item["mime"] in TEXT_TYPES or not row["media_capability"]["images"]
        return consent.propose(claim, item, page, as_text, with_question=True)
    if RESERVED.search(question):
        return direct(
            "一次请选择一个文件的一页。可发“查看附件清单”或“提取第 2 个文件第 1 页”。",
            "clarify", "media_page_required", purpose="attachment",
        )
    return None


def _caption_offer(claim, question, files):
    """Only an unambiguous upload can propose a page without a second user turn."""
    from . import conversation_media_consent as consent

    if (claim.row["context"]["selected"] or not consent.can_ask(claim)
            or re.fullmatch(r"(?:上传|发送|接收)(?:共享)?(?:文件|附件|图片)?", question)):
        return
    locations = list(re.finditer(LOCATION, question, re.I))
    pages = re.findall(rf"第?({NUMBER})页", question)
    if len(locations) > 1 or len(pages) > 1:
        return
    candidates = [item for item, _ in files if not locations or _int(locations[0]["slot"]) == item["slot"]]
    if len(candidates) != 1:
        return
    item = candidates[0]
    page = _int(pages[0]) if pages else 1 if item["pages"] == 1 else 0
    if 1 <= page <= item["pages"]:
        as_text = item["mime"] in TEXT_TYPES or not claim.row["media_capability"]["images"]
        return consent.propose(claim, item, page, as_text, with_question=True)


def resolve(store, claim):
    from . import conversation_media_lookup

    row = claim.row
    question = _compact_question(claim.message)
    with store._connect() as db:
        db.execute("BEGIN")
        origin = db.execute("SELECT * FROM conversation_media_origins WHERE turn=?", (row["id"],)).fetchone()
        if not origin and not (
            LIST.fullmatch(question)
            or ALBUM_PICK.search(question)
            or THIS_PAGE.fullmatch(question)
            or MORE.fullmatch(question)
            or CONFIRM.fullmatch(question)
            or QUOTED_PAGE.fullmatch(question)
            or EXACT.fullmatch(question)
            or PICK.fullmatch(question)
            or conversation_media_lookup.reserved(claim, question)
            or RESERVED.search(question)
            or (row.get("tool_route") or {}).get("autonomy") and re.search(LOCATION, question, re.I)
        ):
            if (row.get("tool_route") or {}).get("autonomy") and control(db, row, claim.message):
                raise Refused.source_unavailable()
            return None
        if not enabled("files"):
            raise Refused("共享附件已暂停。")
        if claim.choice:
            return direct("请单独处理附件，暂不支持与助手调用合并。", "clarify", "media_skill_conflict", purpose="attachment")
        if origin:
            received = 0
            if origin["album"]:
                received, _ = _album_status(db, {**row, **origin}, row["endpoint"], before=row["ticket"])
            try:
                files = _upload(db, row, origin)
            except Refused as exc:
                if origin["album"]:
                    raise Refused(str(exc) + _album_note(received)) from None
                raise
        elif ALBUM_PICK.search(question):
            return {"listFiles": True, "albumPick": True}
    if origin:
        try:
            for item, raw in files:
                item["pages"] = _run(raw, item["mime"], 1, "inspect")["pages"]
        except Refused as exc:
            note = _album_note(received) if origin["album"] else ""
            return direct(
                str(exc) + " 本次附件均未保留。" + note,
                "decline", "media_rejected", purpose="attachment", upload=(files, False),
            )
        lines = [_label(f) for f, _ in files]
        if origin["album"]:
            lines.append(_album_note(received + len(files)) + "可查看附件清单核对原消息顺序。")
        location = f"第 {files[0][0]['slot']} 个文件第 1 页"
        if files[0][0]["mime"] == xlsx.MIME:
            kind = conversation_media_lookup.table_goals(claim, question)
            tables = conversation_media_lookup.tables
            if (kind and not row["context"]["selected"] and not tables._LOCATION.search(question)
                    and not tables._SHEET.search(question)):
                item, raw = files[0]
                first = dict(item, endpoint=row["endpoint"], host=row["host"], channel=row["channel"])
                try:
                    fields = _run(raw, xlsx.MIME, 1, "inventory")
                    return dict(conversation_media_lookup.candidate(first, 1, fields, kind, "inventory"),
                                upload=(files, True))
                except Refused as exc:
                    return dict(exc.decision("attachment"), upload=(files, False))
            lines.append("仅本会话原网页入口可用，保留 24 小时。" + SHEET_ONLY)
            lines.append(f"可说“按{location}的设备编号查询智慧照明 RTU 详情”或“按{location}的设备编码查询智慧照明告警”。")
        else:
            lines.append("仅本会话可用，保留 24 小时。尚未提取文字或发送给模型。")
            if any(item["mime"] in TEXT_TYPES for item, _ in files):
                lines.append(TEXT_ONLY)
            lines.append(f"可说“提取{location}”“核对{location}的数字”或“提取{location}的字段「金额」”。")
            if not origin["album"]:
                try:
                    offer = _caption_offer(claim, question, files)
                except Refused as exc:
                    lines.append(str(exc))
                else:
                    if offer:
                        offer["reply"] = "已收到\n" + "\n".join(lines[:len(files)]) + "\n" + offer["reply"]
                        return dict(offer, upload=(files, True))
        return direct(
            "已收到\n" + "\n".join(lines),
            "continue", "media_received", purpose="attachment", upload=(files, True),
        )
    # List/proposal/consent must be written together with the checked turn in
    # _prepare. Work that can take seconds runs without a SQLite writer.
    with store._connect() as db:
        db.execute("BEGIN")
        if LIST.fullmatch(question):
            return {"listFiles": True}
        result = _select(db, claim, question)
    if not result or "job" not in result:
        return result
    operation, item, page, raw = result.pop("job")
    extracted = _run(raw, item["mime"], page, operation)
    if "lookupKind" in result:
        return conversation_media_lookup.candidate(item, page, extracted, result["lookupKind"], operation)
    if "lookupConfirm" in result:
        return dict(result, extracted=extracted)
    if result.get("consent"):
        from . import conversation_media_consent

        return conversation_media_consent.material(claim, item, page, extracted, result)
    return _text_decision(item, page, extracted, result.get("excerpt"))


def apply(db, claim, decision):
    row = claim.row
    if "upload" in decision:
        _commit_upload(db, row, *decision.pop("upload"))
    if decision.pop("listFiles", False):
        note = "无法按相册位置确定文件，请选择会话文件编号。\n" if decision.pop("albumPick", False) else ""
        decision.update(direct(
            note + _list(db, row),
            "clarify" if note else "continue",
            "media_album_order" if note else "media_list",
            purpose="attachment",
        ))
    if "evidence" in decision:
        item, page, purpose, proof = decision.pop("evidence")
        current = _source(db, row, ref=item["id"], caption=purpose in ("lookup-offer", "proposal"))
        if current["sha"] != item["sha"] or _hash(_read(db, current)) != item["sha"]:
            raise Refused.source_unavailable()
        _link(db, row, current, page, purpose, proof)
        if purpose in ("local", "proposal"):
            decision.update(outcome="continue", reason="media_local" if purpose == "local" else "media_proposal")
        if purpose in ("local", "model"):
            # The original upload may already be outside the visible history.
            # This opaque reference is useful only with an authenticated recheck.
            source = {"id": item["id"], "number": item["slot"], "page": page, "expires": item["expires"]}
            source["coverage"] = proof["coverage"]
            if purpose == "local":
                source["method"] = proof["method"]
            else:
                source.update({k: proof["sent"][k] for k in ("model", "bytes", "format")})
            db.execute(
                "UPDATE conversation_turn_contexts SET usage=? WHERE turn=?",
                (json.dumps({"media": source}), row["id"]),
            )
    if "proposal" in decision or "consent" in decision:
        from . import conversation_media_consent

        conversation_media_consent.apply(db, claim, decision)


def describe(db, turn):
    if not enabled("files"):
        return []
    items = []
    for entry in db.execute(
        """SELECT r.id FROM conversation_media_refs r WHERE turn=? AND state='ready'
              AND expires>? ORDER BY ordinal""",
        (turn["id"], time.time()),
    ):
        try:
            item = _source(db, turn, ref=entry["id"])
        except Refused:
            continue
        value = {
            "id": item["id"],
            "number": item["slot"],
            "name": item["name"],
            "pages": item["pages"],
            "mime": item["mime"],
            "bytes": item["size"],
            "expires": item["expires"],
        }
        if item["album"]:
            count, position = _album_status(db, dict(item), item["endpoint"])
            value.update(album=item["album"][:12], order=item["platform_message"], part=item["ordinal"] + 1,
                         albumReceived=count, receivedPosition=position)
        items.append(value)
    return items


def _access(db, subject, routes, body):
    status = conv.cursor(db, subject)
    cid = status["active"]
    if (
        not cid
        or type(body.get("expectedRevision")) is not int
        or body["expectedRevision"] != status["revision"]
        or body.get("conversationId") != cid
        or not conv.available(db, cid, routes)
        or not isinstance(body.get("id"), str)
        or set(body) != {"action", "conversationId", "expectedRevision", "id", "page"}
    ):
        conv.changed()
    owner = db.execute(
        "SELECT subject,id AS conversation,epoch FROM conversations WHERE id=? AND subject=?", (cid, subject)
    ).fetchone()
    if not owner:
        conv.changed()
    item = _source(db, owner, ref=body["id"], removing=body["action"] == "mediaDelete")
    if type(body["page"]) is not int or not 1 <= body["page"] <= item["pages"]:
        raise Refused(ERRORS["page"], outcome="decline", reason="media_page_invalid")
    return item


def preview(store, account, body):
    def read():
        if not enabled("files"):
            raise Refused.source_unavailable()
        with store._connect() as db:
            db.execute("BEGIN")
            subject = account["user_subject"]
            if not db.execute(
                "SELECT 1 FROM workspace_accounts WHERE account_id=? AND user_subject=? AND state='active'",
                (account["account_id"], subject),
            ).fetchone():
                conv.changed()
            item = _access(db, subject, conv.endpoints(db, subject), body)
            if item["mime"] == xlsx.MIME:
                raise Refused(SHEET_ONLY)
            return dict(item), _read(db, item)

    item, raw = read()
    image = _run(raw, item["mime"], body["page"], "render")
    if read() != (item, raw):
        raise Refused.source_unavailable()
    return {"page": body["page"], "mime": "image/jpeg", "content": image["content"]}


def delete(db, subject, routes, body):
    item = _access(db, subject, routes, body)
    _revoke(db, item["id"])
    return {"removed": True}
