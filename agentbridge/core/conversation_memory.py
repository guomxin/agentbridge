"""Opt-in memory for one authenticated owner, with no free-text training or search.

Only closed values are accepted. A proposal is inert until confirmed in the
workspace. Recheck both the original conversation and the receiving audience on
every use, including indirect use via an answer, quote or summary.
"""

import json
import os
import re
import secrets
import time
import unicodedata
from pathlib import Path

from . import conversations as common
from .conversation_controls import enabled
from .conversation_quality import direct

# A field has one purpose and one controlled vocabulary across all three hosts.
FIELDS = {
    "length": ("对话详略", {"short": "简短", "standard": "适中", "detailed": "详细"}),
    "report": ("周报结构", {"first": "先写结论", "chronological": "按时间顺序", "points": "分点列出"}),
    "opinion": ("审批意见文风", {"short": "简短", "standard": "标准", "formal": "正式"}),
    "layout": ("审批意见格式", {"points": "分点", "paragraph": "段落"}),
    "checklist": ("审批核对提醒", {"time": "提醒核对时间", "normal": "常规提醒"}),
    "period": (
        "项目统计周期",
        {"week": "自然周", "month": "自然月", "quarter": "自然季度", "year": "自然年", "rolling": "滚动七天"},
    ),
    "weekday": ("项目例会日", {str(i): "周" + day for i, day in enumerate("一二三四五六日", 1)}),
    "delivery": ("项目交付日", {str(i): "周" + day for i, day in enumerate("一二三四五六日", 1)}),
    "unit": ("项目估算单位", {"hours": "人时", "days": "人日", "months": "人月"}),
}
PROJECT = {"period", "weekday", "unit", "delivery"}
OPINION = {"opinion", "layout", "checklist"}
CHANNELS = ("web", "telegram", "both")
DURATIONS = (1, 7, 30, 90, 180, 365)
REMEMBER = re.compile(
    r"^(?:请|帮我|请帮我|麻烦)?(?:长期|永久|一直)?(?:记住|记一下|记下来|保存为长期记忆|设为我的偏好)[，,:： ]*(.+)"
)
SKIP = re.compile(
    r"(?:请)?(?:本轮|本次|这一次|这次)?(?:请)?"
    r"(?:(?:禁止|严禁|不要|别|勿|请勿|不)(?:使用|参考|带入|读取|读|启用|采用|用)"
    r"|禁止|严禁|禁用|停用|暂停使用|跳过|忽略|屏蔽)"
    r"(?:我的|个人|长期|任何|已有|历史|以前的|过去的|项目|默认|已?保存的|已?确认的)*"
    r"(?:记忆|偏好)"
)
NO_WRITE = re.compile(
    r"(?:不要|不必|不|不用|禁止|别)(?:再|长期|永久)?(?:记住|保存|记录|记下来|记忆|新增记忆)"
)
STATUS = re.compile(
    r"(?:请)?(?:查看|管理|显示|检查|打开|暂停|关闭|删除|清空|开启)?(?:我的)?(?:长期)?记忆(?:与偏好|状态|设置)?[。！!？?]?"
)
SAFE_NAME = re.compile(r"[\w\u3400-\u9fff ·-]{1,32}")


