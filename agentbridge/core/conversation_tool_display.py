"""Model-selected delivery of a bounded, public projection of one authenticated result."""
import json
import time

from . import conversation_tool_catalog as catalog
from .conversation_controls import enabled


def receipt(db, service, parent):
    from . import conversation_presentation as presentation, conversation_tool_store as store
    record = db.execute("SELECT * FROM conversation_tool_resume WHERE turn=?", (parent["id"],)).fetchone()
    if (not record or record["expires"] <= time.time() or not enabled("presentation-use")
            or not presentation.origin(db, parent)):
        return
    value = store.unseal(service, dict(turn="resume/" + parent["id"], sealed=record["sealed"]))
    proof = value.get("displayReceipt")
    if (proof and value["expires"] == record["expires"]
            and proof["answer"] == value["answer"] == catalog.digest(parent["answer"])):
        return proof


def with_order(db, service, parent, pair, output):
    """Never attach a position to a regenerated result, or grant a business handle."""
    proof = receipt(db, service, parent)
    if proof and proof.get("version") == pair:
        return dict(output, result=dict(output["result"], displayedSourcePositions=proof["positions"]))
    return output


# Only whitelisted scalar fields of the *already authorized* adapter projection
# may appear in a direct reply. Never serialize a tool response or a handle.
WORKFLOWS = {
    "oa_workflow_pending_list": "OA 待办", "oa_workflow_done_list": "OA 已办",
    "oa_workflow_sent_list": "OA 已发", "oa_workflow_tracked_list": "OA 跟踪事项",
}
HISTORY = {"oa_workflow_history_query", "oa_workflow_history_next"}
DATABASE = "database_capabilities"
CATALOGS = {catalog.CATALOG, DATABASE}
PLAN = "agentbridge_task_plan_get"
DRAFTS = "agentbridge_skill_authoring_list"
SAMPLES = "agentbridge_skill_authoring_get"
FEEDBACK = "agentbridge_skill_authoring_inspect"
ROW_REFS = {
    "agentbridge_business_watch_list": "watchRef",
    "oa_certificate_search": "candidateRef",
    "oa_meeting_room_my_applications_list": "applicationRef",
}
LAYOUTS = {
    **{key: ("OA 历史", "title sender date initiated_at processed_at workflow_state_text") for key in HISTORY},
    "agentbridge_business_watch_list": ("我的关注", "title watchCode state version"),
    "oa_certificate_search": ("OA 证照", "title filename document_type requested_version certificateCode"),
    "oa_meeting_room_my_applications_list": ("会议室申请", "room_name meeting_name start_time end_time audit_status_label"),
    **{key: (name, "title sender date read") for key, name in WORKFLOWS.items()},
    "smartlight_alarm_list": ("照明 RTU 告警", "device type occurredAt stateLabel message"),
    "smartlight_lamp_alarm_list": ("单灯告警", "lampPost lamp alarmType occurredAt stateLabel"),
    "smartlight_rtu_status_list": ("照明 RTU 状态", "name code model state"),
    "taihua_project_search": ("泰华项目", "name code status"),
    "taihua_work_log_my_list": ("泰华本人日志", "logDate projectName hours content"),
    "taihua_work_log_team_list": ("泰华团队日志", "fullname logDate projectName hours content"),
    "yuque_document_search": ("语雀文档", "title book.name updatedAt"),
    "yuque_public_books_list": ("语雀知识库", "name description"),
    DATABASE: ("可用数据库", "name capabilities"),
    PLAN: ("任务计划", "kind capabilityName state errorCode"),
    catalog.CATALOG: ("可用业务助手", "name version profiles"),
    catalog.DETAIL: ("助手可选来源", "name source_id profile"),
    DRAFTS: ("本人助手草稿", "name revision state"),
    SAMPLES: ("草稿试用", "profile revision status prompt finished_at"),
    FEEDBACK: ("试用反馈", "profile version rating prompt comment"),
}


