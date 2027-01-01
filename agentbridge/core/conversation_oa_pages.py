"""Bounded reads of one OA item or history query, including pending legacy decisions."""
from copy import deepcopy
import time
from threading import Lock

from . import conversation_actions as actions, conversation_tool_catalog as catalog
from . import conversation_tool_oa as oa, conversation_tool_store as store
from .commit_notifications import mark_transaction_change
from .store_transactions import store_transaction

MAX_CALLS = 3
MAX_TEXT = 40_000
MAX_ROWS = 100
MAX_SECONDS = 45
NEXT_CALL_RESERVE = 20
STALE_SECONDS = 75
DEFAULT_TEXT = 6000
DEFAULT_ROWS = 50
KEYS = (oa._DETAIL, oa._HISTORY, oa._NEXT)
COMPLETE = "complete"
SOURCE_PARTIAL = "source_partial"
CALL_LIMIT = "call_limit"
SIZE_LIMIT = "size_limit"
TIME_LIMIT = "time_limit"
SOURCE_CHANGED = "source_changed"
SCOPE_CHANGED = "scope_changed"
UNAVAILABLE = "unavailable"
INTERRUPTED = "interrupted"
UNKNOWN = "unknown"
_MESSAGES = {
    COMPLETE: "",
    SOURCE_PARTIAL: "OA 尚未核实全部范围或详情。",
    CALL_LIMIT: "已到本次读取的调用次数上限。",
    SIZE_LIMIT: "已到本次读取的数量上限，或剩余额度不足一页。",
    TIME_LIMIT: "剩余时间不足以继续读取。",
    SOURCE_CHANGED: "来源、版本或分页信息无法核对，已停止拼接。",
    SCOPE_CHANGED: "原会话或指令已变化，已停止续读。",
    UNAVAILABLE: "后续内容暂不可用或已变化。",
    INTERRUPTED: "续读中断，已保留核实过的内容。",
    UNKNOWN: "下一次读取结果不明，可能已标为已读，未重试。",
}


class _Changed(ValueError):
    """A downstream response is not the exact next segment of this read."""


def plan(state, key, args):
    """Freeze the same source, time and size bounds for direct reads and old proposals."""
    if key not in KEYS or args.get("readThrough") is not True:
        return None
    limits = state.get("limits", {})
    if (not state["route"].get("autonomy") or not state["route"].get("oa")
            or limits.get("noFetch") or limits.get("previewOnly") and not oa.list_only(state, key, args)):
        raise PermissionError
    if key == oa._DETAIL:
        size = args.get("text_limit", DEFAULT_TEXT)
        if type(size) is not int or not 1 <= size <= 20_000:
            raise ValueError
        cap = min(MAX_TEXT, size * MAX_CALLS)
        label = f"仅续读该事项同一版本的正文，每段最多 {size} 字，合计最多 {cap} 字"
    else:
        source = (oa.results.resolve(state, args["cursorRef"], "cursorRef") if key == oa._NEXT else args)
        size = source.get("limit", DEFAULT_ROWS)
        if type(size) is not int or not 1 <= size <= DEFAULT_ROWS:
            raise ValueError
        cap = min(MAX_ROWS, size * MAX_CALLS)
        label = f"仅沿本次历史查询继续扫描和取页，每页最多 {size} 条，合计交付最多 {cap} 条"
    effect = "仅查列表，不打开详情" if oa.list_only(state, key, args) else "可能标为已读"
    notice = (f"{label}。含首段共最多 {MAX_CALLS} 次调用，{effect}。"
              f"按 {MAX_SECONDS} 秒预算执行，触及上限时仅整理已核实部分。")
    return dict(version=1, key=key, pageSize=size, cap=cap, calls=MAX_CALLS, seconds=MAX_SECONDS, notice=notice)


def _same(progress, name, value):
    if progress.setdefault(name, value) != value:
        raise _Changed


