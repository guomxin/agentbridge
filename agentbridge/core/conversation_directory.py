"""Owner-only desktop protocol. All writes share the authenticated workspace transaction."""

import re
import json
import time
import unicodedata
from datetime import datetime
from zoneinfo import ZoneInfo

from . import conversations as conv, conversation_heads as heads
from .commit_notifications import mark_transaction_change
from .conversation_controls import enabled
from .chat_mirror import public_mirror_text


def initialize(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS conversation_directory(
        conversation TEXT PRIMARY KEY, source TEXT NOT NULL DEFAULT 'manual',
        title_revision INTEGER NOT NULL DEFAULT 0, revision INTEGER NOT NULL DEFAULT 0,
        pinned INTEGER NOT NULL DEFAULT 0, archived INTEGER NOT NULL DEFAULT 0,
        sync TEXT NOT NULL DEFAULT 'off', sync_revision INTEGER NOT NULL DEFAULT 0,
        sync_after INTEGER NOT NULL DEFAULT 0);
    CREATE INDEX IF NOT EXISTS conversation_activity ON conversation_turns(conversation,epoch,created DESC);
    CREATE TABLE IF NOT EXISTS conversation_births(
        subject TEXT NOT NULL, request TEXT NOT NULL, conversation TEXT NOT NULL, fingerprint TEXT NOT NULL,
        PRIMARY KEY(subject,request));
    CREATE TABLE IF NOT EXISTS conversation_pages(
        surface TEXT PRIMARY KEY, subject TEXT NOT NULL, login TEXT NOT NULL, touched REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS conversation_bound_turns(
        turn TEXT PRIMARY KEY, surface TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS conversation_templates(
        subject TEXT PRIMARY KEY, members TEXT NOT NULL, sync TEXT NOT NULL);
    INSERT OR IGNORE INTO conversation_directory(conversation) SELECT id FROM conversations;
    CREATE TRIGGER IF NOT EXISTS conversation_new AFTER INSERT ON conversations BEGIN
        INSERT OR IGNORE INTO conversation_directory(conversation) VALUES(NEW.id);
    END;
    CREATE TRIGGER IF NOT EXISTS conversation_removed AFTER DELETE ON conversations BEGIN
        DELETE FROM conversation_directory WHERE conversation=OLD.id;
    END;
    """)


def capabilities():
    return {
        key: 1
        for key in ("directory", "auto-title", "pages", "scope-preview", "shared-mirror")
        if enabled(key)
    }


def _is_calendar_date(digits: str) -> bool:
    if len(digits) != 8:
        return False
    year, month, day = int(digits[:4]), int(digits[4:6]), int(digits[6:8])
    if not 2000 <= year <= 2099:
        return False
    try:
        datetime(year, month, day)
    except ValueError:
        return False
    return True


def title(value):
    if not isinstance(value, str):
        raise ValueError("会话名称必须为文本。")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("会话名称不能为空。")
    if len(cleaned) > 48:
        raise ValueError("会话名称最多 48 个字符。")
    if any(unicodedata.category(c).startswith("C") for c in value):
        raise ValueError("会话名称不能包含换行或不可见控制字符。")
    try:
        cleaned.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("会话名称包含无效字符。") from exc
    if re.search(r"(?i)://|www\.|@", cleaned):
        raise ValueError("会话名称不能包含网址链接或 @ 符号。")
    if re.search(r"(?i)密码|口令|密钥|验证码|token|cookie|secret|password", cleaned):
        raise ValueError("会话名称不能包含密码、口令、密钥、验证码或令牌等敏感词。")
    if re.fullmatch(r"[0-9]{8}", cleaned):
        raise ValueError(
            "会话名称不能为纯 8 位数字（避免与确认码混淆），请搭配文字（如 OA待办20261223）或写为 2026-12-23。"
        )
    if any(
        len(match.group()) >= 7 and not _is_calendar_date(match.group())
        for match in re.finditer(r"[0-9]+", cleaned)
    ):
        raise ValueError(
            "会话名称不能包含 7 位及以上连续数字（如手机号或长编号）；日期请搭配文字使用合法 YYYYMMDD 或写为 2026-12-23。"
        )
    if not public_mirror_text(cleaned):
        raise ValueError("会话名称包含疑似账号凭据、确认码或私密链接格式，请修改后重试。")
    return cleaned


_TOPICS = {
    "oa": "OA 查询",
    "oa_pending": "OA 待办",
    "oa_done": "OA 已办",
    "oa_sent": "OA 已发",
    "oa_tracked": "OA 跟踪",
    "oa_history": "OA 历史",
    "oa_meeting": "OA 会议",
    "oa_application": "OA 申请",
    "oa_handling": "OA 办理",
    "oa_contacts": "OA 通讯录",
    "taihua": "泰华查询",
    "taihua_logs": "工作日志",
    "smartlight": "智慧照明",
    "yuque": "语雀查询",
    "database": "数据库查询",
    "mixed": "跨系统查询",
}
_OA_TOPICS = {
    "oa_workflow_pending_list": "oa_pending",
    "oa_workflow_done_list": "oa_done",
    "oa_workflow_sent_list": "oa_sent",
    "oa_workflow_tracked_list": "oa_tracked",
    "oa_workflow_history_query": "oa_history",
    "oa_workflow_history_next": "oa_history",
}
_SHANGHAI = ZoneInfo("Asia/Shanghai")


def topic(category, created):
    name = _TOPICS.get(category, "新对话")
    stamp = datetime.fromtimestamp(created, _SHANGHAI).strftime("%m月%d日 %H:%M")
    return f"{name} · {stamp}"


def record_topic(db, row, key):
    """Use projected reads or verified card preparation, never user or model text."""
    if not enabled("auto-title") or not enabled("derived-read"):
        return
    category = _OA_TOPICS.get(key, key.partition("_")[0])
    if key.startswith("oa_") and key.endswith("_prepare"):
        if key.startswith("oa_meeting_"):
            category = "oa_meeting"
        elif key in {"oa_leave_prepare", "oa_leave_submit_prepare", "oa_business_trip_prepare",
                     "oa_business_trip_submit_prepare", "oa_missed_punch_prepare"}:
            category = "oa_application"
        else:
            category = "oa_handling"
    elif key.startswith("oa_addressbook_"):
        category = "oa_contacts"
    elif key.startswith("taihua_work_log_"):
        category = "taihua_logs"
    first = _first_answer(db, row["conversation"], row["subject"], row["epoch"])
    if category not in _TOPICS or (first and first["anchor"] != "pending"):
        return
    # Bind the hint to the original turn, including when the owner has manually
    # named this conversation and later asks to preview an automatic name.
    db.execute(
        """UPDATE conversation_turn_contexts SET options=json_set(options,?,1)
           WHERE turn=?
           AND COALESCE(json_extract(options,'$.turnLimits.noHistory'),0)=0
           AND COALESCE(json_extract(options,'$.turnLimits.noSend'),0)=0""",
        ("$.titleKinds." + category, row["id"]),
    )
    if first and row["state"] == "answered":
        # A confirmed history query can finish after its original chat reply.
        name_first(db, row["conversation"], row["subject"], row["epoch"], answered=row["id"])


def _first_answer(db, cid, subject, epoch):
    return db.execute(
        """SELECT t.id,t.created,CASE WHEN json_valid(c.options) THEN
                  json_extract(c.options,'$.titleSource') END AS anchor
           FROM conversation_turns t LEFT JOIN conversation_turn_contexts c ON c.turn=t.id
           WHERE t.conversation=? AND t.subject=? AND t.epoch=?
           AND t.state='answered' ORDER BY t.ticket LIMIT 1""",
        (cid, subject, epoch),
    ).fetchone()


def display_title(db, service, row, cache, *, suggest=False):
    """Display-only projection. Persist only the neutral automatic title."""
    if not suggest and row["source"] != "auto":
        return row["title"]
    first = _first_answer(db, row["id"], row["subject"], row["epoch"])
    if not first:
        return "新对话"
    # Unmarked older conversations retain their name. Never mine their history.
    if first["anchor"] is None and not suggest:
        return row["title"]
    fallback = topic(None, first["created"])
    anchor = first["anchor"]
    if not anchor or anchor == "pending" or not service or not enabled("auto-title") or not enabled("derived-read"):
        return fallback
    from . import conversation_decisions as decisions, conversation_tool_store as store
    turn = db.execute(
        """SELECT * FROM conversation_turns WHERE id=? AND subject=? AND conversation=?
           AND epoch=? AND state='answered'""", (anchor, row["subject"], row["id"], row["epoch"]),
    ).fetchone()
    if not turn or decisions.media.restricted(db, anchor) or not decisions.permitted(db, service, turn, cache):
        return fallback
    kinds = {
        key for key, in db.execute(
            """SELECT j.key FROM conversation_turn_contexts c, json_each(
               CASE WHEN json_valid(c.options) THEN c.options END,'$.titleKinds') j
               WHERE c.turn=? AND j.value=1""", (anchor,)
        )
    }
    if not kinds or not kinds <= _TOPICS.keys():
        return fallback
    domains = {kind.partition("_")[0] for kind in kinds}
    if not domains <= store.domains(db, anchor):
        return fallback
    category = "mixed" if len(domains) > 1 else next(iter(kinds if len(kinds) == 1 else domains))
    return topic(category, turn["created"])


def name_first(db, cid, subject, epoch, *, answered=None):
    if not enabled("auto-title"):
        return
    if answered is None:
        # Show an immediate neutral name without consuming the first answer.
        first = db.execute(
            """SELECT created FROM conversation_turns WHERE conversation=? AND subject=? AND epoch=?
               ORDER BY ticket LIMIT 1""", (cid, subject, epoch),
        ).fetchone()
        if first:
            db.execute(
                """UPDATE conversations SET title=? WHERE id=? AND subject=? AND epoch=? AND title='新对话'
                   AND EXISTS (SELECT 1 FROM conversation_directory WHERE conversation=? AND source='placeholder')""",
                (topic(None, first["created"]), cid, subject, epoch, cid),
            )
        return
    first = _first_answer(db, cid, subject, epoch)
    if not first or first["anchor"] not in (None, "pending"):
        return
    if first["anchor"] is None and first["id"] != answered:
        return
    # A greeting or login may precede the first business read. Pin exactly one
    # source, and never reclassify after revocation, retries or a topic change.
    evidence = db.execute(
        """SELECT json_type(c.options,'$.titleKinds') FROM conversation_turns t
           JOIN conversation_turn_contexts c ON c.turn=t.id WHERE t.id=? AND t.subject=?
           AND t.conversation=? AND t.epoch=? AND t.state='answered'""",
        (answered, subject, cid, epoch),
    ).fetchone()
    if not evidence or (first["anchor"] == "pending" and not evidence[0]):
        return
    changed = db.execute(
        """UPDATE conversation_turn_contexts SET options=json_set(options,'$.titleSource',?)
           WHERE turn=? AND json_extract(options,'$.titleSource') IS ?""",
        (answered if evidence[0] else "pending", first["id"], first["anchor"]),
    )
    if changed.rowcount and db.execute(
        """UPDATE conversation_directory SET source='auto',title_revision=title_revision+1
           WHERE conversation=? AND source IN ('placeholder','auto') AND EXISTS(SELECT 1 FROM conversations
           WHERE id=? AND subject=? AND epoch=?)""",
        (cid, cid, subject, epoch),
    ).rowcount:
        db.execute("UPDATE conversations SET title=? WHERE id=?", (topic(None, first["created"]), cid))


def reset(db, cid):
    if db.execute(
        """UPDATE conversation_directory SET source='placeholder',title_revision=title_revision+1
        WHERE conversation=? AND source IN ('placeholder','auto')""",
        (cid,),
    ).rowcount:
        db.execute("UPDATE conversations SET title='新对话' WHERE id=?", (cid,))


_SEARCH_CANDIDATE_LIMIT = 200
_SNIPPET_MAX_CHARS = 80


def _build_snippet(text: str, query_cf: str, max_len: int = _SNIPPET_MAX_CHARS) -> str:
    flat = re.sub(r"\s+", " ", text).strip()
    if not flat:
        return ""
    if len(flat) <= max_len:
        return flat
    pos = flat.casefold().find(query_cf)
    if pos < 0:
        return flat[:max_len] + "…"
    lead = max(0, (max_len - len(query_cf)) // 2)
    start = max(0, pos - lead)
    end = min(len(flat), start + max_len)
    start = max(0, end - max_len)
    excerpt = flat[start:end]
    if start > 0:
        excerpt = "…" + excerpt
    if end < len(flat):
        excerpt = excerpt + "…"
    return excerpt


def _can_sql_casefold_prefilter(query: str) -> bool:
    return all(ord(ch) < 128 or ch.lower() == ch.upper() for ch in query)


def _match(db, service, row, query, cache):
    from . import conversation_decisions as decisions

    # Bounded SQL pre-filter keeps strictly ordinary public turns within the
    # active conversation epoch and owner scope, then rechecks sanitization and
    # dependency permissions in Python before returning any hit metadata.
    sql_prefilter = _can_sql_casefold_prefilter(query)
    text_clause = (
        " AND (instr(lower(t.prompt), lower(?)) > 0 OR instr(lower(t.answer), lower(?)) > 0)"
        if sql_prefilter
        else ""
    )
    params = [row["id"], row["subject"], row["epoch"]]
    if sql_prefilter:
        params.extend([query, query])
    params.append(_SEARCH_CANDIDATE_LIMIT if sql_prefilter else 500)
    rows = db.execute(
        """SELECT t.*,d.skill,d.reply_hash,c.usage,
        CASE WHEN json_valid(c.options) THEN json_extract(c.options,'$.decision.reason')='document_no_draft'
        END AS declined_document FROM conversation_turns t
        LEFT JOIN conversation_decisions d ON d.turn=t.id
        LEFT JOIN conversation_turn_contexts c ON c.turn=t.id
        WHERE t.conversation=? AND t.subject=? AND t.epoch=? AND t.state='answered'
        AND d.reply_hash IS NULL
        AND d.skill IS NULL
        AND (CASE WHEN json_valid(c.options) THEN json_extract(c.options,'$.decision.reason')='document_no_draft' END) IS NOT 1
        AND NOT EXISTS (SELECT 1 FROM conversation_task_turns tt WHERE tt.turn=t.id)
        AND NOT EXISTS (SELECT 1 FROM conversation_media_uses u JOIN conversation_media_refs r ON r.id=u.ref
            WHERE u.turn=t.id AND r.state='revoked')
        AND NOT EXISTS (SELECT 1 FROM conversation_media_refs r WHERE r.turn=t.id AND r.state='revoked')
        AND NOT EXISTS (SELECT 1 FROM conversation_provenance cp WHERE cp.turn=t.id
            AND NOT EXISTS (SELECT 1 FROM conversation_tool_runs tr WHERE tr.turn=cp.source))
        AND NOT EXISTS (SELECT 1 FROM conversation_memory_sources ms WHERE ms.turn=t.id)
        AND NOT EXISTS (SELECT 1 FROM conversation_summary_reads sr WHERE sr.turn=t.id)
        AND NOT EXISTS (SELECT 1 FROM conversation_references cr WHERE cr.turn=t.id)
        AND NOT EXISTS (SELECT 1 FROM conversation_documents v WHERE v.turn=t.id)"""
        + text_clause
        + " ORDER BY t.ticket DESC LIMIT ?",
        params,
    )
    best_ticket = None
    best_role = None
    best_snippet = None
    match_count = 0
    for turn in rows:
        if decisions.media.restricted(db, turn["id"]):
            continue
        prompt_safe = public_mirror_text(turn["prompt"]) or ""
        answer_safe = public_mirror_text(turn["answer"]) or ""
        prompt_hit = query in prompt_safe.casefold()
        answer_hit = query in answer_safe.casefold()
        if not prompt_hit and not answer_hit:
            continue
        if not decisions.permitted(db, service, turn, cache):
            continue
        match_count += 1
        if best_ticket is None:
            best_ticket = turn["ticket"]
            if prompt_hit:
                best_role = "user"
                best_snippet = _build_snippet(prompt_safe, query)
            else:
                best_role = "assistant"
                best_snippet = _build_snippet(answer_safe, query)
    if not match_count:
        return None
    return {
        "ticket": best_ticket,
        "matchCount": match_count,
        "matchRole": best_role,
        "matchSnippet": best_snippet,
    }


def entry(db, row, visible_title):
    """Metadata for one already authorized web conversation, independent of list filters."""
    return dict(
        id=row["id"],
        title=visible_title,
        source=row["source"],
        epoch=row["epoch"],
        titleRevision=row["title_revision"],
        revision=row["revision"],
        pinned=bool(row["pinned"]),
        archived=bool(row["archived"]),
        sync=row["sync"],
        modes=dict(db.execute(
            "SELECT instance,mode FROM conversation_mirror_settings WHERE conversation=?", (row["id"],)
        )),
        syncRevision=row["sync_revision"],
    )


def active_entry(db, subject, cid, routes, items):
    if not enabled("directory") or not cid:
        return None
    item = next((i for i in items if i["id"] == cid and i["available"]), None)
    if not item or not any(routes[e]["channel"] == "web" for e in item["endpointIds"]):
        return None
    return entry(db, owner(db, subject, routes, item), item["title"])


def directory(db, subject, routes, body, service, *, projected=None):
    if projected is not None and body:
        raise ValueError("pre-authorized titles apply only to the default first page")
    query, offset = body.get("query", ""), body.get("offset", 0)
    archived = body.get("archived", False)
    include_archived = body.get("includeArchived", False)
    scope = body.get("scope")
    if (
        not isinstance(query, str)
        or len(query) > 100
        or type(offset) is not int
        or offset < 0
        or type(archived) is not bool
        or type(include_archived) is not bool
        or (scope is not None and scope not in ("bucket", "all"))
    ):
        conv.changed()
    query = query.casefold().strip()
    search_all = bool(query) and not archived and (include_archived or scope == "all")
    cache, result = {"audience": "web", ("web_routes", subject): routes}, []
    if search_all:
        rows = db.execute(
            """SELECT c.*,d.*,COALESCE((SELECT MAX(created) FROM conversation_turns t
            WHERE t.conversation=c.id AND t.subject=c.subject AND t.epoch=c.epoch
            AND state IN ('answered','running','queued')),c.created) activity
            FROM conversations c JOIN conversation_directory d ON c.id=d.conversation
            WHERE subject=? ORDER BY d.archived ASC, pinned DESC, activity DESC, c.id""",
            (subject,),
        )
    else:
        rows = db.execute(
            """SELECT c.*,d.*,COALESCE((SELECT MAX(created) FROM conversation_turns t
            WHERE t.conversation=c.id AND t.subject=c.subject AND t.epoch=c.epoch
            AND state IN ('answered','running','queued')),c.created) activity
            FROM conversations c JOIN conversation_directory d ON c.id=d.conversation
            WHERE subject=? AND archived=? ORDER BY pinned DESC,activity DESC,c.id""",
            (subject, archived),
        )
    skipped = 0
    for row in rows:
        cid = row["id"]
        if projected is not None:
            if (cid, row["epoch"]) not in projected:
                continue
        else:
            group = conv.members(db, cid)
            if not conv.available(db, cid, routes, group=group) or not any(
                routes.get(e, {}).get("channel") == "web" for e in group
            ):
                continue
        # Unfiltered pages can skip a visible row before re-authorizing its
        # derived title. A search must still check the exact authorized text.
        if not query and skipped < offset:
            skipped += 1
            continue
        if not query and len(result) == 20:
            return dict(items=result, more=True, capabilities=capabilities())
        visible_title = (projected[cid, row["epoch"]] if projected is not None
                         else display_title(db, service, row, cache))
        hit = None
        if query:
            title_hit = query in visible_title.casefold()
            hit = _match(db, service, row, query, cache)
            if not title_hit and not hit:
                continue
        item_out = {
            **entry(db, row, visible_title),
            "activity": row["activity"],
            "ticket": hit["ticket"] if hit else None,
        }
        if hit:
            item_out["matchCount"] = hit["matchCount"]
            item_out["matchRole"] = hit["matchRole"]
            item_out["matchSnippet"] = hit["matchSnippet"]
        if skipped < offset:
            skipped += 1
            continue
        result.append(item_out)
        if len(result) > 20:
            break
    return dict(
        items=result[:20], more=len(result) > 20, capabilities=capabilities()
    )


def owner(db, subject, routes, item):
    if (
        not isinstance(item, dict)
        or not isinstance(item.get("id"), str)
        or type(item.get("epoch")) is not int
    ):
        conv.changed()
    row = db.execute(
        """SELECT c.*,d.* FROM conversations c JOIN conversation_directory d ON c.id=d.conversation
        WHERE subject=? AND id=? AND epoch=?""",
        (subject, item["id"], item["epoch"]),
    ).fetchone()
    if (
        not row
        or not conv.available(db, row["id"], routes)
        or not any(routes.get(e, {}).get("channel") == "web" for e in conv.members(db, row["id"]))
    ):
        conv.changed()
    return row


def handle(db, subject, routes, body, service):
    if type(body.get("desktop")) is not int or body["desktop"] != 1 or not enabled("directory"):
        conv.changed()
    action = body.get("action")
    if action == "birthReceipt":
        from .conversation_turns import web_key
        from .conversation_pages import surface

        request = body.get("requestKey")
        if not isinstance(request, str) or len(request) > 128:
            conv.changed()
        row = db.execute(
            """SELECT t.conversation,t.state FROM conversation_births b
            JOIN conversation_turns t ON t.conversation=b.conversation AND t.request_key=b.request
            JOIN conversation_bound_turns p ON p.turn=t.id JOIN conversations c ON c.id=b.conversation
            WHERE b.subject=? AND b.request=? AND p.surface=? AND t.epoch=c.epoch""",
            (subject, web_key(request), surface()),
        ).fetchone()
        if row and conv.available(db, row[0], routes) and conv.cursor(db, subject)["active"] == row[0]:
            return dict(id=row[0], state=row[1])
        return {}
    if action == "directory":
        return directory(db, subject, routes, body, service)
    if action == "resetTemplate":
        db.execute("DELETE FROM conversation_templates WHERE subject=?", (subject,))
    elif action == "template":
        ids, mode = body.get("endpointIds"), body.get("mode")
        if (
            type(ids) is not list
            or not 1 <= len(ids) <= 32
            or not all(isinstance(i, str) and i in routes for i in ids)
            or len(set(ids)) != len(ids)
            or not any(routes[i]["channel"] == "web" for i in ids)
            or mode not in ("off", "results", "all")
            or mode != "off"
            and (not enabled("shared-mirror") or not any(routes[i]["channel"] == "telegram" for i in ids))
        ):
            conv.changed()
        db.execute(
            "INSERT OR REPLACE INTO conversation_templates VALUES(?,?,?)",
            (subject, json.dumps({e: routes[e]["generation"] for e in ids}), mode),
        )
    elif action == "sync":
        from . import conversation_mirrors

        conversation_mirrors.policy(db, subject, routes, body, owner(db, subject, routes, body))
        mark_transaction_change(db, user_subject=subject, topics=("conversation",))
    elif action in ("rename", "suggest"):
        row = owner(db, subject, routes, body)
        if type(body.get("titleRevision")) is not int or row["title_revision"] != body["titleRevision"]:
            conv.changed()
        auto = body.get("auto") is True or action == "suggest"
        if auto:
            if not enabled("auto-title"):
                conv.changed()
            name = display_title(db, service, row, {"audience": "web"}, suggest=True)
            if action == "suggest":
                return dict(title=name)
            if body.get("title") != name:
                conv.changed()
            first = _first_answer(db, row["id"], subject, row["epoch"])
            name = topic(None, first["created"]) if first else "新对话"
            source = "auto" if first else "placeholder"
        else:
            name = title(body.get("title"))
            source = "manual"
        db.execute("UPDATE conversations SET title=? WHERE id=?", (name, row["id"]))
        db.execute(
            "UPDATE conversation_directory SET source=?,title_revision=title_revision+1 WHERE conversation=?",
            (source, row["id"]),
        )
        mark_transaction_change(db, user_subject=subject, topics=("conversation",))
    elif action in ("pin", "archive"):
        items = body.get("items")
        if not isinstance(items, list) or not 1 <= len(items) <= 50 or type(body.get("value")) is not bool:
            conv.changed()
        for item in items:
            row = owner(db, subject, routes, item)
            if type(item.get("revision")) is not int or item["revision"] != row["revision"]:
                conv.changed()
            if action == "archive":
                if bool(row["archived"]) != body["value"]:
                    maximum = 200 if body["value"] else 50
                    existing = sum(
                        1
                        for (existing_id,) in db.execute(
                            """SELECT c.id FROM conversations c JOIN conversation_directory d
                        ON c.id=d.conversation WHERE subject=? AND d.archived=?""",
                            (subject, body["value"]),
                        )
                        if conv.available(db, existing_id, routes)
                    )
                    if existing >= maximum:
                        raise ValueError("目标目录已满，请先整理。")
                db.execute(
                    "UPDATE conversation_directory SET sync_revision=sync_revision+1 WHERE conversation=?",
                    (row["id"],),
                )
            field = "archived" if action == "archive" else "pinned"
            value = int(time.time() * 1000000) if action == "pin" and body["value"] else int(body["value"])
            db.execute(
                f"UPDATE conversation_directory SET {field}=?,revision=revision+1 WHERE conversation=?",
                (value, row["id"]),
            )
        mark_transaction_change(db, user_subject=subject, topics=("conversation",))
    else:
        raise ValueError("未知的工作台会话操作。")
    return {"saved": True}


def birth(db, subject, selection, request, endpoint):
    """Create and bind only in the dispatch transaction. Abort leaves no empty conversation."""
    if (
        not enabled("directory")
        or set(selection) != {"create", "revision"}
        or not isinstance(selection["create"], dict)
        or set(selection["create"]) - {"title", "endpointIds", "template"}
    ):
        conv.changed()
    fingerprint = conv.digest(selection, endpoint)
    old = db.execute(
        "SELECT conversation,fingerprint FROM conversation_births WHERE subject=? AND request=?",
        (subject, request),
    ).fetchone()
    routes = conv.endpoints(db, subject)
    if old:
        if old["fingerprint"] != fingerprint:
            conv.changed()
        row = conv.require(db, subject, old["conversation"], routes, endpoint)
        if row["epoch"] != 1:
            conv.changed()
        return old["conversation"]
    status = conv.cursor(db, subject)
    if type(selection["revision"]) is not int or status["revision"] != selection["revision"]:
        conv.changed()
    draft = selection["create"]
    if heads.enabled(db, subject):
        if status["active"] or status["choosing"] or draft:
            conv.changed()
        from .conversation_pages import surface
        before = heads.prepare(db, subject, surface(), request, selection["revision"], selection)
        if not before:
            conv.changed()
        cid = heads.create(db, subject, routes, required=endpoint)
        db.execute("INSERT INTO conversation_births VALUES(?,?,?,?)", (subject, request, cid, fingerprint))
        heads.move(db, before, cid, "first")
        return cid
    ids = draft.get("endpointIds", [endpoint])
    mode = "off"
    if "template" in draft:
        saved = template(db, subject, routes)
        if not saved or draft["template"] != saved["template"] or endpoint not in saved["endpointIds"]:
            conv.changed()
        ids, mode = saved["endpointIds"], saved["mode"]
    if not isinstance(ids, list) or endpoint not in ids:
        conv.changed()
    cid = conv.create(
        db,
        subject,
        title(draft["title"]) if "title" in draft else "新对话",
        routes,
        ids,
        activate_private=False,
    )
    if mode != "off":
        db.execute("UPDATE conversation_directory SET sync=? WHERE conversation=?", (mode, cid))
    if "title" not in draft:
        db.execute("UPDATE conversation_directory SET source='placeholder' WHERE conversation=?", (cid,))
    db.execute("INSERT INTO conversation_births VALUES(?,?,?,?)", (subject, request, cid, fingerprint))
    conv.point(db, subject, "web", cid)
    return cid


def template(db, subject, routes):
    saved = db.execute("SELECT * FROM conversation_templates WHERE subject=?", (subject,)).fetchone()
    if not saved or not enabled("directory"):
        return
    members = json.loads(saved["members"])
    if heads.enabled(db, subject):
        matched = {e: g for e, g in members.items() if conv._matches(routes.get(e), g)}
        if not any(routes[e]["channel"] == "web" for e in matched):
            web = {e: routes[e]["generation"] for e, r in routes.items() if r["channel"] == "web"}
            if not web:
                return
            matched = {**web, **matched}
        has_tg = any(routes[e]["channel"] == "telegram" for e in matched)
        mode = saved["sync"] if has_tg else "off"
        if mode != "off" and not enabled("shared-mirror"):
            return
        serialized = json.dumps(matched)
        return dict(template=conv.digest(serialized, mode), mode=mode, endpointIds=list(matched))
    if not all(conv._matches(routes.get(e), g) for e, g in members.items()):
        return
    if saved["sync"] != "off" and not enabled("shared-mirror"):
        return
    return dict(
        template=conv.digest(saved["members"], saved["sync"]), mode=saved["sync"], endpointIds=list(members)
    )