OA_COLUMNS = {"title": "标题", "sender": "发起人", "date": "日期", "read": "已读状态",
              "initiated_at": "发起时间", "processed_at": "处理时间", "workflow_state_text": "流程状态"}
FORMAT = {"columns", "groupBy", "fullTitle"}


def unformatted_read(key):
    """Business data without a direct table, including single-call OA reads."""
    from . import conversation_tool_database as database, conversation_tool_field as field
    from . import conversation_tool_oa as oa, conversation_tool_yuque as yuque
    return key not in LAYOUTS and (key in oa._READS or key in field._READS or key in yuque._READS
                                   or key in (database.EXECUTE, "analyze_results"))


def fields(key):
    from . import conversation_tool_proposal as forms, conversation_tool_plans as plans
    from . import conversation_tool_authoring as authoring
    if key in forms.KEYS or key in (plans.PREPARE, plans.SELECTED_PREPARE, authoring.SUBMIT, authoring.evaluations.GENERATE):
        return {"display": dict(type="string", enum=["card"], description="出卡即结束本轮")}
    if unformatted_read(key):
        return {"display": dict(type="string", enum=["context"])}
    if key not in LAYOUTS and key != "read_result":
        return {}
    spec = {"display": dict(type="string", enum=["list"], description="固定表格，定制勿传")}
    if key in LAYOUTS:
        spec["display"] = dict(type="string", enum=["data", "context", "list"])
        if key in CATALOGS:
            spec["onlyResult"] = dict(type="boolean", description="仅当本轮只要这一份目录，配合 list 立即终答。多份勿传。")
        if key == "oa_workflow_pending_list":
            spec["display"]["description"] = "固定表格，定制勿传"
    if key == "read_result" or key in HISTORY:
        spec["positions"] = dict(type="array", items=dict(type="integer", minimum=1),
                                 uniqueItems=True, minItems=1, maxItems=100,
                                 description="display=list 展示顺序，源行号从 1 起")
    if key == "read_result":
        spec.update(columns=dict(type="array", items=dict(type="string", enum=list(OA_COLUMNS)), minItems=1,
                                 maxItems=len(OA_COLUMNS), uniqueItems=True, description="OA 流程列，必含 title，自动编号"),
                    fullTitle=dict(type="boolean"), groupBy=dict(type="string", enum=["sender", "date", "read"]))
    return spec


def arguments(call):
    args = call["args"]
    key = call["key"]
    if "onlyResult" in args and (key not in CATALOGS or args.get("display") != "list"
                                 or type(args["onlyResult"]) is not bool):
        raise ValueError
    if key == "read_result" and FORMAT & args.keys() and args.get("display") != "list":
        raise ValueError
    if "display" not in args and not ((key == "read_result" or key in HISTORY) and "positions" in args):
        return args
    allowed = fields(key)
    if not allowed or args.get("display") not in allowed["display"]["enum"]:
        raise ValueError
    if key == "database_execute":
        from .conversation_tool_database import READS
        if args.get("capability") not in READS:
            raise ValueError
    if args["display"] == "card" and args.get("mode", "prepare") != "prepare":
        raise ValueError
    if key == "read_result" or key in HISTORY:
        if {"offset", "fields"} & args.keys() or "positions" in args and args["display"] != "list":
            raise ValueError
        positions = args.get("positions", [])
        if "positions" in args and (not isinstance(positions, list) or not 1 <= len(positions) <= 100
                or any(type(i) is not int or i < 1 for i in positions) or len(set(positions)) != len(positions)):
            raise ValueError
    return {k: v for k, v in args.items() if k not in allowed}


def _rows(key, result):
    if key == SAMPLES:
        return result.get("tests")
    if key == FEEDBACK:
        return result.get("feedback")
    if key == DATABASE:
        return result.get("sources")
    if key == PLAN:
        plan = result.get("plan", {})
        return None if "savedResult" in plan else plan.get("steps")
    return result.get("items")