def validate_page(state, key, args, data, raw):
    """Validate OA's offsets before projecting text (redaction can change its length)."""
    progress = state["oaPage"]
    size = state["private"]["oaPages"]["pageSize"]
    if key == oa._DETAIL:
        detail = raw["detail"]
        origin = oa.results.resolve(state, args["rowRef"], "rowRef")
        item = raw["source_item"]
        offset = data.get("text_offset", 0)
        count, total = detail["returnedTextLength"], detail["textLength"]
        revision = detail.get("textRevision")
        if (raw["collection"] != data["collection"] or item.get("affair_id") != data["affair_id"]
                or item.get("title") != origin["title"]
                or not isinstance(revision, str) or not revision or type(total) is not int
                or data.get("expected_text_revision", revision) != revision
                or type(count) is not int or type(detail.get("textOffset")) is not int
                or detail["textOffset"] != offset or not 0 <= count <= data.get("text_limit", DEFAULT_TEXT)
                or not isinstance(detail.get("text"), str) or len(detail["text"]) != count
                or offset + count > total or (count == 0 and offset < total)
                or offset + count < total and type(detail.get("nextTextOffset")) is not int
                or detail.get("nextTextOffset") != (offset + count if offset + count < total else None)):
            raise _Changed
        _same(progress, "source", [data["collection"], data["affair_id"], revision, total])
        return
    if key not in (oa._HISTORY, oa._NEXT):
        raise _Changed
    rows = raw["items"]
    stage, more = raw["state"], raw["has_more"]
    query = raw.get("query_id")
    if (not isinstance(query, str) or not query or not isinstance(rows, list) or len(rows) > size
            or type(more) is not bool or stage not in ("scanning", "details", "complete", "partial")):
        raise _Changed
    _same(progress, "source", [query, raw["collection"]])
    if key == oa._NEXT:
        prior = oa.results.resolve(state, args["cursorRef"], "cursorRef")
        if query != prior["query_id"] or raw.get("replay_cursor", data["cursor"]) != data["cursor"]:
            raise _Changed
        progress.setdefault("cursors", []).append(catalog.digest(data["cursor"]))
    else:
        prior = data
    if raw["collection"] != prior["collection"]:
        raise _Changed
    dates = raw.get("temporal", {})
    if dates.get("absoluteRange"):
        requested = prior.get("temporal", {})
        bounds = requested.get("absoluteRange")
        if requested.get("kind") == "absolute_range":
            bounds = {k: requested[k] for k in ("start", "end")}
        if (bounds and bounds != dates["absoluteRange"] or
                requested.get("dateBasis", requested.get("date_basis", dates.get("dateBasis"))) != dates.get("dateBasis")):
            raise _Changed
        _same(progress, "dates", [dates.get("dateBasis"), dates["absoluteRange"]])
    if selection := prior.get("selection"):
        if any(selection[k] != raw.get("selection", {}).get(k)
               for k in ("kind", "count", "workflow_state") if k in selection):
            raise _Changed
    cursor = raw.get("next_cursor")
    if more and (not isinstance(cursor, str) or not cursor or catalog.digest(cursor) in progress.get("cursors", ())):
        raise _Changed
    if stage in ("scanning", "details"):
        if rows or not more or "delivery" in progress or progress.get("stage") == "details" and stage == "scanning":
            raise _Changed
        progress["stage"] = stage
        return
    delivery = raw["delivery"]
    offset = delivery["offset"]
    if (type(offset) is not int or offset < 0 or delivery["complete"] is not (not more)
            or raw.get("returned_count", len(rows)) != len(rows) or more and not rows
            or key == oa._HISTORY and offset or key == oa._NEXT and offset != prior.get("nextOffset", offset)):
        raise _Changed
    total = raw.get("total")
    if total is not None and (type(total) is not int or total < offset + len(rows)
                              or more != (offset + len(rows) < total)):
        raise _Changed
    _same(progress, "delivery", [stage, total])
    first = progress.setdefault("first", offset)
    if first + len(progress.get("result", {}).get("items", [])) != offset:
        raise _Changed