def skip_requested(text):
    return bool(SKIP.search(re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))))


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS conversation_memory_settings(
          subject TEXT PRIMARY KEY, revision INTEGER NOT NULL, reading INTEGER NOT NULL,
          writing INTEGER NOT NULL, stamp TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS conversation_memory_projects(
          id TEXT PRIMARY KEY, subject TEXT NOT NULL, label TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS conversation_memory_links(
          conversation TEXT PRIMARY KEY, subject TEXT NOT NULL, project TEXT NOT NULL, epoch INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS conversation_project_scopes(
          conversation TEXT PRIMARY KEY, revision INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS conversation_memory_items(
          id TEXT PRIMARY KEY, subject TEXT NOT NULL, field TEXT NOT NULL, value TEXT,
          scope TEXT NOT NULL, target TEXT NOT NULL, audience TEXT NOT NULL, expires REAL NOT NULL,
          state TEXT NOT NULL, revision INTEGER NOT NULL, source TEXT, checksum TEXT, changed REAL NOT NULL);
        CREATE INDEX IF NOT EXISTS conversation_memory_owner
          ON conversation_memory_items(subject,state,scope,target);
        CREATE TABLE IF NOT EXISTS conversation_memory_sources(
          turn TEXT NOT NULL, item TEXT NOT NULL, revision INTEGER NOT NULL, PRIMARY KEY(turn,item));
        CREATE TABLE IF NOT EXISTS conversation_memory_events(
          subject TEXT NOT NULL, request TEXT NOT NULL, digest TEXT NOT NULL, revision INTEGER NOT NULL,
          action TEXT NOT NULL, changed REAL NOT NULL, PRIMARY KEY(subject,request));
    """)


def _fence(db, subject):
    # A database-only backup must never undo a subsequent revocation. Keep
    # only an opaque generation outside the SQLite file. A lost file, failed
    # commit or a backup from another machine disables reads until owner reset.
    name = db.execute("PRAGMA database_list").fetchone()[2]
    if not name:
        return None
    return Path(name).with_suffix(".memory-epochs") / common.digest("memory-v1", subject)


def _matches(path, stamp):
    try:
        return (
            not path.parent.is_symlink()
            and not path.is_symlink()
            and path.is_file()
            and path.stat().st_size == 32
            and path.read_bytes() == stamp.encode()
        )
    except OSError:
        return False


def settings(db, subject):
    row = db.execute("SELECT * FROM conversation_memory_settings WHERE subject=?", (subject,)).fetchone()
    if not row:
        return {"revision": 0, "reading": False, "writing": False, "blocked": False}
    fence = _fence(db, subject)
    valid = not fence or (not os.path.lexists(fence.with_suffix(".hold")) and _matches(fence, row["stamp"]))
    return {
        "revision": row["revision"],
        "reading": valid and bool(row["reading"]),
        "writing": valid and bool(row["writing"]),
        "blocked": not valid,
    }


def _advance(db, subject, status, action, request, digest):
    revision = status["revision"] + 1
    stamp = secrets.token_hex(16)
    db.execute(
        """INSERT INTO conversation_memory_settings VALUES(?,?,?,?,?)
            ON CONFLICT(subject) DO UPDATE SET revision=excluded.revision,reading=excluded.reading,
            writing=excluded.writing,stamp=excluded.stamp""",
        (subject, revision, int(status["reading"]), int(status["writing"]), stamp),
    )
    db.execute(
        "INSERT INTO conversation_memory_events VALUES(?,?,?,?,?,?)",
        (subject, request, digest, revision, action, time.time()),
    )
    if status["blocked"] and action != "reset":
        # Owner deletion narrows access. It cannot validate other settings.
        return
    fence = _fence(db, subject)
    if fence:
        fence.parent.mkdir(mode=0o700, exist_ok=True)
        if fence.parent.is_symlink():
            raise PermissionError("Memory generation directory unavailable")
        tmp = fence.with_name(secrets.token_hex(16))
        try:
            with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
                stream.write(stamp.encode())
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, fence)
            if action == "reset":
                fence.with_suffix(".hold").unlink(missing_ok=True)
            fd = os.open(fence.parent, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            tmp.unlink(missing_ok=True)


def project(db, subject, cid):
    row = db.execute(
        """SELECT p.id FROM conversation_memory_projects p
                     JOIN conversation_memory_links l ON l.project=p.id AND l.subject=p.subject
                     JOIN conversations c ON c.id=l.conversation AND c.subject=p.subject AND c.epoch=l.epoch
                     WHERE p.subject=? AND l.conversation=?""",
        (subject, cid),
    ).fetchone()
    return row[0] if row else None


def _catalog(db, subject):
    # Owner-local names may disambiguate a reference but never establish a
    # binding. Keep only a digest of this bounded index in the turn snapshot.
    from . import conversation_facts as facts

    return {
        pid: facts.normalize(name.removesuffix("项目"))
        for pid, name in db.execute(
            "SELECT id,label FROM conversation_memory_projects WHERE subject=? ORDER BY id", (subject,)
        )
    }


def scope_revision(db, cid):
    revision = db.execute("SELECT revision FROM conversation_project_scopes WHERE conversation=?", (cid,)).fetchone()
    return revision[0] if revision else 0


def capture_project(db, subject, cid):
    pid = project(db, subject, cid)
    aliases = _catalog(db, subject)
    return {
        "project": pid,
        "projectState": "bound" if pid else "unbound",
        "projectRevision": scope_revision(db, cid),
        "projectNamesVersion": common.digest(aliases) if aliases else None,
        **({"projectAlias": common.digest(aliases[pid])} if pid else {}),
    }


def _changed_project(db, cid):
    db.execute(
        """INSERT INTO conversation_project_scopes(conversation,revision) VALUES(?,1)
           ON CONFLICT(conversation) DO UPDATE SET revision=revision+1""",
        (cid,),
    )


def bound_label(db, subject, pid):
    if not pid:
        return None
    match = db.execute(
        "SELECT label FROM conversation_memory_projects WHERE subject=? AND id=?", (subject, pid)
    ).fetchone()
    return match[0].removesuffix("项目").strip() if match else None


def _revoke(db, subject, where, params):
    db.execute(
        f"""UPDATE conversation_memory_items SET state='revoked',value=NULL,checksum=NULL,
               source=NULL,target='',revision=revision+1,changed=? WHERE subject=?
               AND state!='revoked' AND ({where})""",
        (time.time(), subject, *params),
    )


def erase(db, cid):
    subject = db.execute("SELECT subject FROM conversations WHERE id=?", (cid,)).fetchone()[0]
    args = (cid, cid)
    where = """(scope='conversation' AND target=?) OR source IN
             (SELECT id FROM conversation_turns WHERE conversation=?)"""
    previous = db.total_changes
    _revoke(db, subject, where, args)
    db.execute("DELETE FROM conversation_memory_links WHERE conversation=?", (cid,))
    db.execute("DELETE FROM conversation_project_scopes WHERE conversation=?", (cid,))
    if db.total_changes != previous:
        state = settings(db, subject)
        if not state["blocked"]:
            _advance(db, subject, state, "clear", secrets.token_hex(16), common.digest("clear", cid))
    db.execute(
        """DELETE FROM conversation_memory_sources WHERE turn IN
                  (SELECT id FROM conversation_turns WHERE conversation=?)""",
        (cid,),
    )


def _origin(db, item, cache):
    if not item["source"]:
        return True
    key = ("origin", item["source"])
    if key not in cache:
        row = db.execute(
            """SELECT t.* FROM conversation_turns t JOIN conversations c
                  ON t.conversation=c.id AND t.subject=c.subject AND t.epoch=c.epoch
                  WHERE t.id=? AND t.subject=? AND t.state='answered'""",
            (item["source"], item["subject"]),
        ).fetchone()
        if row:
            routes = common.endpoints(db, item["subject"])
            if not common.available(db, row["conversation"], routes):
                row = None
        cache[key] = row
    row = cache[key]
    return bool(
        row
        and item["checksum"] == common.digest(row["input_hash"], row["prompt"])
        and (
            item["scope"] != "project" or project(db, item["subject"], row["conversation"]) == item["target"]
        )
    )


def _available(db, subject, cid, channel, cache):
    key = ("memory", subject, cid, channel)
    if key in cache:
        return cache[key]
    available = {}
    cache[key] = available
    if not enabled("memory-read") or not settings(db, subject)["reading"]:
        return available
    pid = project(db, subject, cid)
    for item in db.execute(
        """SELECT * FROM conversation_memory_items WHERE subject=? AND state='active'
           AND audience IN ('both',?) AND expires>? AND (scope='account' OR
           (scope='conversation' AND target=?) OR (scope='project' AND target=?))""",
        (subject, channel, time.time(), cid, pid),
    ):
        if item["field"] in FIELDS and item["value"] in FIELDS[item["field"]][1] and _origin(db, item, cache):
            available[item["id"]] = item
    return available


def intake(db, row):
    return {
        key: item["revision"]
        for key, item in _available(db, row["subject"], row["conversation"], row["channel"], {}).items()
    }


def _allowed(db, row, cache):
    if cache.get("skipMemory"):
        return {}
    available = _available(
        db, row["subject"], row["conversation"], cache.get("audience", row["channel"]), cache
    )
    frozen = cache.get("memoryVersions")
    if frozen is None:
        return available
    return {key: item for key, item in available.items() if frozen.get(key) == item["revision"]}


def valid(db, row, cache):
    for key, revision in db.execute(
        "SELECT item,revision FROM conversation_memory_sources WHERE turn=?", (row["id"],)
    ):
        item = _allowed(db, row, cache).get(key)
        if not item or item["revision"] != revision:
            return False
    return True


def inherit(db, turn, source):
    db.execute(
        """INSERT OR IGNORE INTO conversation_memory_sources
                  SELECT ?,item,revision FROM conversation_memory_sources WHERE turn=?""",
        (turn, source),
    )


def scope(row):
    options = row.get("context", {}).get("options", {})
    return {
        "skipMemory": options.get("skipMemory", False),
        "memoryVersions": options.get("memory", {}),
        "audience": row["channel"],
    }


def select(db, row, fields, cache):
    priority = {"account": 0, "project": 1, "conversation": 2}
    chosen = {}
    for item in _allowed(db, row, cache).values():
        key = item["field"]
        if key in fields and (key not in chosen or priority[item["scope"]] > priority[chosen[key]["scope"]]):
            chosen[key] = item
    return chosen


def record(db, turn, items):
    db.executemany(
        "INSERT OR IGNORE INTO conversation_memory_sources VALUES(?,?,?)",
        [(turn, m["id"], m["revision"]) for m in items],
    )


def projection(db, claim, cache, *, writing=None):
    """Writing assistants may use output preferences, never project facts or approval settings."""
    from . import conversation_facts as facts

    text = claim.message
    fields = set()
    if not re.search(
        "简短|详细|精简|简洁|缩短|详尽|短一点|不要展开|简要|篇幅|字数|[0-9一二三四五六七八九十百千]字", text
    ):
        fields.add("length")
    report = re.search("周报|周小结|周总结|汇报", text) or (writing and "周报" in writing.get("name", ""))
    if report and not re.search(
        "先写|分点|分条|按时间|按日期|按天|结论先行|保留原格式|[0-9一二三四五六七八九十]点", text
    ):
        fields.add("report")
    if not writing:
        pid = (claim.row.get("context") or {}).get("options", {}).get("project")
        label = bound_label(db, claim.row["subject"], pid)
        requested = facts.fields(facts.normalize(text), label)
        if requested:
            fields.update(PROJECT.intersection(requested))
        elif report:
            fields.add("period")
        elif re.search("项目(?:约定|背景|记忆|设置)|项目的(?:约定|背景)|所有约定", text):
            fields.update(PROJECT)
    selected = select(db, claim.row, fields, cache)
    return [selected[k] for k in sorted(selected)]


def project_label(db, items):
    # These are already scoped to the current owner, attached project and audience.
    for item in items:
        if item["scope"] == "project":
            return bound_label(db, item["subject"], item["target"])
    return None


def notes(items, *, writing=False):
    lines = [
        "本人确认的格式偏好，仅在符合本轮要求和助手规则时使用，不改变原文事实或权限。"
        if writing
        else "本人确认的偏好和项目背景，仅供参考。本轮明确要求优先，不可改变业务条件或授权。"
    ]
    lines.extend(FIELDS[m["field"]][0] + " · " + FIELDS[m["field"]][1][m["value"]] for m in items)
    return "\n".join(lines)


def _put(
    db,
    subject,
    field,
    value,
    kind,
    target,
    audience,
    days,
    *,
    source=None,
    checksum=None,
    state="active",
    key=None,
):
    if (
        not isinstance(field, str)
        or field not in FIELDS
        or not isinstance(value, str)
        or value not in FIELDS[field][1]
        or (field in PROJECT and kind != "project")
        or audience not in CHANNELS
        or type(days) is not int
        or days not in DURATIONS
    ):
        raise ValueError("请选择允许的用途、范围和有效期。")
    old = db.execute(
        """SELECT * FROM conversation_memory_items WHERE subject=? AND field=? AND scope=?
                      AND target=? AND state IN ('active','paused')""",
        (subject, field, kind, target),
    ).fetchone()
    if old and state == "active" and old["id"] != key:
        if not key:
            raise ValueError("已有同用途的设置，请编辑原条目。")
        # Confirming a conflicting proposal replaces exactly the displayed value.
        _revoke(db, subject, "id=?", (old["id"],))
    deadline = time.time() + days * 86400
    item = key or secrets.token_hex(12)
    if key:
        db.execute(
            """UPDATE conversation_memory_items SET value=?,audience=?,expires=?,state=?,
                     revision=revision+1,changed=? WHERE subject=? AND id=?""",
            (value, audience, deadline, state, time.time(), subject, key),
        )
    else:
        if (
            db.execute(
                "SELECT count(*) FROM conversation_memory_items WHERE subject=? AND state!='revoked'",
                (subject,),
            ).fetchone()[0]
            >= 128
        ):
            raise ValueError("请先删除不再使用的设置。")
        db.execute(
            "INSERT INTO conversation_memory_items VALUES(?,?,?,?,?,?,?,?,?,1,?,?,?)",
            (
                item,
                subject,
                field,
                value,
                kind,
                target,
                audience,
                deadline,
                state,
                source,
                checksum,
                time.time(),
            ),
        )
    return item


def _parse(text):
    text = re.sub(r"^(?:以后|今后|我的|请|这个项目|本项目|项目|在本项目中|当前项目)+", "", text)
    for pattern, key, extra in (
        (
            r"(?:统计周期|统计口径|周期|数据|按|采用|使用|统计|为|是)*?(自然[周月年]|自然季度|滚动七天)(?:为周期|进行|统计|计算|汇总|为准|口径)*",
            "period",
            {},
        ),
        (
            r"(?:周报|写周报|汇报)(?:要|请|采用|时|默认|使用|按)*(先写结论|结论先行|按时间顺序|分点列出)",
            "report",
            {"结论先行": "first"},
        ),
        (
            r"(?:审批意见|拟写审批意见)(?:偏好|默认|偏|要|写得|请|用|使用)*(简短|简洁|标准|正式)(?:一点|些|版)?",
            "opinion",
            {"简洁": "short"},
        ),
        (r"(?:回复|回答)(?:偏|要|请|用|写得)*(简短|适中|详细)(?:一点|些)?", "length", {}),
        (r"(?:每|在|定于|定在|每周)*(周[一二三四五六日])(?:开)?例会", "weekday", {}),
        (r"(?:每|在|定于|定在)*(周[一二三四五六日])交付", "delivery", {}),
        (r"(?:估算单位|估算|采用|使用|按|是|为)*(人时|人日|人月)(?:估算)?", "unit", {}),
    ):
        match = re.fullmatch(pattern, text)
        if match:
            return key, {**{v: k for k, v in FIELDS[key][1].items()}, **extra}[match[1]]
    return None


# Queries about a saved setting need an exact answer, even when this audience
# has no eligible value. Never let conversation text supply a missing default.
_FIELD_LABELS = {label: key for key, (label, _) in FIELDS.items()}
_FIELD_LABELS.update({"回复详略": "length", "回复长度": "length", "项目统计口径": "period"})
_SETTING_QUESTION = re.compile(
    r"(?:请|请帮我|帮我)?(?P<verb>告诉我|查看|查询|查一下|说出|显示|核对|给出)?"
    r"(?P<scope>(?:我(?:已|曾经)?(?:设置|确认|保存|记录)的|我的|当前|本轮|现在|已确认的|已保存的|(?<![不未没别勿])保存的)?)"
    r"(?P<field>" + "|".join(map(re.escape, _FIELD_LABELS)) + r")"
    r"(?P<kind>设置|偏好|选项|记忆)?(?:是(?:什么|哪个|哪一项|怎样的|多少)|怎么设置的|是什么设置|呢)?"
)
_SETTING_SOURCE = re.compile(
    r"(?:请)?(?:只|仅)?(?:按|依|依照|依据|根据|按照)(?:本次|这次|本轮|当前|我的)?"
    r"(?:提供的|保存的|给出的)?(?:已确认的?)?(?:项目记忆|长期记忆|个人偏好|设置|偏好|记忆)"
    r"(?:中的|里的|的|回答|说明|给出|说出)?"
)
_SETTING_FORMAT = re.compile(
    r"(?:请)?(?:只|仅)?(?:回答|说出|给出|回复|列出|告诉我)(?:给出的|已保存的)?(?:偏好|设置)?(?:选项|内容|值)?"
)
_SETTING_EMPTY = re.compile(
    r"(?:若|如|如果)?(?:没有|未提供|未设置|未给出)(?:就|则)?(?:只|仅)?(?:说|回答|回复|答)[“\"「]?未设置[”\"」]?"
)


def _setting_query(db, row, text):
    # Only accept a single named field and an optional output instruction.
    # A report, draft, quote or an ordinary question about the project still
    # needs its original context, not a status lookup.
    context = row.get("context") or {}
    # A different audience can legitimately hide the preceding turn. A
    # setting lookup uses no previous message, even in that case.
    if len(text) > 180 or context.get("selection") in ("reply", "unavailable"):
        return None
    parts = [s for s in re.split(r"[,。?!；;、]+", re.sub(r"\s+", "", text)) if s]
    if parts and SKIP.fullmatch(parts[0]):
        parts.pop(0)
    if not parts:
        return None
    first = parts.pop(0)
    source = _SETTING_SOURCE.match(first)
    if source:
        first = first[source.end() :]
    from . import conversation_facts as facts

    first, matching = facts.stored_field(first, context.get("options", {}).get("projectAlias"), bool(source))
    question = _SETTING_QUESTION.fullmatch(first)
    if not question:
        return None
    if not (
        source
        or question["kind"]
        or question["scope"].endswith("的")
        or question["verb"] in ("查看", "查询", "查一下")
    ):
        return None
    if parts and _SETTING_FORMAT.fullmatch(parts[0]):
        parts.pop(0)
    missing_only = bool(parts and _SETTING_EMPTY.fullmatch(parts[0]))
    if parts and not (len(parts) == 1 and missing_only):
        return None

    field = _FIELD_LABELS[question["field"]]
    label, values = FIELDS[field]
    cache = scope(row)
    if field in PROJECT:
        options = context.get("options", {})
        matching = matching and all(
            options.get(k) == v for k, v in capture_project(db, row["subject"], row["conversation"]).items()
        )
    item = select(db, row, {field}, cache).get(field) if matching else None
    usage = {}
    if cache.get("skipMemory"):
        usage["memorySkipped"] = True
    if item:
        record(db, row["id"], [item])
        usage["memoryFields"] = [label]
    if usage:
        db.execute(
            "UPDATE conversation_turn_contexts SET usage=? WHERE turn=?", (json.dumps(usage), row["id"])
        )
    if not item:
        return "未设置" if missing_only else label + " · 未设置或本轮不可用。"
    return label + " · " + values[item["value"]]


def explicit_command(message):
    """Only a standalone owner command may create a pending memory proposal.

    V2 hosts can query authorized settings on demand. A reference to a project
    or one of its saved fields must not consume an unrelated business request.
    """
    text = unicodedata.normalize("NFKC", message).strip()
    if STATUS.fullmatch(text) or SKIP.fullmatch(re.sub(r"\s+", "", text.rstrip("。！!"))):
        return True
    if match := REMEMBER.fullmatch(text):
        value = match.group(1)
    elif text.startswith(("以后周报", "以后审批意见", "今后审批意见", "以后回复", "以后回答")):
        value = text
    else:
        return False
    from .conversation_intent import _SPLIT
    return sum(bool(part.strip()) for part in _SPLIT.split(value)) == 1


def command(db, claim):
    from . import conversation_facts as facts

    row = claim.row
    message = unicodedata.normalize("NFKC", claim.message).strip()
    subject = row["subject"]
    if "项目" in message and row["context"]["options"].get("projectNamesVersion"):
        aliases = _catalog(db, subject)
        attached = aliases.get(row["context"]["options"].get("project"))
        if facts.ambiguous_name(message, attached, aliases):
            return direct(
                "项目名称有歧义，请在网页明确选择项目后重试。", "clarify", "project_name", purpose="memory"
            )
    if STATUS.fullmatch(message):
        status = settings(db, subject)
        status["reading"] &= enabled("memory-read")
        status["writing"] &= enabled("memory-write")
        if status["blocked"]:
            return direct(
                "记忆版本未能核实，已停用。请在网页「记忆与偏好」检查。",
                "decline",
                "memory_unverified",
                purpose="memory",
            )
        return direct(
            "长期记忆 · 读取"
            + ("已开启" if status["reading"] else "已暂停")
            + " · 新增"
            + ("已开启" if status["writing"] else "已暂停")
            + "。请在网页「记忆与偏好」查看、修改或删除，聊天不会代为更改开关。",
            "continue",
            "memory_status",
            purpose="memory",
        )
    if len(message) < 120 and SKIP.fullmatch(re.sub(r"\s+", "", message.rstrip("。！!"))):
        return direct("本轮已跳过记忆。请在问题前加上「本轮不用记忆」，或到网页「记忆与偏好」暂停后续读取。", "continue", "memory_skipped", purpose="memory")
    answer = _setting_query(db, row, message)
    if answer:
        return direct(answer, "continue", "memory_setting", purpose="memory")
    if facts.archive_question(message):
        return direct(
            "请明确要核对的项目和一项已保存的设置，或在网页「记忆与偏好」查看。",
            "clarify", "memory_choice", purpose="memory",
        )
    if NO_WRITE.search(message):
        return None
    match = REMEMBER.fullmatch(message)
    by_default = message.startswith(("以后周报", "以后审批意见", "今后审批意见", "以后回复", "以后回答"))
    if not match and not by_default:
        return None
    if len(message) > 120:
        return direct("未保存。请在网页选择一条简短、明确的偏好或项目口径。", "clarify", "memory_choice", purpose="memory")
    normalized = re.sub(r"[\s，,、。!！:：]+", "", match[1] if match else message)
    candidate = _parse(normalized) if len(normalized) <= 48 else None
    if not candidate:
        return direct(
            "未保存。仅支持指定的表达偏好和项目口径，不记忆个人材料、执行指令或审批决定。复杂背景可在当前会话说明或引用原稿。",
            "decline", "memory_unsupported", purpose="memory",
        )
    return propose(db, row, claim.message, *candidate)


def propose(db, row, message, field, value):
    subject = row["subject"]
    if field not in FIELDS or value not in FIELDS[field][1]:
        raise ValueError
    status = settings(db, subject)
    if (
        not enabled("memory-write")
        or not status["writing"]
        or not row["context"]["options"].get("mayPropose")
    ):
        return direct(
            "没有新增记忆。请先在网页共享会话的「记忆与偏好」允许新增，保存前需要本人确认。",
            "decline", "memory_write_disabled", purpose="memory",
        )
    kind = "project" if field in PROJECT else "account"
    target = project(db, subject, row["conversation"]) if kind == "project" else ""
    if kind == "project" and (
        not target
        or any(
            row["context"]["options"].get(k) != v
            for k, v in capture_project(db, subject, row["conversation"]).items()
        )
    ):
        return direct("请先在网页「记忆与偏好」为本会话选择项目，再提出项目记忆。", "reselect", "memory_project", purpose="memory")
    old = db.execute(
        """SELECT id,state FROM conversation_memory_items WHERE subject=? AND field=? AND scope=?
                  AND target=? AND state IN ('active','proposed') AND value=? AND expires>?
                  AND audience IN ('both',?)""",
        (subject, field, kind, target, value, time.time(), row["channel"]),
    ).fetchone()
    if old:
        return direct("已有同样的记忆或待确认建议。请在网页「记忆与偏好」核对。", "continue", "memory_existing", purpose="memory")
    _put(
        db,
        subject,
        field,
        value,
        kind,
        target,
        "both",
        7,
        state="proposed",
        source=row["id"],
        checksum=common.digest(row["input_hash"], message),
    )
    _advance(db, subject, status, "propose", row["id"], common.digest("propose", row["id"]))
    return direct("已生成一条待确认建议。请在网页「记忆与偏好」核对使用范围和有效期。确认前不会用于回答。", "continue", "memory_proposed", purpose="memory")


def describe(db, subject, cid, *, service=None):
    status = settings(db, subject)
    suspended = [
        label for key, label in (("memory-read", "读取"), ("memory-write", "新增与修改")) if not enabled(key)
    ]
    if suspended:
        status["suspended"] = suspended
    if status["blocked"]:
        blocked = [
            {"id": item["id"], "label": FIELDS[item["field"]][0], "revision": item["revision"]}
            for item in db.execute(
                """SELECT id,field,revision FROM conversation_memory_items
                   WHERE subject=? AND state!='revoked'""",
                (subject,),
            )
            if item["field"] in FIELDS
        ]
        return {**status, "items": [], "projects": [], "blockedItems": blocked}
    projects = [
        dict(r)
        for r in db.execute(
            "SELECT id,label FROM conversation_memory_projects WHERE subject=? ORDER BY rowid", (subject,)
        )
    ]
    from . import conversation_heads as heads
    from .conversation_directory import display_title
    title_cache = {"audience": "web"}
    routes = common.endpoints(db, subject)
    conversations = {
        row["id"]: display_title(db, service, row, title_cache)
        for row in db.execute("""SELECT c.*,d.source FROM conversations c JOIN conversation_directory d
                                 ON c.id=d.conversation WHERE c.subject=?""", (subject,))
        if heads.access(db, row["id"], routes)
    }
    items = []
    cache = {}
    for item in db.execute(
        """SELECT * FROM conversation_memory_items WHERE subject=? AND state!='revoked'
                      ORDER BY changed DESC""",
        (subject,),
    ):
        field = item["field"]
        state = "expired" if item["expires"] <= time.time() else item["state"]
        if state == "expired" and item["state"] == "proposed":
            state = "expiredProposal"
        if not _origin(db, item, cache):
            items.append({"id": item["id"], "state": "unavailable"})
            continue
        source = cache.get(("origin", item["source"]))
        origin = {"type": "manual"}
        if source:
            origin = {
                "type": "proposal",
                "title": conversations.get(source["conversation"], "新对话"),
                "seq": 2 * source["ticket"] - 1,
                "excerpt": source["prompt"][:120],
            }
        items.append(
            {
                "id": item["id"],
                "field": field,
                "value": item["value"],
                "scope": item["scope"],
                "target": item["target"],
                "audience": item["audience"],
                "expires": int(item["expires"]),
                "origin": origin,
                "state": state,
                "revision": item["revision"],
            }
        )
    return {
        **status,
        "items": items,
        "projects": projects,
        "currentProject": project(db, subject, cid),
        "conversationId": cid,
        "conversations": conversations,
        "fields": {
            k: {"label": v[0], "choices": v[1], "project": k in PROJECT, "card": k in OPINION}
            for k, v in FIELDS.items()
        },
        "days": list(DURATIONS),
    }


def _unlink(db, subject, cid):
    current = project(db, subject, cid)
    if current:
        _revoke(
            db,
            subject,
            "scope='project' AND source IN (SELECT id FROM conversation_turns WHERE conversation=?)",
            (cid,),
        )
        db.execute("DELETE FROM conversation_memory_links WHERE subject=? AND conversation=?", (subject, cid))
        _changed_project(db, cid)


def _change(db, subject, cid, status, action, data):
    def require(keys):
        if set(data) != set(keys):
            raise ValueError("请检查记忆设置。")

    if action == "reset":
        require([])
        for link in db.execute(
            "SELECT conversation FROM conversation_memory_links WHERE subject=?", (subject,)
        ):
            _changed_project(db, link[0])
        _revoke(db, subject, "1", ())
        for table in ("conversation_memory_projects", "conversation_memory_links"):
            db.execute(f"DELETE FROM {table} WHERE subject=?", (subject,))
        status.update(reading=False, writing=False)
        return
    if status["blocked"] and action != "delete":
        common.changed()
    if action == "settings":
        require(["reading", "writing"])
        if (data["reading"] and not status["reading"] and not enabled("memory-read")) or (
            data["writing"] and not status["writing"] and not enabled("memory-write")
        ):
            raise ValueError("此记忆功能暂时停用，请稍后再试。")
        if any(type(value) is not bool for value in data.values()):
            common.changed()
        status.update(data)
        return
    if action not in ("delete", "pause", "detach", "deleteProject") and (
        not enabled("memory-write") or not status["writing"]
    ):
        raise ValueError("新增与修改已暂停。")
    pid = project(db, subject, cid)
    if action == "createProject":
        require(["label"])
        name = data["label"]
        if (
            not cid
            or not isinstance(name, str)
            or not SAFE_NAME.fullmatch(name.strip())
            or re.search(r"密码|密钥|授权|验证码|[0-9]{7,}|token|cookie|secret", name, re.IGNORECASE)
            or db.execute(
                "SELECT count(*) FROM conversation_memory_projects WHERE subject=?", (subject,)
            ).fetchone()[0]
            >= 48
        ):
            raise ValueError("请使用不含个人材料的简短项目名称。")
        uid = secrets.token_hex(10)
        db.execute("INSERT INTO conversation_memory_projects VALUES(?,?,?)", (uid, subject, name.strip()))
        _change(db, subject, cid, status, "attach", {"id": uid})
        return
    if action == "detach":
        require([])
        _unlink(db, subject, cid)
        return
    if action in ("attach", "deleteProject"):
        require(["id"])
        uid = data["id"]
        if (
            not isinstance(uid, str)
            or not db.execute(
                "SELECT 1 FROM conversation_memory_projects WHERE subject=? AND id=?", (subject, uid)
            ).fetchone()
        ):
            common.changed()
        if action == "deleteProject":
            for link in db.execute(
                "SELECT conversation FROM conversation_memory_links WHERE subject=? AND project=?",
                (subject, uid),
            ):
                _changed_project(db, link[0])
            _revoke(db, subject, "scope='project' AND target=?", (uid,))
            db.execute("DELETE FROM conversation_memory_links WHERE subject=? AND project=?", (subject, uid))
            db.execute("DELETE FROM conversation_memory_projects WHERE subject=? AND id=?", (subject, uid))
            return
        if not cid:
            common.changed()
        if pid != uid:
            _unlink(db, subject, cid)
            if not pid:
                _changed_project(db, cid)
            db.execute(
                """INSERT INTO conversation_memory_links SELECT id,subject,?,epoch FROM conversations
              WHERE subject=? AND id=?""",
                (uid, subject, cid),
            )
        return
    if action == "save":
        require(["field", "value", "scope", "audience", "days"])
        kind = data["scope"]
        if kind not in ("account", "conversation", "project"):
            common.changed()
        target = {"account": "", "conversation": cid, "project": pid}[kind]
        if target is None:
            raise ValueError("请先选择会话和项目。")
        _put(db, subject, data["field"], data["value"], kind, target, data["audience"], data["days"])
        return
    if action not in ("delete", "pause", "confirm", "edit", "repropose"):
        raise ValueError("未知操作。")
    require(["id"] if action in ("delete", "pause", "repropose") else ["id", "value", "audience", "days"])
    if not isinstance(data["id"], str):
        common.changed()
    item = db.execute(
        """SELECT * FROM conversation_memory_items WHERE subject=? AND id=? AND state!='revoked'""",
        (subject, data["id"]),
    ).fetchone()
    if not item:
        common.changed()
    if action == "delete":
        _revoke(db, subject, "id=?", (item["id"],))
    elif action == "pause":
        if item["state"] != "active":
            common.changed()
        db.execute(
            "UPDATE conversation_memory_items SET state='paused',revision=revision+1,changed=? WHERE id=?",
            (time.time(), item["id"]),
        )
    else:
        if not _origin(db, item, {}):
            common.changed()
        if action == "repropose":
            if item["state"] != "proposed" or item["expires"] > time.time():
                common.changed()
            _revoke(db, subject, "id=?", (item["id"],))
            _put(
                db,
                subject,
                item["field"],
                item["value"],
                item["scope"],
                item["target"],
                "both",
                7,
                source=item["source"],
                checksum=item["checksum"],
                state="proposed",
            )
            return
        if action == "confirm":
            if (
                item["state"] != "proposed"
                or data["value"] != item["value"]
                or item["expires"] <= time.time()
            ):
                common.changed()
        elif item["state"] == "proposed":
            common.changed()
        _put(
            db,
            subject,
            item["field"],
            data["value"],
            item["scope"],
            item["target"],
            data["audience"],
            data["days"],
            key=item["id"],
        )


def manage(db, subject, routes, body, *, service=None):
    pointer = common.cursor(db, subject)
    cid = pointer["active"]
    if (
        type(body.get("expectedRevision")) is not int
        or body["expectedRevision"] != pointer["revision"]
        or body.get("conversationId") != cid
        or (
            cid
            and not common.available(db, cid, routes)
            and body.get("operation") in ("createProject", "attach", "save", "confirm", "edit", "repropose")
        )
    ):
        common.changed()
    action = body.get("operation")
    expected = {"action", "expectedRevision", "conversationId", "operation"}
    if action == "list" and set(body) == expected:
        return describe(db, subject, cid, service=service)
    if set(body) != expected | {"memoryRevision", "requestId", "data"}:
        common.changed()
    request = body["requestId"]
    if (
        not isinstance(request, str)
        or not re.fullmatch("[a-zA-Z0-9-]{16,64}", request)
        or not isinstance(body["data"], dict)
        or not isinstance(action, str)
    ):
        common.changed()
    status = settings(db, subject)
    digest = common.digest(json.dumps(body, sort_keys=True, ensure_ascii=False))
    old = db.execute(
        "SELECT digest FROM conversation_memory_events WHERE subject=? AND request=?", (subject, request)
    ).fetchone()
    if old:
        if old[0] != digest:
            common.changed()
        return describe(db, subject, cid, service=service)
    if type(body["memoryRevision"]) is not int or body["memoryRevision"] != status["revision"]:
        common.changed()
    _change(db, subject, cid, status, action, body["data"])
    _advance(db, subject, status, action, request, digest)
    return describe(db, subject, cid, service=service)