def _selection(state, args):
    ref = args["resultRef"]
    entry = state.get("resultIndex", {}).get(ref, {})
    key = entry.get("source")
    if (key not in LAYOUTS or ref not in state["refs"] or entry.get("continuationPage")
            or entry.get("historical") and not entry.get("displayedRows")):
        raise ValueError
    if FORMAT & args.keys():
        columns = args.get("columns", ["title"])
        if (key not in HISTORY and key not in WORKFLOWS or not isinstance(columns, list)
                or not all(isinstance(c, str) for c in columns) or "title" not in columns
                or len(set(columns)) != len(columns) or set(columns) - set(LAYOUTS[key][1].split())
                or type(args.get("fullTitle", True)) is not bool
                or "groupBy" in args and ("columns" not in args or args["groupBy"] not in columns
                                          or args["groupBy"] not in ("sender", "date", "read"))):
            raise ValueError
    result = json.loads(state["refs"][ref])
    rows = _rows(key, result.get("result", result))
    if not isinstance(rows, list) or any(i > len(rows) for i in args.get("positions", ())):
        raise ValueError
    return key, result


def continuation_page(args):
    return bool(args.get("after_source_id") or args.get("cursorRef"))


def validate(state, call, count):
    if "display" in call["args"]:
        # Never consume an explicit row projection as an ordinary unfiltered read.
        projection = ("positions" in call["args"] or FORMAT & call["args"].keys())
        if projection and (count != 1 or state["private"].get("groupedLists")):
            raise ValueError
        if "display" not in state["index"][call["key"]]["parameters"]["properties"]:
            raise ValueError
        if call["key"] == "read_result":
            _selection(state, call["args"])
        if call["args"]["display"] == "card" and (
                state.get("limits", {}).get("previewOnly") or state.get("limits", {}).get("noFetch")):
            raise ValueError


def ready_card(db, turn, calls, outputs):
    """Only end a group when every requested result is a ready terminal card."""
    if not calls or any(c["args"].get("display") != "card" for c in calls):
        return
    replies = [_card_reply(db, turn, c, o) for c, o in zip(calls, outputs, strict=True)]
    if all(replies):
        return replies[0] if len(replies) == 1 else "\n".join(
            f"{index}. {text}" for index, text in enumerate(replies, 1))


def _card_reply(db, turn, call, output):
    action = db.execute("""SELECT kind,task_id,interaction_id,expires FROM conversation_actions
        WHERE turn=? AND call_id=? AND state='waiting' AND item=0""",
        (turn, catalog.digest(call["callId"]))).fetchone()
    if not action or action["expires"] <= time.time():
        return
    from . import conversation_tool_proposal as forms
    from .conversation_task_import import label
    if action["kind"] == "confirm" and output.get("status") == "confirmation_required":
        if call["key"] in forms.KEYS:
            name = label(forms.KEYS[call["key"]])
            return f"确认项 · {name}。打开业务页面可能改变草稿，请在工作台核对并确认。尚未提交。"
        from . import conversation_tool_authoring as authoring, conversation_tool_plans as plans
        name = {plans.PREPARE: "启动任务计划", plans.SELECTED_PREPARE: "按所选事项启动任务计划",
                 authoring.SUBMIT: "送审助手草稿", authoring.evaluations.GENERATE: "生成私有助手草稿"}.get(call["key"])
        if name:
            return f"确认项 · {name}。请在工作台核对范围和影响，确认后才会执行。"
    if (action["kind"] == "card" and output.get("status") == "succeeded"
            and output.get("result", {}).get("cardPrepared") is True
            and db.execute("""SELECT 1 FROM agent_tasks WHERE task_id=?
                AND current_interaction_id=? AND status='waiting_user'""",
                (action["task_id"], action["interaction_id"])).fetchone()):
        if call["key"] in forms.KEYS:
            return f"核对卡 · {label(forms.KEYS[call['key']])}。尚未提交，请打开原卡核对。"