def _merge(state, page):
    """Only projected data and the private aliases needed for this result survive."""
    progress = state["oaPage"]
    previous = progress.get("result")
    if "detail" in page and previous:
        from .conversation_tool_yuque import _project
        part = page["detail"]
        page = previous
        detail = page["detail"]
        # A URL/token spanning two OA chunks also needs redaction after joining.
        detail.update(_project({"text": detail["text"] + part["text"]}, "text"))
        detail["returnedTextLength"] += part["returnedTextLength"]
        detail["textTruncated"] = detail["textOffset"] > 0 or "nextTextOffset" in part
        detail.pop("nextTextOffset", None)
        if "nextTextOffset" in part:
            detail["nextTextOffset"] = part["nextTextOffset"]
    elif "items" in page:
        if previous:
            page["items"] = previous["items"] + page["items"]
        if "first" in progress:
            page["delivery"]["offset"] = progress["first"]
    progress["result"] = page
    progress["pages"] += 1
    refs = {page.get("rowRef"), page.get("cursorRef")} | {r.get("rowRef") for r in page.get("items", [])}
    progress["objects"] = {r: state["private"]["oa"][r] for r in refs if r}
    return progress


def _covered(result):
    coverage = result.get("coverage", {})
    return (coverage.get("scan_complete") is not False and
            (coverage.get("details_complete") is not False or
             coverage.get("details_scope") == "list_only" and result.get("mayMarkRead") is False))


def _next(progress, policy):
    result = progress["result"]
    if "detail" in result:
        detail = result["detail"]
        if "nextTextOffset" not in detail:
            return None, None, COMPLETE if not detail["textOffset"] else SOURCE_PARTIAL
        room = policy["cap"] - detail["returnedTextLength"]
        if room <= 0:
            return None, None, SIZE_LIMIT
        key = oa._DETAIL
        args = dict(rowRef=result["rowRef"], continueText=True, text_limit=min(room, policy["pageSize"]))
    else:
        if not result["has_more"]:
            coverage = result.get("coverage", {})
            complete = (coverage.get("status") == "complete" and result["state"] == "complete"
                        and _covered(result)
                        and not progress.get("first") and result.get("selection", {}).get("selection_complete") is not False)
            return None, None, COMPLETE if complete else SOURCE_PARTIAL
        room = policy["cap"] - len(result["items"])
        # A history cursor has its own fixed page size. Never advance then discard surplus rows.
        needed = policy["pageSize"]
        if "delivery" in result and "total" in result:
            needed = min(needed, result["total"] - len(result["items"]) - progress["first"])
        if room < needed:
            return None, None, SIZE_LIMIT
        key, args = oa._NEXT, dict(cursorRef=result["cursorRef"])
    if progress["pages"] >= policy["calls"]:
        return None, None, CALL_LIMIT
    return key, args, None


def _result(state, progress, reason):
    if not progress["pages"]:
        return dict(status="unknown" if reason == UNKNOWN else "unavailable")
    result = progress["result"]
    state["private"]["oa"] = progress["objects"]
    if "detail" in result:
        detail = result["detail"]
        count, total, start = detail["returnedTextLength"], detail["textLength"], detail["textOffset"]
        notice = f"正文共 {total} 字，本次从偏移 {start} 连续取得 {count} 字。"
        if start:
            notice += "前段请查看原事项。"
    else:
        count, start = len(result["items"]), progress.get("first", 0)
        notice = f"本次从偏移 {start} 取得 {count} 条历史记录。"
        if start:
            notice += "之前各页请查看原查询。"
        if result["state"] in ("scanning", "details"):
            notice += "仅取得查询进度，不能判断没有匹配项。"
        elif result["has_more"]:
            notice += "仍有结果页未取回。"
    at_end = (reason == SOURCE_PARTIAL and start and (
        ("detail" in result and start + count == total)
        or (result.get("state") == "complete" and not result.get("has_more")
            and result.get("coverage", {}).get("status") == "complete"
            and _covered(result)
            and result.get("selection", {}).get("selection_complete") is not False)))
    notice += "已到末尾，本次仅包含续读部分。" if at_end else _MESSAGES[reason]
    if reason in (UNKNOWN, SOURCE_CHANGED, SCOPE_CHANGED, UNAVAILABLE):
        # A potentially consumed cursor is not a fresh continuation capability.
        result.pop("cursorRef", None)
        for obj in progress["objects"].values():
            obj.pop("next", None)
        notice += "请先到 OA 核对缺项。"
    elif reason != COMPLETE and not at_end:
        notice += "可在原查询范围内继续核对缺项。"
    result["readThrough"] = dict(pages=progress["pages"], stopReason=reason, notice=notice,
                                 start=start, count=count, complete=reason == COMPLETE)
    if at_end:
        result["readThrough"].update(atEnd=True, stopReason="range_end")
    return dict(status="succeeded" if reason == COMPLETE else "partial", result=result,
                effectUnknown=reason == UNKNOWN)


def _page_state(state, progress):
    # Projection consumes cursor aliases and mutates the text locator. Rejecting
    # a page must leave both the previous receipt and its proven ranges intact.
    frozen = deepcopy(progress)
    objects = frozen.get("objects", state["private"].get("oa", {}))
    return dict(state, private=dict(state["private"], oa=deepcopy(objects)), oaPage=frozen)


def _position(db, row):
    from . import conversations
    cursor = conversations.cursor(db, row["subject"])
    last = db.execute("SELECT MAX(ticket) FROM conversation_turns WHERE conversation=? AND epoch=?",
                      (row["conversation"], row["epoch"])).fetchone()[0]
    return [cursor["active"], cursor["revision"], last]


def _save(service, aid, check_current, progress, state):
    """Commit the in-flight identity before IO, and only the verified projection after IO."""
    with store_transaction(service.workspace) as db:
        row, _ = check_current(db)
        action = db.execute("SELECT * FROM conversation_actions WHERE action_id=?", (aid,)).fetchone()
        if not action or action["state"] != "executing":
            raise PermissionError
        payload = actions._load(service, action)
        # These are captured by the authenticated click, after the proposal
        # itself was sealed. Never infer either choice from a recovered page.
        if state.get("resumeAnswer") is True:
            payload["state"]["resumeAnswer"] = True
        if row["channel"] == "telegram" and state.get("oaNotice"):
            payload["state"]["oaNotice"] = state["oaNotice"]
        payload["oaCheckpoint"] = dict(progress, position=_position(db, row))
        db.execute("UPDATE conversation_actions SET sealed=?,updated=? WHERE action_id=?",
                   (store.seal(service, "action/" + aid, payload), time.time(), aid))


def _request(aid, progress, key, args):
    return "oa-page:" + catalog.digest([aid, progress["pages"], key, args])


def _posted(service, row, state, token, aid, progress):
    """Reconcile a lost reply against a matching recorded success. Never invoke a handler."""
    attempt = progress["pending"]
    key, args, request = attempt["key"], attempt["args"], attempt["request"]
    if request != _request(aid, progress, key, args):
        raise PermissionError
    candidate = _page_state(state, progress)
    data = oa.preflight(service, row["subject"], token, row, candidate, key, args)
    capability = oa._READS[key]
    operation = service.operations.find_idempotent(
        user_subject=row["subject"], capability_name=capability,
        capability_version=service.registry.get(capability).version, idempotency_key=request)
    if (not operation or operation["request_id"] != request or
            operation["input_hash"] != attempt["digest"] or attempt["digest"] != catalog.digest(data)):
        return progress, UNKNOWN
    if operation["status"] != "succeeded":
        return progress, UNAVAILABLE if operation["status"] in ("failed", "requires_user_action") else UNKNOWN
    task = attempt["task"]
    if task:
        current = service.tasks.get_task(task["task_id"], user_subject=row["subject"])
        if (current["origin_endpoint_id"] != row["endpoint"] or current["agent_host"] != row["host"]
                or current["current_operation_id"] != operation["operation_id"]):
            return progress, UNKNOWN
    page = oa.results.project(candidate, key, args, data, operation["result"], task)
    accepted = _merge(candidate, page)
    accepted.pop("pending", None)
    return accepted, _next(accepted, state["private"]["oaPages"])[2] or INTERRUPTED