def _cell(row, key, *, full=False):
    value = row
    for name in key.split("."):
        value = value.get(name) if isinstance(value, dict) else None
    if key == "read":
        return ("已读" if value else "未读") if type(value) is bool else ""
    if key == "capabilities" and isinstance(value, list):
        return f"{len(value)} 项能力"
    if key == "profiles" and isinstance(value, list):
        value = "、".join(p for p in value if isinstance(p, str))
    if type(value) not in (str, int, float):
        return ""
    text = " ".join(str(value).split())
    if (not text or not catalog.public_mirror_text(text) or "://" in text
            or any(h in text for h in ("[[AGENTBRIDGE", "rowRef", "resultRef", "listRef"))):
        if text:
            raise ValueError
        return ""
    # Source content cannot introduce new table rows, links or formatting.
    text = text.translate(str.maketrans("|<>[]*_`~\\", "｜＜＞［］＊＿｀～＼"))
    if not full and key in ("title", "content", "message", "prompt", "comment") and len(text) > 36:
        text = text[:28] + "…" + text[-7:]
    return text + (" 小时" if key == "hours" else "")


def table(rows, positions, fields, args):
    """Render only projected columns. Group order follows the first selected row of each group."""
    columns = args.get("columns")
    group = args.get("groupBy")
    groups = {}
    for i in positions:
        name = _cell(rows[i - 1], group) if group else None
        groups.setdefault(name, []).append(i)
    labels = ["序号", *([OA_COLUMNS[c] for c in columns] if columns else ["摘要"])]
    lines, order = [], []
    for name, indices in groups.items():
        if group:
            lines.extend(["", OA_COLUMNS[group] + " · " + (name or "未提供")])
        lines.extend(["", "| " + " | ".join(labels) + " |", "|" + " --- |" * len(labels)])
        for i in indices:
            cells = [_cell(rows[i - 1], field, full=field == "title" and args.get("fullTitle", bool(columns)))
                     for field in (columns or fields.split())]
            if not any(cells) or columns and not cells[columns.index("title")]:
                raise ValueError
            summary = " | ".join(cells) if columns else " · ".join(filter(None, cells))
            order.append(i)
            lines.append(f"| {len(order)} | {summary} |")
    return lines, order