# The watchdog and the decision handler share a service process. A long
# response is not an abandoned checkpoint. A restart clears this set.
_ACTIVE = set()
_LOCK = Lock()


def read_direct(service, host, token, row, state, key, args, call_id, check_current):
    """Use the live tool reservation. A direct read never issues or consumes a decision."""
    policy = plan(state, key, args)
    if not policy:
        raise ValueError
    policy["authority"] = oa.pin(service, row["subject"], token, state["route"])
    scoped = dict(state, private=dict(state["private"], oaPages=policy))
    resumed = None
    if key == oa._DETAIL and args["rowRef"] not in state["private"].get("oa", {}):
        # Projection advances the text locator. Keep the selected history row
        # inside this read, never in the current turn's list of fresh targets.
        ref = args["rowRef"]
        resumed = oa.results.resolve(state, ref, "rowRef")
        scoped["private"]["oa"] = {ref: deepcopy(resumed)}
    output = _run(service, host, token, row, scoped, key, args, call_id, check_current, direct=True)
    if output["status"] == UNKNOWN:
        output.update(effectUnknown=True, nextStep="读取结果不明，可能已标为已读，请先到 OA 核对，勿重复读取。")
    if resumed is not None:
        # Only a verified page can issue a continuation. In particular, do not
        # retry a potentially consumed offset after a lost or changed response.
        resumed.pop("next", None)
        if "result" in output and (cursor := scoped["private"]["oa"][ref].get("next")):
            resumed["next"] = cursor
        return output
    # The continuation consumes just its own cursor. Unrelated aliases still
    # belong to this turn, including other rows in the original listing.
    objects = state["private"].setdefault("oa", {})
    if "result" in output:
        objects.update(scoped["private"]["oa"])
    if key == oa._NEXT:
        objects.pop(args["cursorRef"], None)
    if key == oa._DETAIL and args.get("continueText") and "result" not in output:
        objects[args["rowRef"]].pop("next", None)
    return output


def execute(service, host, token, row, state, key, args, aid, check_current):
    with _LOCK:
        if aid in _ACTIVE:
            raise PermissionError
        _ACTIVE.add(aid)
    try:
        return _execute(service, host, token, row, state, key, args, aid, check_current)
    finally:
        with _LOCK:
            _ACTIVE.discard(aid)


def _execute(service, host, token, row, state, key, args, aid, check_current):
    policy = state["private"]["oaPages"]
    expected = plan(state, key, args)
    if (not expected or not state.get("confirmed") or state.get("actionId") != aid
            or policy != dict(expected, authority=oa.pin(service, row["subject"], token, state["route"]))):
        raise PermissionError
    return _run(service, host, token, row, state, key, args, aid, check_current, direct=False)