def _scope(key, result, rows, *, selected=False):
    n = len(rows)
    if result.get("offset") or result.get("page") not in (None, 0, 1):
        return
    if key in HISTORY:
        # A continuation can finish scanning without ever having delivered a page.
        # Neither a scan in progress nor the last slice of a longer list proves order.
        delivery = result.get("delivery", {})
        coverage = result.get("coverage", {})
        list_only = coverage.get("details_scope") == "list_only" and result.get("mayMarkRead") is False
        if (result.get("state") != "complete" or coverage.get("status") != "complete"
                or coverage.get("scan_complete") is not True or not list_only and coverage.get("details_complete") is not True
                or delivery.get("offset") != 0 or delivery.get("complete") is not True
                or result.get("has_more") is not False or result.get("cursorRef") or result.get("truncated")
                or result.get("total") != n or result.get("selection", {}).get("selection_complete") is False
                or any(not row.get("rowRef") or not row.get("title") for row in rows)):
            return
        name = {"sent": "已发", "done": "已办"}[result["collection"]]
        if list_only:
            name += "（仅列表，未核验详情）"
        dates = result.get("temporal", {}).get("absoluteRange", {})
        period = " 至 ".join(filter(None, (_cell(dates, k) for k in ("start", "end"))))
        return " · ".join(filter(None, (name, period)))
    if key in WORKFLOWS:
        scope = result.get("scope", {})
        coverage = result.get("coverage", {})
        if scope.get("complete", coverage.get("status") == "complete") is not True:
            if selected and n and scope.get("fetched") and scope.get("missing"):
                return f"已取 {scope['fetched']} 项，尚缺 {scope['missing']} 项，暂不能办理"
            return
        if (coverage.get("hasMore") or coverage.get("matchedCount", n) != n
                or result.get("truncated") or result.get("has_more")):
            return
        dates = scope.get("requestedRange") or coverage.get("requestedRange")
        if dates:
            return " 至 ".join(filter(None, (_cell(dates, k) for k in ("start", "end"))))
    elif key == catalog.DETAIL:
        if not rows:
            return
        return _cell(result["item"], "name")
    elif key in {SAMPLES, FEEDBACK}:
        if not rows:
            return
        return _cell(result, "name")
    elif key == PLAN:
        if not result.get("plan", {}).get("state"):
            return
        return "计划状态 " + _cell(result["plan"], "state")
    elif key in {"oa_certificate_search", "oa_meeting_room_my_applications_list"}:
        if (result.get("ambiguous_queries") or result.get("inaccessible_count") or result.get("unmatched_queries")
                or result.get("total", n) != n or result.get("coverage", {}).get("status", "complete") != "complete"):
            return
    elif key not in {catalog.CATALOG, DRAFTS, DATABASE, "taihua_project_search"}:
        coverage = result.get("coverage") or {}
        # A complete first page can be ordered and acknowledged independently.
        # Never give unseen pages or the adapter's tie probe a display position.
        total = result.get("total")
        if (key == "smartlight_alarm_list" and result.get("alarmSource") == "rtu"
                and result.get("page") == 1 and n > 0 and result.get("count") == result.get("size") == n
                and isinstance(coverage, dict) and coverage.get("dateScope") == "returned_page"
                and coverage.get("complete") is False and coverage.get("status") == "partial"
                and all(coverage.get(k) == n for k in ("matchedCount", "scannedCount", "parseableCount"))
                and type(total) is int and total > n and not result.get("partial") and not result.get("truncated")
                and not any(result.get(k) is False for k in ("hasMore", "has_more"))):
            return f"仅含首页 {n} 项，来源共 {total} 项"
        if isinstance(coverage, dict) and coverage.get("complete") is False:
            return
        if (result.get("total") != n and (result.get("total") is not None
                or result.get("hasMore") is not False and not (isinstance(coverage, dict) and coverage.get("complete")))):
            return
    if result.get("hasMore") or result.get("has_more") or result.get("truncated"):
        return
    if result.get("count", n) != n and key not in WORKFLOWS:
        return
    dates = result.get("dateRange") or result
    return " 至 ".join(filter(None, (_cell(dates, k) for k in ("startDate", "endDate"))))


def _scope_id(call):
    from .conversation_tool_scope import adapter_args
    return catalog.digest([call["key"], adapter_args(call)])


def remember_table(state, call, output, ref):
    """Track successful primary results. Refreshes replace only the same query."""
    key = call["key"]
    if key not in LAYOUTS or call["args"].get("display") == "context":
        return
    result = output.get("result", output)
    rows = _rows(key, result)
    if not isinstance(rows, list) or (key in HISTORY and not rows and result.get("cursorRef")):
        return
    state["private"].setdefault("deliveryTables", {})[_scope_id(call)] = ref


def remember_grouped_lists(state, calls, outputs):
    """A table receipt cannot also deliver a different table or a non-table answer."""
    private = state["private"]
    if private.get("groupedLists"):
        return
    # Some reads (e.g. a short OA detail) don't need a resultRef. Record
    # their delivery obligation independently of paging and cache storage.
    for call, output in zip(calls, outputs, strict=True):
        if (unformatted_read(call["key"]) and call["args"].get("display") != "context"
                and output.get("status") == "succeeded"):
            private["unformattedResult"] = True
    tables = [c for c in calls if (c["key"] in LAYOUTS or c["key"] == "read_result")
              and c["args"].get("display") != "context"]
    if not any(c["args"].get("display") == "list" for c in tables):
        return
    if len(tables) == 1 and not private.get("unformattedResult"):
        call, = tables
        pending = private.get("deliveryTables", {})
        if call["key"] == "read_result":
            if all(ref == call["args"].get("resultRef") for ref in pending.values()):
                return
        elif not pending or set(pending) == {_scope_id(call)}:
            return
    private["groupedLists"] = True
    state["view"]["system"] += (
        "\n多份结果未直接展示。请依据前后各项结果自行合答，说明未取得的部分。"
        "本轮后续 display=list 也只返回数据，勿重复调用来展示单表。")


def prepare(state, calls, outputs):
    """Only present verified rows with an explicit, bounded scope."""
    if (len(calls) != 1 or calls[0]["args"].get("display") != "list" or state.get("analysis")
            or state["private"].get("groupedLists") or state.get("pendingReads")
            or state.get("confirmedItem") or state.get("choice")
            or state["private"].get("pendingPreview") or not enabled("presentation-use")):
        return
    call, output = calls[0], outputs[0]
    args, key = call["args"], call["key"]
    # A first lookup cannot tell us whether another directory will follow.
    # Keep the result available for a combined answer or a local read_result.
    if key in CATALOGS and args.get("onlyResult") is not True:
        return
    if output.get("status", "succeeded") != "succeeded" or (key not in HISTORY and continuation_page(args)):
        return
    try:
        if key == "read_result":
            key, output = _selection(state, args)
        result = output.get("result", output)
        rows = _rows(key, result)
        if not isinstance(rows, list) or len(rows) > 100 or not all(isinstance(r, dict) for r in rows):
            return
        scope = _scope(key, result, rows, selected=call["key"] == "read_result")
        if scope is None:
            return
        positions = args.get("positions", list(range(1, len(rows) + 1)))
        if key in HISTORY and (any(i > len(rows) for i in positions) or any(
                row["rowRef"] not in state["private"].get("oa", {}) for row in rows)):
            return
        name, columns = LAYOUTS[key]
        heading = f"{name} · 清单 {len(rows)} 项"
        if scope:
            heading += " · " + scope
        if len(positions) != len(rows):
            heading += f" · 展示 {len(positions)} 项"
        lines, positions = table(rows, positions, columns, args)
        text = "\n".join([heading, *lines])
        if not catalog.public_mirror_text(text, maximum=12000) or catalog.statement(text):
            return
        proof = dict(key=key, positions=positions, answer=catalog.digest(text))
        if key in DIRECTORY:
            proof["entries"] = [dict(sourcePosition=i, displayPosition=number,
                                     **{k: rows[i-1][k] for k in DIRECTORY[key] if k in rows[i-1]})
                                for number, i in enumerate(positions, 1)]
            if key == PLAN:
                proof["plan"] = {k: result["plan"][k] for k in ("planId", "revision") if k in result["plan"]}
            elif key in {SAMPLES, FEEDBACK}:
                proof["draft"] = {k: result[k] for k in ("draft_id", "skill_id", "revision") if k in result}
                if key == FEEDBACK:
                    verified = state["private"]["feedbackEvidence"]
                    proof["feedbackEvidence"] = {e["feedback_id"]: verified[e["feedback_id"]] for e in proof["entries"]}
        if key in WORKFLOWS and rows:
            refs = [row["rowRef"] for row in rows]
            sources = [ref for ref, view in state["private"].get("workflowLists", {}).items()
                       if view["key"] == key and [r["rowRef"] for r in view["rows"]] == refs
                       and view["expires"] > time.time()
                       and ref not in state["private"].get("supersededLists", {})
                       and ref not in state["private"].get("refreshingLists", {})]
            if len(sources) == 1:
                proof["workflow"] = sources[0]
            elif (key == "oa_workflow_pending_list" or sources or
                  not all(ref in state["private"].get("oa", {}) for ref in refs)):
                return
            proof["rowRefs"] = [refs[i-1] for i in positions]
        elif key in HISTORY:
            # Preserve display positions even where OA issued no checkable target.
            refs = [rows[i-1]["rowRef"] for i in positions]
            proof["rowRefs"] = [r if state["private"]["oa"][r].get("target_ref") else None for r in refs]
        elif key in ROW_REFS:
            proof["rowRefs"] = [rows[i-1].get(ROW_REFS[key]) for i in positions]
        valid_refs = [r for r in proof.get("rowRefs", ()) if r]
        if len(set(valid_refs)) != len(valid_refs):
            return
        return text, proof
    except (ValueError, KeyError, TypeError, IndexError):
        return