def _run(service, host, token, row, state, key, args, aid, check_current, *, direct):
    from .conversation_tool_field import ReadExpired
    policy = state["private"]["oaPages"]
    deadline = time.monotonic() + policy["seconds"]
    progress = dict(pages=0)
    while True:
        request = _request(aid, progress, key, args)
        candidate = _page_state(state, progress)

        def before_page(data, task):
            progress["pending"] = dict(request=request, digest=catalog.digest(data), task=task, key=key, args=args)
            if not direct:
                _save(service, aid, check_current, progress, state)

        try:
            check_current()
            if policy["authority"] != oa.pin(service, row["subject"], token, state["route"]):
                raise PermissionError
            catalog.validate(catalog.visible(state), key, args)
            reply = oa.execute(service, host, token, row, candidate, key, args, request, before_page=before_page)
            if reply["status"] != "succeeded":
                if direct and not progress["pages"]:
                    return reply
                return _result(state, progress, UNAVAILABLE)
            accepted = _merge(candidate, reply["result"])
            key, args, reason = _next(accepted, policy)
            if not reason and time.monotonic() + NEXT_CALL_RESERVE >= deadline:
                reason = TIME_LIMIT
            if reason:
                accepted["stop"] = reason
            if direct:
                check_current()
            else:
                _save(service, aid, check_current, accepted, state)
            progress = accepted
            if reason:
                return _result(state, progress, reason)
        except ReadExpired:
            if direct:
                raise
            return _result(state, progress, SCOPE_CHANGED)
        except PermissionError:
            return _result(state, progress, SCOPE_CHANGED)
        except _Changed:
            return _result(state, progress, SOURCE_CHANGED)
        except Exception as exc:
            actions._trace(exc)
            if "pending" in progress:
                try:
                    check_current()
                    recorded, reason = _posted(service, row, state, token, aid, progress)
                    check_current()
                    return _result(state, recorded, reason)
                except Exception as fault:
                    actions._trace(fault)
            return _result(state, progress, UNKNOWN)


def _freeze(db, service, action):
    """Settle a stale owner-approved action without reopening it or dispatching another page."""
    aid = action["action_id"]
    payload = actions._load(service, action)
    policy = payload["state"]["private"].get("oaPages")
    if not policy:
        return False
    progress = payload.get("oaCheckpoint", dict(pages=0))
    reason = progress.get("stop", INTERRUPTED)
    try:
        row, state, token, key, args = actions._check(db, service, aid)
        if "pending" in progress:
            if progress["position"] != _position(db, row):
                reason = UNKNOWN
            else:
                try:
                    progress, reason = _posted(service, row, state, token, aid, progress)
                except (ValueError, KeyError, PermissionError, TypeError):
                    reason = UNKNOWN
        output = _result(state, progress, reason)
    except (ValueError, KeyError, PermissionError):
        output = dict(status="unknown")
    publish = output["status"] in ("succeeded", "partial")
    outcome = "completed" if publish else "unknown"
    if publish:
        actions._publish(db, service, row, state, token, action, key, output["result"])
        actions.record_history_topic(db, row, key, output)
    db.execute("""UPDATE conversation_actions SET state=?,revision=revision+1,sealed=NULL,updated=?
                  WHERE action_id=? AND state='executing'""", (outcome, time.time(), aid))
    db.execute("""UPDATE conversation_effects SET state=?,updated=? WHERE action_id=? AND state='executing'
                  AND operation_id IS NULL""", ("unknown" if output.get("effectUnknown") else outcome, time.time(), aid))
    mark_transaction_change(db, user_subject=action["subject"], topics=("conversation", "notifications"))
    return True


def recover(service):
    """Periodically freeze abandoned runs. A racing active handler must pass _check before more IO."""
    now = time.time()
    with service.workspace._connect() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='conversation_actions'").fetchone():
            return 0
        stale = db.execute("""SELECT a.action_id FROM conversation_actions a
            JOIN conversation_tool_calls c ON c.turn=a.turn AND c.call_id=a.call_id
            WHERE a.kind='confirm' AND a.state='executing' AND a.updated<=? AND a.expires>?
            AND a.sealed IS NOT NULL AND c.name IN (?,?,?) ORDER BY a.updated LIMIT 16""",
            (now - STALE_SECONDS, now, *KEYS)).fetchall()
    count = 0
    for (aid,) in stale:
        try:
            with store_transaction(service.workspace) as db:
                action = db.execute("""SELECT a.*,t.subject FROM conversation_actions a
                    JOIN conversation_turns t ON t.id=a.turn WHERE a.action_id=? AND a.state='executing'
                    AND a.updated<=? AND a.expires>?""", (aid, now - STALE_SECONDS, time.time())).fetchone()
                with _LOCK:
                    if aid in _ACTIVE:
                        continue
                if action and _freeze(db, service, action):
                    count += 1
        except Exception as exc:
            actions._trace(exc)
    return count