# Local directories have no downstream result version. Bind their identities
# to the signed turn and its exact current authorization, never to a title.
DIRECTORY = {
    catalog.CATALOG: ("id", "name", "version", "profiles"),
    catalog.DETAIL: ("skill_id", "version", "profile", "source_id", "name"),
    DRAFTS: ("draft_id", "skill_id", "revision", "name", "state"),
    SAMPLES: ("test_id", "profile", "status", "revision", "version"),
    FEEDBACK: ("feedback_id", "test_id", "profile", "revision", "version"),
    DATABASE: ("source_id", "name"),
    PLAN: ("stepKey", "ordinal", "state"),
}


def restore_directory(db, service, row, state, audience):
    from . import conversation_context as context, conversation_compaction as compact
    from . import conversation_tool_continuation as prior
    if not audience or state.get("limits", {}).get("noHistory") or state.get("confirmedItem"):
        return
    parent = (context.source(db, row, context.previous_ticket(row))
              if row["context"].get("selected") else prior.previous(db, row))
    if (not parent or parent["state"] != "answered" or not db.execute(
            f"""SELECT 1 FROM conversation_dependencies d JOIN conversation_tool_calls c ON c.turn=d.source
            WHERE d.turn=? AND d.source=? AND d.digest=? AND c.name IN ({','.join('?' for _ in DIRECTORY)})""",
            (row["id"], parent["id"], compact._hash(parent), *DIRECTORY)).fetchone()):
        return
    value = prior.load(db, service, row, parent, audience, historical=True)
    proof = (value or {}).get("displayReceipt", {})
    key = proof.get("key")
    if (not proof.get("entries") or key not in DIRECTORY or key not in audience["keys"]
            or proof.get("answer") != value["answer"]):
        return
    hint = dict(source=key, items=proof["entries"])
    if key == PLAN:
        hint.update(proof["plan"])
    if key in {SAMPLES, FEEDBACK}:
        hint.update(proof["draft"])
    if key == SAMPLES:
        from . import conversation_tool_skill_choices as choices
        # Reissue turn-local handles from the signed order. The feedback
        # operation rechecks the owner's reported test, profile and revision.
        restored = {}
        hint["items"] = [choices.sample(restored, proof["draft"], dict(entry)) for entry in hint["items"]]
    suffix = "\n原端已展示的目录或计划，按 displayPosition 定位，仅代表该次查询。\n" + catalog.encode(hint).decode()
    if len(suffix.encode()) > min(16384, state["budget"] // 4):
        return
    binding = dict(prior.proof(db, parent, value), historical=True)
    prior.validate(db, service, row, binding)
    private = state["private"]
    if key == catalog.DETAIL:
        private["methodSources"] = hint["items"]
    elif key == catalog.CATALOG:
        private["displayedMethods"] = hint["items"]
    elif key == SAMPLES:
        private.setdefault("sampleChoices", {}).update(restored.get("sampleChoices", {}))
    elif key == FEEDBACK:
        private.setdefault("feedbackEvidence", {}).update(proof["feedbackEvidence"])
    private.setdefault("historyProofs", {})[parent["id"]] = binding
    private["resumeExpiry"] = min(value["expires"], private.get("resumeExpiry", float("inf")))
    state["view"]["system"] += suffix
