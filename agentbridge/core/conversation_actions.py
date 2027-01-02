"""Native actions survive the run. Only a signed owner decision can consume a proposal."""
from datetime import datetime
import time
from uuid import uuid4

from . import conversation_tool_store as store, conversation_tool_catalog as catalog
from .commit_notifications import mark_transaction_change
from .store_transactions import store_transaction


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS conversation_actions(action_id TEXT NOT NULL PRIMARY KEY, turn TEXT NOT NULL REFERENCES conversation_turns(id),
          call_id TEXT NOT NULL, item INTEGER NOT NULL CHECK(item>=0),
          kind TEXT NOT NULL, request_hash TEXT NOT NULL, state TEXT NOT NULL,
          sealed BLOB, expires REAL NOT NULL,
          task_id TEXT REFERENCES agent_tasks(task_id), interaction_id TEXT REFERENCES interactions(interaction_id),
          revision INTEGER NOT NULL CHECK(revision>0), created REAL NOT NULL, updated REAL NOT NULL,
          UNIQUE(turn,call_id,item),
          FOREIGN KEY(turn,call_id) REFERENCES conversation_tool_calls(turn,call_id)
        );
        CREATE INDEX IF NOT EXISTS ca_task ON conversation_actions(task_id,interaction_id);
        CREATE INDEX IF NOT EXISTS ca_expiry ON conversation_actions(expires);
        CREATE TABLE IF NOT EXISTS conversation_effects(
          effect_id TEXT NOT NULL PRIMARY KEY,
          action_id TEXT REFERENCES conversation_actions(action_id) ON DELETE SET NULL,
          subject TEXT NOT NULL, intent_key TEXT NOT NULL, kind TEXT NOT NULL,
          plan_hash TEXT NOT NULL, operation_id TEXT REFERENCES operations(operation_id),
          state TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL,
          UNIQUE(subject,intent_key)
        );
        CREATE INDEX IF NOT EXISTS ce_action ON conversation_effects(action_id);
        CREATE INDEX IF NOT EXISTS ce_reconcile ON conversation_effects(state,updated);
        CREATE TABLE IF NOT EXISTS conversation_item_receipts(
          action_id TEXT NOT NULL REFERENCES conversation_actions(action_id) ON DELETE CASCADE,
          turn TEXT NOT NULL REFERENCES conversation_turns(id),
          endpoint TEXT NOT NULL, generation TEXT NOT NULL,
          position INTEGER NOT NULL CHECK(position>=0), revision INTEGER NOT NULL,
          kind TEXT NOT NULL, digest TEXT NOT NULL, proof TEXT NOT NULL, state TEXT NOT NULL,
          file_id TEXT REFERENCES conversation_tool_files(id) ON DELETE SET NULL,
          delivery_id TEXT UNIQUE REFERENCES telegram_notification_deliveries(delivery_id) ON DELETE SET NULL,
          message_id INTEGER, expires REAL NOT NULL, updated REAL NOT NULL,
          PRIMARY KEY(turn,endpoint,generation,position,revision),
          UNIQUE(action_id,turn,endpoint,generation,kind,revision)
        );
        CREATE INDEX IF NOT EXISTS cir_file ON conversation_item_receipts(file_id,endpoint,generation);
        CREATE INDEX IF NOT EXISTS cir_pending ON conversation_item_receipts(state,expires);
        CREATE UNIQUE INDEX IF NOT EXISTS cir_message ON conversation_item_receipts(endpoint,generation,message_id)
          WHERE message_id>0;
    """)


def rows(db, turn):
    # Additional files from a later confirmation cannot renumber a sibling.
    return list(db.execute("""SELECT a.*,v.sealed AS output,(c.step-1)*1000000+c.ordinal*1000+a.item AS position
        FROM conversation_actions a JOIN conversation_tool_calls c USING(turn,call_id)
        LEFT JOIN conversation_result_versions v ON v.turn=a.turn AND v.call_id=a.call_id
          AND v.result_id=a.action_id AND v.version=a.revision AND v.slot=1
        WHERE a.turn=? ORDER BY c.step,c.ordinal,a.item""", (turn,)))


def ensure_receipt(db, action, endpoint, generation, *, file_id=None, delivery_id=None, proof=None):
    aid, tid, rev = action["action_id"], action["turn"], action["revision"]
    if not db.execute("SELECT 1 FROM conversation_actions WHERE action_id=? AND turn=? AND revision=?",
                      (aid, tid, rev)).fetchone():
        raise PermissionError
    if action["kind"] == "file" and not file_id:
        linked = db.execute("""SELECT file_id FROM conversation_item_receipts WHERE action_id=?
                              AND revision=? AND file_id IS NOT NULL""", (aid, rev)).fetchone()
        if not linked:
            raise PermissionError
        file_id = linked[0]
    key = tid, endpoint, str(generation), action["position"], rev
    digest = catalog.digest([aid, action["kind"], action["request_hash"], action["interaction_id"], file_id])
    proof = proof or catalog.digest([key, digest])
    db.execute("""INSERT INTO conversation_item_receipts VALUES(?,?,?,?,?,?,?,?,?,'pending',?,?,NULL,?,?)
        ON CONFLICT(turn,endpoint,generation,position,revision) DO NOTHING""",
        (aid, *key, action["kind"], digest, proof, file_id, delivery_id, action["expires"], time.time()))
    entry = db.execute("""SELECT * FROM conversation_item_receipts WHERE turn=? AND endpoint=?
                       AND generation=? AND position=? AND revision=?""", key).fetchone()
    if delivery_id and not entry["delivery_id"]:
        entry = db.execute("""UPDATE conversation_item_receipts SET delivery_id=? WHERE turn=? AND endpoint=?
                           AND generation=? AND position=? AND revision=? RETURNING *""", (delivery_id, *key)).fetchone()
    if (entry["digest"] != digest or entry["proof"] != proof or delivery_id and entry["delivery_id"] != delivery_id):
        raise PermissionError
    return entry


def bind_task(db, action_id, task_id, interaction_id, *, kind="card"):
    if kind not in ("card", "login"):
        raise PermissionError
    deadline, = db.execute("""SELECT i.expires_at FROM interactions i JOIN agent_tasks t
        ON i.user_subject=t.user_subject AND t.current_interaction_id=i.interaction_id
        WHERE i.interaction_id=? AND t.task_id=?""", (interaction_id, task_id)).fetchone()
    expires = datetime.fromisoformat(deadline).timestamp()
    if not db.execute("""UPDATE conversation_actions SET task_id=?,interaction_id=?,kind=?,state='waiting',expires=?,
            sealed=NULL,revision=revision+1,updated=? WHERE action_id=? AND state IN ('reserved','executing')
            AND (task_id IS NULL OR task_id=?)""", (task_id, interaction_id, kind, expires, time.time(), action_id, task_id)).rowcount:
        raise PermissionError
    if kind == "card":
        linked = db.execute("""SELECT t.*, c.name AS tool_name FROM conversation_actions a
            JOIN conversation_turns t ON t.id=a.turn
            JOIN conversation_tool_calls c ON c.turn=a.turn AND c.call_id=a.call_id
            WHERE a.action_id=?""", (action_id,)).fetchone()
        if linked and linked["tool_name"].startswith("oa_") and linked["tool_name"].endswith("_prepare"):
            from .conversation_directory import record_topic
            record_topic(db, linked, linked["tool_name"])
    answered = db.execute("""SELECT t.id FROM conversation_actions a JOIN conversation_turns t ON t.id=a.turn
            WHERE a.action_id=? AND t.state='answered' AND t.channel IN ('telegram','web')""", (action_id,)).fetchone()
    if answered:
        from . import conversation_notifications
        conversation_notifications.answered(db, answered[0])


def discard_releases(db, now, *, ref=None):
    """Discard unclaimed page contents without touching consumed decisions."""
    match = "a.expires<=?"
    params = (now,)
    if ref is not None:
        # Older unclaimed releases lack the attachment map. Invalidate those
        # only within this file's conversation and epoch.
        match = """EXISTS (SELECT 1 FROM conversation_turn_contexts x
            JOIN conversation_turns t ON t.id=x.turn JOIN conversation_media_refs m
            ON t.subject=m.subject AND t.conversation=m.conversation AND t.epoch=m.epoch
            WHERE t.id=a.turn AND m.id=? AND (json_extract(x.options,'$.releasedRefs.'||a.action_id) IS NULL
            OR m.id IN (SELECT value FROM json_each(x.options,'$.releasedRefs.'||a.action_id))))"""
        params = (ref,)
    db.execute(f"""UPDATE conversation_actions AS a
        SET sealed=NULL,state='expired',revision=revision+1,updated=?
        WHERE a.state='completed' AND a.kind='confirm' AND a.sealed IS NOT NULL AND {match}
        AND EXISTS (SELECT 1 FROM conversation_tool_calls c
          WHERE c.turn=a.turn AND c.call_id=a.call_id AND c.name='inspect_material')""", (now, *params))


def expire(db, now):
    discard_releases(db, now)
    # Bound cards have no sealed proposal. Reconcile older missed expiration
    # events from the task ledger without creating notifications or commands.
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='agent_tasks'").fetchone():
        db.execute("""UPDATE conversation_actions SET state='expired',updated=?
            WHERE state='waiting' AND kind IN ('card','login') AND expires<=?
            AND EXISTS(SELECT 1 FROM agent_tasks t WHERE t.task_id=conversation_actions.task_id
                       AND t.status='expired')""", (now, now))
    # A crash after consumption cannot reopen a proposal. Keep only reconciliation evidence.
    db.execute("""UPDATE conversation_effects SET state='unknown',updated=? WHERE state='executing'
        AND operation_id IS NULL AND action_id IN (SELECT action_id FROM conversation_actions WHERE expires<=?)""",
        (now, now))
    db.execute("""UPDATE conversation_actions SET sealed=NULL,revision=revision+1,updated=?,
        state=CASE state WHEN 'executing' THEN 'unknown' ELSE 'expired' END
        WHERE expires<=? AND sealed IS NOT NULL AND state IN ('waiting','executing')""", (now, now))
    db.execute("""UPDATE conversation_item_receipts SET state='expired',updated=?
        WHERE state='pending' AND expires<=?""", (now, now))


def erase(db, cid):
    turns = "SELECT id FROM conversation_turns WHERE conversation=?"
    ids = "SELECT action_id FROM conversation_actions WHERE turn IN (" + turns + ")"
    db.execute("""UPDATE conversation_turns SET state='stopped'
                  WHERE conversation=? AND state IN ('running','queued')""", (cid,))
    # The standalone workspace can open legacy plain turns without the task database.
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='telegram_notification_deliveries'").fetchone():
        db.execute(f"DELETE FROM conversation_result_versions WHERE turn IN ({turns})", (cid,))
        return
    db.execute(f"""UPDATE telegram_notification_deliveries SET state=CASE state WHEN 'sending'
        THEN 'unknown' ELSE 'revoked' END WHERE task_id IN (SELECT task_id FROM conversation_actions
        WHERE turn IN ({turns})) AND state IN ('pending','queued','leased','sending','retry_wait','awaiting_card_receipt')""", (cid,))
    db.execute(f"DELETE FROM conversation_tool_files WHERE turn IN ({turns})", (cid,))
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='workspace_media_deliveries'").fetchone():
        for table in ("workspace_media_deliveries", "workspace_query_destinations"):
            db.execute(f"""DELETE FROM {table} WHERE question_id IN (SELECT 'original:'||action_id
                FROM conversation_actions WHERE turn IN ({turns})
                UNION SELECT 'toolfile:'||action_id FROM conversation_actions WHERE turn IN ({turns}))""", (cid, cid))
    db.execute(f"DELETE FROM conversation_item_receipts WHERE turn IN ({turns}) OR action_id IN ({ids})", (cid, cid))
    db.execute(f"""UPDATE conversation_effects SET action_id=NULL, state=CASE WHEN state='executing'
        THEN 'unknown' ELSE state END WHERE action_id IN ({ids})""", (cid,))
    db.execute(f"DELETE FROM conversation_actions WHERE turn IN ({turns})", (cid,))
    db.execute(f"DELETE FROM conversation_result_versions WHERE turn IN ({turns})", (cid,))


def _confirmation_hash(payload):
    # Bind the full displayed scope and consequences for these operations.
    # Pending offers with the old, incomplete proof must be reviewed afresh.
    from . import conversation_tool_authoring as authoring, conversation_tool_plans as plans
    from . import conversation_tool_watches as watches
    key = payload["key"]
    if key == watches.CREATE and ("displayPosition" in payload["args"]
                                  or payload["state"]["private"].get("watchHistoryRows")):
        return catalog.digest(payload)
    if key in (plans.PREPARE, authoring.SUBMIT, authoring.evaluations.GENERATE,
               authoring.evaluations.RETRY, "database_execute", "inspect_material"):
        return catalog.digest(payload)
    return catalog.digest([key, payload["args"]])


def _risk(key, args, state):
    if key == "send_original":
        return "发送完整原件，收件人仅限本人已配对私聊"
    if key == "inspect_material" and state["private"].get("materials"):
        if args.get("purpose") == "internal_read":
            return "允许原模型使用选定材料进行一次内部只读联查"
        return "允许本会话已授权的宿主模型使用指定材料整理本次结果，限一次"
    from . import conversation_tool_proposal as proposal
    from . import conversation_tool_authoring as authoring, conversation_tool_plans as plans
    from . import conversation_tool_watches as watches, conversation_tool_reports as reports

    if key in proposal.KEYS and args["mode"] == "prepare" and not proposal._preview_only(state):
        return "打开 OA 表单可能改变草稿状态，随后仍须核对卡片，不会提交" if proposal.KEYS[key] in proposal.PAGE_FORMS else "card"
    if key == "agentbridge_interaction_get" and "action" in args:
        if args["action"] == "refreshLog":
            return "重查原日 OA 来源并更新日志核对卡，旧卡失效，不提交"
        return "将建议写入指定原卡的意见草稿，不执行审批"
    if state["route"].get("autonomy") and key.endswith("_session_login"):
        return "login"
    if key == "agentbridge_task_cancel":
        return "cancellation"
    if key == plans.SELECTED_PREPARE:
        return "card"
    if key in plans.SINGLE_ONLY:
        return "立即启动持久计划，查询可能标为已读" if key == plans.PREPARE else "取消计划，已执行的步骤无法撤回"
    if key in watches.SINGLE_ONLY and "preview" not in args:
        if key == watches.CREATE:
            return "读取详情可能标为已读，并按所列条件持续检查和通知"
        return "恢复定时检查和通知，可能标为已读" if args["action"] == "resume" else "更改关注状态"
    if key == "database_execute" and args.get("capability") in reports.CAPABILITIES:
        if args["capability"] == reports.DOWNLOAD or reports.mode(state, args) == "reuse":
            return "只领取现有有效报表，不重查，限本人领取"
        return "按所列范围导出，可能重新查询，限本人领取"
    if key in catalog.FILE_KEYS:
        return "按所列版本和范围下载或导出，限本人领取"
    if key in authoring.SINGLE_ONLY and key != authoring.PREVIEW:
        return {
            "submit": "送审所列修订，核对共享范围，不会直接发布", "withdraw": "撤回待审批申请",
            "save": "保存助手草稿", "archive": "归档草稿", "restore": "从旧修订恢复为新修订",
            "export": "导出指定修订，限本人领取", "export_standard": "导出指定修订的标准包，限本人领取",
            "import_standard": "导入标准包为新草稿", "adopt": "采纳生成结果并保存草稿",
            "generate": ("提交生成任务，成功后可能自动更新指定私有草稿" if args.get("draft_id")
                         else "提交生成任务，成功后可能自动新建私有草稿"),
            "cancel_job": "取消指定后台任务", "retry_job": "重新发起后台任务，成功后可能自动新建或更新私有草稿",
            "sample": "隔离试用并记录结果", "evaluate": "启动评测并保存报告", "feedback": "记录评价",
            "save_pending_cases": "保存待测题", "set_regression": "更改回归基线",
            "preferences_set": "修改自动沉淀总开关", "scopes_set": "修改工作台自动沉淀范围",
        }[key.removeprefix(authoring._PREFIX)]


_TOOL_LABELS = {
    "oa_workflow_detail_get": "查看 OA 流程详情",
    "oa_workflow_opinions_list": "查看 OA 审批意见",
    "oa_workflow_opinions_get": "查看 OA 审批意见",
    "oa_workflow_state_get": "查看 OA 流程状态",
    "oa_workflow_attachments_list": "查看 OA 附件列表",
    "oa_workflow_history_query": "查询 OA 历史记录",
    "oa_workflow_history_next": "查询 OA 历史续页",
    "oa_workflow_history_list": "查询 OA 历史记录",
    "oa_workflow_pending_batch_prepare": "准备 OA 批量待办核对卡",
    "oa_missed_punch_approval_batch_prepare": "准备 OA 补签批办核对卡",
    "oa_workflow_pending_prepare": "准备 OA 待办核对卡",
    "oa_workflow_batch_prepare": "准备 OA 批量待办核对卡",
    "oa_business_trip_prepare": "准备 OA 出差申请",
    "oa_business_trip_submit_prepare": "准备 OA 出差提交",
    "oa_leave_prepare": "准备 OA 请假申请",
    "oa_leave_submit_prepare": "准备 OA 请假提交",
    "oa_missed_punch_prepare": "准备 OA 补签申请",
    "oa_addressbook_export": "导出 OA 通讯录",
    "oa_certificate_prepare_download": "下载 OA 证照",
    "oa_certificate_prepare_downloads": "批量下载 OA 证照",
    "oa_certificate_download": "下载 OA 证照",
    "oa_certificates_download": "批量下载 OA 证照",
    "smartlight_report_export": "导出照明报表",
    "database_execute": "数据库报表操作",
    "agentbridge_business_watch_create": "创建业务关注",
    "agentbridge_business_watch_update": "管理业务关注",
    "business_watch_create": "创建业务关注",
    "business_watch_manage": "管理业务关注",
    "agentbridge_task_plan_prepare": "启动持久任务计划",
    "agentbridge_task_plan_cancel": "取消任务计划",
    "agentbridge_interaction_get": "核对卡操作",
    "inspect_material": "授权查看上传材料",
    "send_original": "发送原件到私聊",
}

_FIELD_LABELS = {
    "title": "标题", "name": "名称", "filename": "文件", "date": "日期", "collection": "范围",
    "sender": "发起人", "affair_id": "事项编号", "temporal": "时间范围", "selection": "筛选",
    "delivery": "投递状态", "keyword": "关键词", "limit": "条数上限", "document_type": "证照类型",
    "certificateCode": "证照核对码",
    "requested_version": "版本", "source_id": "数据源", "query_capability": "查询能力",
    "operation": "操作", "scope": "说明", "row_count": "行数", "original_row_count": "原行数",
    "comparison": "对比", "status": "状态", "fileCount": "文件数", "message": "提示",
    "action": "操作", "opinion": "建议意见", "原卡": "原卡", "goal": "目标",
    "queried_at": "查询时间", "partial": "局部结果", "workflow_types": "流程类型", "max_items": "最多条数",
    "text_limit": "每段字数上限", "continueText": "接着读正文",
    "handler": "处理人", "mayMarkRead": "可能标为已读", "source_item": "来源事项",
    "available_count": "可见条数", "has_more": "还有后续结果",
    "count": "数量", "items": "项目", "detail": "详情", "text": "正文", "fields": "字段",
    "textOffset": "起始位置", "textLength": "总字数", "returnedTextLength": "已取字数",
    "textTruncated": "仅含部分正文", "nextTextOffset": "下次读取位置",
    "start_date": "起始日期", "end_date_exclusive": "截止日期（不含）",
    "project_id": "项目编号", "user_id": "人员编号", "department_id": "部门编号",
    "draft_id": "草稿", "expected_revision": "修订版本", "reason": "原因",
}


def _tool_label(key, args=None):
    if key == "database_execute" and isinstance(args, dict):
        cap = args.get("capability")
        if cap == "database.report.export":
            return "导出数据库 CSV"
        if cap == "database.report.download":
            return "领取数据库 CSV"
    if key == "agentbridge_interaction_get" and isinstance(args, dict):
        act = args.get("action")
        if act == "refreshLog":
            return "刷新工作日志核对卡"
        if act == "adoptOpinion":
            return "回填审批意见草稿"
    if key in _TOOL_LABELS:
        return _TOOL_LABELS[key]
    from . import conversation_tool_proposal as proposal
    if key in proposal.PENDING:
        from .conversation_task_import import label
        return "准备 " + label(proposal.PENDING[key])
    if key.startswith(("agentbridge_skill_authoring_", "skill_authoring_")):
        return "助手配置操作"
    return "业务操作"


def _scalar_text(value):
    if value is None:
        return ""
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        parts = [f"〔{n}〕{_scalar_text(v) or '（空）'}" for n, v in enumerate(value, 1)]
        return f"共 {len(value)} 项\n" + "、\n".join(parts) if parts else ""
    if isinstance(value, dict):
        parts = []
        for k, v in value.items():
            rendered = _scalar_text(v)
            if rendered:
                parts.append(f"{_FIELD_LABELS.get(k, k)}：{rendered}")
        return " · ".join(parts)
    return str(value)


def _format_mapping(mapping):
    parts = []
    for k, v in mapping.items():
        if v is None or v == "" or v == [] or v == {}:
            continue
        rendered = _scalar_text(v)
        if rendered:
            parts.append(f"{_FIELD_LABELS.get(k, k)}：{rendered}")
    return " · ".join(parts)


def _format_summary(public, data):
    lines = []
    for item in public:
        if isinstance(item, dict) and (line := _format_mapping(item)):
            lines.append(line)
    if isinstance(data, dict) and (line := _format_mapping(data)):
        lines.append(line)
    elif data:
        lines.append(_scalar_text(data))
    return "\n".join(lines) or "已核对操作范围。"


def _format_result(data):
    if not isinstance(data, dict):
        return _scalar_text(data) or "已完成。"
    lines = []
    for k, v in data.items():
        if v is None or v == "" or v == [] or v == {}:
            continue
        if isinstance(v, list) and v and all(isinstance(i, dict) for i in v):
            preview = []
            for item in v[:5]:
                row_text = _format_mapping(item)
                if row_text:
                    preview.append(row_text)
            if preview:
                extra = f"（共 {len(v)} 项）" if len(v) > 5 else ""
                lines.append(f"{_FIELD_LABELS.get(k, k)}{extra}：" + "；".join(preview))
        else:
            rendered = _scalar_text(v)
            if rendered:
                lines.append(f"{_FIELD_LABELS.get(k, k)}：{rendered}")
    text = "\n".join(lines)
    if len(text) > 1200:
        text = text[:1200].rstrip() + "…"
    return text or "已完成。"


def _oa_labels(data):
    labels = {"sent": "已发", "done": "已办", "pending": "待办", "tracked": "跟踪"}
    data = dict(data)
    if data.get("collection") in labels:
        data["collection"] = labels[data["collection"]]
    temporal = data.get("temporal")
    if isinstance(temporal, dict):
        kinds = {"all": "全部日期", "absolute_range": "指定日期范围"}
        data["temporal"] = {"类型" if k == "kind" else k: kinds.get(v, v) if k == "kind" else v
                            for k, v in temporal.items()}
    return data


def _read_preview(data):
    """Keep the end of the approved text visible on long, locally summarized results."""
    data = _oa_labels(data)
    data.pop("readThrough", None)
    if isinstance(data.get("detail"), dict) and isinstance(data["detail"].get("text"), str):
        detail = data.pop("detail")
        text = detail["text"]
        if len(text) > 680:
            text = text[:340] + "\n…（此处仅展示本次所取内容首尾）…\n" + text[-340:]
        data = {"detail": {"text": text, **{k: v for k, v in detail.items() if k != "text"}}, **data}
    if isinstance(data.get("items"), list):
        data["items"] = [dict({"处理意见": v["opinion"]}, **{k: t for k, t in v.items() if k != "opinion"})
                         if isinstance(v, dict) and "opinion" in v else v for v in data["items"]]
    return data


def _failure_summary(key, output):
    if not isinstance(output, dict):
        return "前置条件未满足，未执行。"
    status = output.get("status")
    if status == "login_required":
        from .conversation_login import SYSTEMS
        label = SYSTEMS.get(catalog.domain(key), "对应系统")
        entry = "请使用安全登录卡" if output.get("loginCardPrepared") else f"请发送“登录{label}”"
        return f"本次未提交。{entry}，登录后重新核对并发起。请勿在对话中输入凭据。"
    for field in ("message", "constraint", "nextStep"):
        val = output.get(field)
        if isinstance(val, str) and val.strip() and "http://" not in val and "https://" not in val:
            return val.strip()[:240]
    if status == "invalid_arguments":
        return "参数校验未通过，未执行。"
    if status == "rejected":
        return "当前条件不允许执行，已拒绝。"
    if status == "unavailable":
        return "原对象或会话状态不可用，请刷新后重试。"
    return "操作未完成，请核对条件后重试。"


def _summary(row, key, args, state, *, overview=None):
    from . import conversation_tool_plans as plans
    from . import conversation_tool_files as files, conversation_tool_oa as oa
    from . import conversation_tool_watches as watches, conversation_tool_authoring as authoring
    # Show resolved business objects, never transport handles or customer credentials.
    objects = []
    if key in (files.ONE, files.MANY):
        objects = files._certificates(state, key, args)[1]
    elif key == watches.CREATE:
        objects = [watches.target(state, args)]
    else:
        private = state["private"]
        for name in ("rowRef", "cursorRef", "watchRef", "departmentRef", "groupRef"):
            if ref := args.get(name):
                for source in (private.get("oa", {}), *private.get("resume", {}).get("oa", {}).values()):
                    if isinstance(source, dict) and ref in source:
                        current = source[ref]
                        objects.append(current)
                        while (parent := current.get("parentRef")) and parent in source and source[parent] not in objects:
                            current = source[parent]
                            objects.append(current)
                        break
    fields = {"title", "date", "collection", "sender", "name", "filename", "requested_version", "document_type",
              "affair_id", "temporal", "selection", "delivery", "keyword", "limit", "certificateCode"}
    public = [{k: v for k, v in obj.items() if k in fields} for obj in objects]
    data = oa._arguments(row, state, key, args) if key == oa._HISTORY else args
    if key == "database_execute":
        from . import conversation_tool_reports as reports
        data = reports.summary(state, args)
    elif key in watches.SINGLE_ONLY:
        data = watches.summary(state, args)
    elif key in authoring.SINGLE_ONLY:
        data = authoring.summary(state, key, args)
    elif key == plans.PREPARE:
        data = plans.summary(row, args)
    if overview is not None and key in (plans.PREPARE, authoring.SUBMIT):
        overview["overview"] = _format_mapping({
            k: f"共 {len(v)} 项" if isinstance(v, list) else v for k, v in data.items()
            if k in {"目标", "目录版本", "步骤", "窗口", "draft_id", "expected_revision", "共享范围"}
        })
    if public:
        data = {k: v for k, v in data.items() if k not in {"candidateRef", "candidateRefs", "rowRef",
                                                           "cursorRef", "watchRef", "departmentRef", "groupRef"}}
    if key in oa._MAY_MARK_READ:
        data = _oa_labels({k: v for k, v in data.items() if k != "readThrough"})
        public = [_oa_labels(v) for v in public]
    return _format_summary(public, data)


def _new(db, row, call_id, kind, status, request_hash, *, item=0, expires=None, aid=None, sealed=None):
    now, aid = time.time(), aid or uuid4().hex
    db.execute("""INSERT INTO conversation_actions VALUES(?,?,?,?,?,?,?,?,?,NULL,NULL,1,?,?)""",
               (aid, row["id"], call_id, item, kind, request_hash, status, sealed, expires or now + 900, now, now))
    return aid


def reserve(db, service, row, state, call, args, token):
    from . import conversation_tool_oa as oa
    key = call["key"]
    if key == oa._NEXT and (stop := oa.history_stop(service, row, state, args)):
        source = oa.results.resolve(state, args["cursorRef"], "cursorRef")
        if prior := source.get("priorRead"):
            # Preserve the original cursor when this endpoint cannot consume it.
            db.execute("""UPDATE conversation_turn_contexts
                SET options=json_set(options,'$.historyReturn',json(?)) WHERE turn=?""",
                (catalog.encode(prior).decode(), row["id"]))
        return stop
    reason = _risk(key, args, state)
    if not reason:
        return
    if key == "database_execute":
        from . import conversation_tool_database as database
        try:
            database.preflight(service, row["subject"], token, row, state, key, args)
        except database.DatabaseRejected as exc:
            return dict(status="rejected", code=str(exc), message=database.reports.MESSAGES.get(str(exc), "原查询不可用。"))
    cid, digest = catalog.digest(call["callId"]), catalog.digest([key, args])
    if reason in ("card", "cancellation", "login"):
        state["actionId"] = _new(db, row, cid, reason, "reserved", digest, expires=time.time() + 86400)
        return
    private = {k: v for k, v in state["private"].items() if k not in {
        "delivery", "historyIndex", "historyResults", "reused", "versions", "readCache"}}
    presentation = {}
    if key in ("inspect_material", "send_original"):
        from . import conversation_tool_materials
        try:
            summary = conversation_tool_materials.freeze(db, service, row, private, args)
        except (KeyError, ValueError, PermissionError):
            return dict(status="unavailable", executed=False, message="核对材料范围、时效和本人配对后重试。")
    elif key == "agentbridge_interaction_get":
        from . import conversation_tool_operations as operations, conversation_opinions
        shown = operations.summary(state, args)
        if args["action"] == "adoptOpinion":
            task_id = state["private"]["taskRefs"][args["taskRef"]][0]
            try:
                proof = conversation_opinions.proposal(db, service, row, token, task_id, args["opinion"], call_id=cid)
            except (ValueError, PermissionError):
                return dict(status="invalid_arguments", executed=False,
                            message="无法确认原卡建议来源或草稿版本，未覆盖意见。请回原卡核对。")
            if proof["comparisonOnly"]:
                # A private comparison has no confirmation button or execution payload.
                aid = uuid4().hex
                notice = dict(summary=f"{proof['summary']} · 仅供对照，已保留原稿，未回填、未提交。\n参考建议：{args['opinion']}")
                _new(db, row, cid, "notice", "waiting", catalog.digest(notice), aid=aid,
                     sealed=store.seal(service, "action/" + aid, notice))
                return dict(status="unavailable", code="opinion_compare_only", executed=False,
                            result=dict(comparisonOnly=True, opinion=args["opinion"], updated=False, submitted=False),
                            message="原卡已有本人保存的内容或无法核实来源。建议仅供对照，保留原稿，由本人在原卡修改。")
            private["adoption"] = proof
            shown = {"原卡": proof["summary"], "opinion": args["opinion"], "后果": shown["后果"]}
        summary = _format_mapping(shown)
    else:
        summary = _summary(row, key, args, state, overview=presentation)
    aid = uuid4().hex
    from . import conversation_oa_pages, conversation_read_groups
    if key == oa._NEXT or key == oa._DETAIL and args.get("continueText"):
        name = "cursorRef" if key == oa._NEXT else "rowRef"
        source = oa.results.resolve(state, args[name], name)
        if key == oa._NEXT and source.get("origin"):
            private["historyOrigin"] = source["origin"]
        if source.get("priorRead"):
            private["priorRead"] = source["priorRead"]
    response = dict(status="confirmation_required", submitted=False, executed=False,
                    nextStep="请本人到原会话工作台核对后确认或拒绝。" + reason + "。")
    if row["channel"] == "telegram" and key in oa._MAY_MARK_READ:
        response["nextStep"] = "请只说明申请的内容及可能标为已读。仅能在工作台原会话确认或拒绝，系统会附入口。"
    if conversation_read_groups.reserve(db, row, state, key, args, aid):
        return response
    if pages := conversation_oa_pages.plan(state, key, args):
        pages["authority"] = catalog.pin(service, row["subject"], token, "oa", row["host"])
        if not pages["authority"]:
            raise PermissionError
        private["oaPages"] = pages
        summary += "\n" + pages["notice"]
    if key in (oa._HISTORY, oa._NEXT):
        limits = service.oa_history_query_service.limits
        calls = pages["calls"] if pages else 1
        summary += (f"\n本次最多扫描 {min(limits.total_rows, calls * limits.call_rows)} 条来源记录，"
                    f"可能打开最多 {min(limits.total_details, calls * limits.call_details)} 条详情核对并标为已读。"
                    "交付条数仅限制返回结果。")
    snapshot = {k: state[k] for k in ("route", "binding", "limits", "bodyHash", "analysisTools", "domain") if k in state}
    snapshot.update(private=private, view=dict(step=state["view"]["step"]))
    payload = dict(reason=reason, summary=summary, key=key, args=args, state=snapshot, **presentation,
                   grant=service.user_grants.get(row["subject"])["revision"])
    _new(db, row, cid, "confirm", "waiting", _confirmation_hash(payload), aid=aid,
         sealed=store.seal(service, "action/" + aid, payload), expires=min(time.time() + 900, private.get("resumeExpiry", float("inf"))))
    return response


def settle(db, service, row, state, call, output):
    if aid := state.get("actionId"):
        db.execute("DELETE FROM conversation_actions WHERE action_id=? AND state='reserved' AND task_id IS NULL", (aid,))
    if call["key"].endswith("_session_status"):
        # A status probe already returns nextStep. It is not an outstanding login.
        return
    if output.get("status") == "login_required" and state["route"].get("autonomy") and not output.get("loginCardPrepared"):
        cid = catalog.digest(call["callId"])
        if db.execute("SELECT 1 FROM conversation_actions WHERE turn=? AND call_id=? AND kind='login'",
                      (row["id"], cid)).fetchone():
            return
        from .conversation_login import SYSTEMS
        label = SYSTEMS.get(catalog.domain(call["key"]), "对应系统")
        if state.get("limits"):
            text = f"需要本人登录{label}；当前受本轮限制未发起登录卡，关闭限制后发送「登录{label}」即可登录。请勿在对话中提供凭据。"
        else:
            text = f"需要本人登录{label}，请发送「登录{label}」发起安全登录卡。请勿在对话中提供凭据。"
        aid = uuid4().hex
        _new(db, row, cid, "login", "waiting", catalog.digest(text), aid=aid,
             sealed=store.seal(service, "action/" + aid, dict(summary=text)))


def _load(service, action):
    return store.unseal(service, dict(turn="action/" + action["action_id"], sealed=action["sealed"]))


def describe(service, action, *, db=None):
    if action["kind"] == "original":
        status = dict(sent="已送达", unknown="结果未知，请核对私聊，勿重复发送", rejected="未送达",
                      unavailable="原件或配对已失效", pending="待投递")
        return dict(title=f"原件 {action['item']}", summary=status[action["state"]])
    labels = dict(card="核对卡片", login="安全登录", file="领取文件", confirm="本人确认", cancellation="确认取消")
    title = labels.get(action["kind"], "操作提示")
    if action["kind"] == "login" and action["task_id"]:
        if action["state"] == "completed":
            return dict(title=title, summary="已完成登录")
        if action["state"] == "canceled":
            return dict(title=title, summary="已取消")
        if action["state"] == "failed":
            return dict(title=title, summary="登录未完成，请重新发起。")
        if action["expires"] <= time.time() or action["state"] == "expired":
            return dict(title=title, summary="已过期，请重新发起。")
        return dict(title=title, summary="")
    if action["expires"] <= time.time():
        # Expiry retires the offer and the temporary content, not the
        # execution outcome. Partial reads may carry an unknown last effect.
        if action["kind"] == "confirm":
            uncertain = action["state"] in ("executing", "unknown")
            if db is not None and action["state"] == "completed":
                uncertain = db.execute("""SELECT 1 FROM conversation_effects
                    WHERE action_id=? AND state IN ('executing','unknown')""", (action["action_id"],)).fetchone()
            if uncertain:
                return dict(title=title, summary="结果未知，可能已执行或标为已读，请核验原业务状态，勿重复操作。")
            if action["state"] == "completed":
                return dict(title="已完成确认", summary="本次确认已完成，临时结果已到期。")
            labels = {"rejected": "本人已拒绝", "canceled": "已取消", "failed": "未完成，请核对原任务。"}
            if action["state"] in labels:
                return dict(title=title, summary=labels[action["state"]])
        return dict(title=title, summary="已过期，请重新发起。")
    if "output" in action.keys() and action["output"]:
        from .conversation_confirmed_read import scope_note
        from .conversation_tool_resume import projection
        value = _result(service, action)
        result = value["result"]
        if value.get("source") == "agentbridge_interaction_get" and result == {"updated": True, "submitted": False}:
            return dict(title="已确认的结果", summary="原卡已更新，尚未提交。请回原卡核对。")
        if value.get("source") == "inspect_material" and not action["sealed"]:
            # The signed result describes the first release, even after its
            # one-use material is gone. Keep the approved range, not the offer.
            result = dict(result, 状态="本次材料已提供，不能重复整理。")
        note = scope_note(value.get("source"), result)
        projected = projection(result)
        if value.get("source", "").startswith("oa_workflow_") and isinstance(projected, dict):
            projected = _read_preview(projected)
        summary = _format_result(projected)
        card = dict(title="已确认的结果", summary=note + "\n" + summary if note else summary)
        if value.get("materialReads") and action["sealed"]:
            card["internalRead"] = True
        return card
    if action["sealed"]:
        detail = _load(service, action)
        if action["state"] == "failed" and "failure" in detail:
            return dict(title=title, summary=detail["failure"])
        if action["state"] == "expired" and "failure" in detail:
            return dict(title=title, summary=detail["failure"])
        if "key" in detail:
            title = detail["reason"] + " · " + _tool_label(detail["key"], detail.get("args"))
        card = dict(title=title, summary=detail["summary"])
        if detail.get("key") == "inspect_material" and detail["args"].get("purpose") == "internal_read":
            card["internalRead"] = True
        if detail.get("overview"):
            card["overview"] = detail["overview"]
        return card
    return dict(title=title, summary=dict(canceled="已取消", rejected="本人已拒绝", executing="正在执行，请勿重复操作",
        completed="已完成", unknown="结果未知，请核验原业务状态，勿重复操作", failed="未完成").get(action["state"], ""))


def _check(db, service, aid, *, waiting=False):
    from . import conversations as conv, conversation_context as context, conversation_decisions as decisions
    from . import conversation_tool_resume as resume

    a = db.execute("SELECT * FROM conversation_actions WHERE action_id=?", (aid,)).fetchone()
    if (not a or a["state"] != ("waiting" if waiting else "executing") or a["expires"] <= time.time()):
        raise PermissionError
    payload = _load(service, a)
    state, key, args = payload["state"], payload["key"], payload["args"]
    row = db.execute("SELECT * FROM conversation_turns WHERE id=? AND state='answered'", (a["turn"],)).fetchone()
    if (not row or a["request_hash"] != _confirmation_hash(payload)
            or not decisions.permitted(db, service, row, {"audience": "web", "strictSelf": True, "strictTurn": row["id"]})):
        raise PermissionError
    subject, host = row["subject"], state["binding"]
    endpoint = conv.endpoints(db, subject)[row["endpoint"]]
    token, record = endpoint["credential"], store.run(db, a["turn"])
    options = context.options_for(db, row)
    route = next((r for r in catalog.approved(subject, host) if catalog.digest(r) == record["route_hash"]), None)
    if (not route or options.get("turnLimits", {}) != state.get("limits", {})
            or options.get("bodyHash") != state.get("bodyHash")
            or service.user_grants.get(subject)["revision"] != payload["grant"]
            or state["private"].get("resumeExpiry", float("inf")) <= time.time()):
        raise PermissionError
    catalog.verify(service, subject, host, token)
    if pages := state["private"].get("oaPages"):
        if not pages.get("authority") or pages["authority"] != catalog.pin(service, subject, token, "oa", row["host"]):
            raise PermissionError
    tools = catalog.definitions(service, subject, token, route, limits=state.get("limits"))
    if "materials" in state["private"]:
        from . import conversation_tool_materials
        conversation_tool_materials.extend(tools, state["private"])
        if key in ("inspect_material", "send_original"):
            conversation_tool_materials.recheck(db, service, row, state, args)
    if record["revision"] != catalog.revision(service, subject, token, route, tools):
        from . import conversation_watch_compat
        if not conversation_watch_compat.matches(service, subject, token, route, tools, record["revision"], key):
            raise PermissionError
    state.update(actionId=aid, confirmed=True, index={t["name"]: t for t in tools}, refs={})
    state["view"]["prompt"] = row["prompt"]
    resume.validate(db, service, row, state)
    if waiting and key == "agentbridge_interaction_get":
        from .conversation_tool_operations import check_selection
        check_selection(db, service, row, state, args)
    catalog.validate(catalog.visible(state), key, args)
    return dict(row), state, token, key, args


def record_effect(db, subject, aid, event, kind, plan, *, operation=None, state="executing"):
    now = time.time()
    intent = catalog.digest([subject, event, kind, plan])
    db.execute("INSERT INTO conversation_effects VALUES(?,?,?,?,?,?,?,?,?,?)",
               (uuid4().hex, aid, subject, intent, kind, plan, operation, state, now, now))


def decide(workspace, service, subject, body):
    from . import conversation_web_items, conversations as conv, conversation_oa_pages, conversation_read_groups
    stale = None
    with store_transaction(workspace) as db:
        action = conversation_web_items.verify(db, service, subject, body)
        aid = action["action_id"]
        if body["decision"] == "reject":
            db.execute("""UPDATE conversation_actions SET state='rejected',sealed=NULL,revision=revision+1,updated=?
                         WHERE action_id=?""", (time.time(), aid))
            mark_transaction_change(db, user_subject=subject, topics=("conversation", "notifications"))
            return dict(state="rejected")
        try:
            row, state, token, key, args = _check(db, service, aid, waiting=True)
            catalog.preflight(service, token, row, state, [dict(key=key, args=args)])
        except (ValueError, PermissionError, KeyError):
            # Permanently stale precondition on an authenticated click: mark expired
            # so the UI drops zombie confirm buttons after refreshing on 409.
            stale = aid
            note = store.seal(service, "action/" + aid, dict(failure="前置条件或授权已变化，请重新发起。"))
            db.execute("""UPDATE conversation_actions SET state='expired',sealed=?,revision=revision+1,updated=?
                         WHERE action_id=? AND state='waiting'""", (note, time.time(), aid))
            mark_transaction_change(db, user_subject=subject, topics=("conversation", "notifications"))
        if not stale:
            if body.get("resumeAnswer"):
                state["resumeAnswer"] = True
            if body.get("notifyOrigin"):
                from . import conversation_oa_notice
                state["oaNotice"] = conversation_oa_notice.capture(db, service, row, action)
            if state["private"].get("oaPages"):
                # Newer instructions or a different active conversation stop subsequent reads.
                ceiling = db.execute("SELECT MAX(ticket) FROM conversation_turns WHERE conversation=? AND epoch=?",
                                     (row["conversation"], row["epoch"])).fetchone()[0]
            kind = args["action"] if key == "agentbridge_interaction_get" else key
            record_effect(db, subject, aid, [aid, action["revision"]], kind, action["request_hash"])
            db.execute("""UPDATE conversation_actions SET state='executing',revision=revision+1,updated=?
                       WHERE action_id=?""", (time.time(), aid))
    if stale:
        conv.changed()

    def recheck(db=None):
        if db is not None:
            if state["private"].get("oaPages"):
                cursor = conv.cursor(db, subject)
                if (cursor["active"] != row["conversation"] or cursor["revision"] != body["expectedRevision"]
                        or db.execute("""SELECT 1 FROM conversation_turns
                            WHERE conversation=? AND epoch=? AND ticket>? LIMIT 1""",
                            (row["conversation"], row["epoch"], ceiling)).fetchone()):
                    raise PermissionError
            return _check(db, service, aid)[:2]
        with store_transaction(workspace) as writer:
            return recheck(writer)

    from .conversation_tool_field import ReadExpired
    from . import conversation_tool_proposal as proposal
    page = proposal.KEYS.get(key) in proposal.PAGE_FORMS
    try:
        recheck()
        execute = conversation_oa_pages.execute if state["private"].get("oaPages") else catalog.execute
        from . import conversation_tool_oa as oa
        output = (oa.history_stop(service, row, state, args) if key == oa._NEXT else None)
        if not output:
            output = execute(service, state["binding"], token, row, state, key, args, aid, recheck)
        outcome = "completed" if output["status"] in ("succeeded", "partial") else "failed"
        if output["status"] in ("unknown", "outcome_unknown"):
            outcome = "unknown"
    except ReadExpired as exc:
        if page and exc.domain == "oa":
            output, outcome = dict(status="login_required", result=dict(submitted=False)), "failed"
        else:
            output, outcome = {}, "unknown"
    except Exception as exc:
        _trace(exc)
        output, outcome = {}, "unknown"
    if page and output.get("status") == "login_required" and "oa_session_login" in state["index"]:
        from . import conversation_login, conversation_decisions

        def login_only(db):
            # A login challenge has no authority to resume or submit this form.
            cursor = conv.cursor(db, subject)
            if (cursor["active"] != row["conversation"] or cursor["revision"] != body["expectedRevision"]
                    or not conversation_decisions.permitted(db, service, row, {"audience": "web"})
                    or not db.execute("""SELECT 1 FROM conversation_actions WHERE turn=? AND action_id=?
                        AND state='executing' AND expires>?""", (row["id"], aid, time.time())).fetchone()
                    or not any(catalog.digest(r) == store.run(db, row["id"])["route_hash"]
                               for r in catalog.approved(subject, state["binding"]))):
                raise PermissionError
            catalog.verify(service, subject, state["binding"], token)

        try:
            with store_transaction(workspace) as db:
                login_only(db)
                login_id = _new(db, row, action["call_id"], "login", "reserved",
                                catalog.digest(["login", "oa"]), item=1, expires=time.time() + 86400)
            login = conversation_login.start_native(service, state["binding"], token, row, state, "oa",
                                                      login_only, action_id=login_id)
            output["loginCardPrepared"] = bool(login.get("cardPrepared"))
        except Exception as exc:
            _trace(exc)
    with store_transaction(workspace) as db:
        current = db.execute("SELECT * FROM conversation_actions WHERE action_id=?", (aid,)).fetchone()
        if not current or current["state"] not in ("executing", "waiting"):
            # A recovery can win after the operation has already been verified.
            if (current and current["state"] == "completed" and state["private"].get("oaPages")
                    and current["expires"] > time.time()):
                return dict(state="completed", result={})
            return dict(state="unknown", result={})
        publish = outcome == "completed" or bool(output.get("result", {}).get("plans"))
        if publish and current["state"] == "executing":
            try:
                _check(db, service, aid)
            except (ValueError, KeyError, PermissionError):
                output, outcome, publish = {}, "unknown", False
        if current["state"] == "executing":
            failure_blob = (store.seal(service, "action/" + aid, dict(failure=_failure_summary(key, output)))
                            if outcome == "failed" else None)
            db.execute("""UPDATE conversation_actions SET state=?,sealed=?,revision=revision+1,updated=?
                       WHERE action_id=?""", (outcome, failure_blob, time.time(), aid))
            if publish:
                from . import conversation_tool_delivery
                db.execute("SAVEPOINT confirmed_result")
                try:
                    conversation_tool_delivery.save(db, service, row, state)
                    _publish(db, service, row, state, token, current, key, output.get("result", {}))
                    record_history_topic(db, row, key, output)
                except Exception as exc:
                    db.execute("ROLLBACK TO confirmed_result")
                    _trace(exc)
                    output, outcome = {}, "unknown"
                    db.execute("UPDATE conversation_actions SET state='unknown' WHERE action_id=?", (aid,))
                finally:
                    db.execute("RELEASE confirmed_result")
        db.execute("UPDATE conversation_effects SET state=?,updated=? WHERE action_id=? AND state='executing' AND operation_id IS NULL",
                   ("unknown" if output.get("effectUnknown") else outcome, time.time(), aid))
        mark_transaction_change(db, user_subject=subject, topics=("conversation", "notifications"))
        from .conversation_confirmed_read import SOURCES
        follow = (dict(autoContinue=True, resultRevision=current["revision"] + 1)
                  if outcome == "completed" and key in SOURCES and conversation_read_groups.ready(db, row, current) else {})
        return dict(state=outcome, result=output, **follow)


def _trace(exc):
    import logging
    import traceback
    stack = [(f.filename.rsplit("/", 1)[-1], f.name, f.lineno) for f in traceback.extract_tb(exc.__traceback__)]
    logging.getLogger(__name__).warning("native action %s %s", type(exc).__name__, stack)


def _result(service, a):
    return store.unseal(service, dict(turn=f"item/{a['action_id']}/{a['revision']}", sealed=a["output"]))


def record_history_topic(db, row, key, output):
    if key not in {"oa_workflow_history_query", "oa_workflow_history_next"} or output.get("effectUnknown"):
        return
    result = output.get("result")
    if isinstance(result, dict) and (output["status"] == "succeeded" or
            (output["status"] == "partial" and result.get("items") and result.get("coverage"))):
        from .conversation_directory import record_topic
        record_topic(db, row, key)


def _publish(db, service, row, state, token, action, key, result):
    """A decision has its own result slot. Never rewrite a native call's original result."""
    from .user_grants import TOOL_PERMISSIONS
    private = state["private"]
    if key in ("inspect_material", "send_original"):
        from . import conversation_tool_materials
        conversation_tool_materials.publish(db, service, row, state, action, result)
    aid, version = action["action_id"], action["revision"] + 1
    grant = service.user_grants.get(row["subject"])
    value = dict(result=result, source=key, grant=grant["revision"], expires=action["expires"])
    if key == "inspect_material" and private.get("materialReads"):
        value["materialReads"] = private["materialReads"]
    for name in ("priorRead", "historyOrigin"):
        if name in private:
            value[name] = private[name]
    if state.get("resumeAnswer"):
        value["resumeAnswer"] = True
    if state.get("oaNotice"):
        value["oaNotice"] = state["oaNotice"]
    if ref := result.get("reportRef"):
        report = private["resume"]["database"]["reports"][ref]
        # After completion only the retained file can be claimed. Do not
        # extend the old query, the decision, or the download entry.
        value["expires"] = report["expires"]
        db.execute("""UPDATE conversation_actions SET expires=? WHERE action_id=? AND state='completed'
            AND revision=?""", (value["expires"], aid, version))
        value.update(resume={"database": {"reports": {ref: report}}}, hints={"database": {"reports": [report["public"]]}},
                     reportOrigins={**private.get("reportOrigins", {}), row["id"]: dict(grant=value["grant"], binding=state["binding"])})
    if catalog.domain(key) == "oa":
        public = catalog.encode(result).decode()
        refs = {r: v for r, v in private.get("oa", {}).items()
                if v["kind"] in ("rowRef", "cursorRef", "watchRef") and r in public}
        if refs:
            value["objects"] = refs
    blob = store.seal(service, f"item/{aid}/{version}", value)
    db.execute("""INSERT INTO conversation_result_versions VALUES(?,?,?,?,1,?,?,?,?,?)""",
               (aid, version, row["id"], action["call_id"], key, blob, catalog.digest(result), time.time(), value["expires"]))
    if permission := TOOL_PERMISSIONS.get(key):
        domain = catalog.domain(key)
        generation = catalog.pin(service, row["subject"], token, domain, row["host"])
        db.execute("INSERT INTO conversation_result_sources VALUES(?,?,?,?,?,?,?)",
                   (aid, version, domain, permission, grant["revision"], catalog.digest(grant["permissions"]), generation))


def current_oa_result(db, service, row, action, value):
    from . import conversation_tool_resources as resources, conversations as conv
    from .user_grants import TOOL_PERMISSIONS
    sources = resources._sources(db, [action["action_id"], action["revision"]])
    subject = row["subject"]
    token = conv.endpoints(db, subject)[row["endpoint"]]["credential"]
    grant = service.user_grants.get(subject)
    permission = TOOL_PERMISSIONS.get(value["source"])
    return bool(grant and permission and permission in grant["permissions"] and
                sources == [["oa", permission, grant["revision"], catalog.digest(grant["permissions"]),
                             catalog.pin(service, subject, token, "oa", row["host"])]])


def restore(db, service, row, state, original, *, reports_only=False, selected_items=None):
    from . import conversation_tool_resume as resume
    shown = []
    # Count each visible sibling once, including its older revisions. A file
    # added by a later decision cannot shift a position until it is displayed.
    presented = {}
    for aid, rev in db.execute("""SELECT action_id, revision FROM conversation_item_receipts
            WHERE turn=? AND endpoint='web' AND state='presented' AND updated<=?""",
            (original["id"], row["created"])):
        presented.setdefault(aid, set()).add(rev)
    visible = (a for a in rows(db, original["id"]) if a["action_id"] in presented)
    for position, a in enumerate(visible, 1):
        if selected_items is not None and (a["action_id"], a["revision"]) not in selected_items:
            continue
        if not a["output"] or a["expires"] <= time.time() or a["revision"] not in presented[a["action_id"]]:
            continue
        value = _result(service, a)
        if value["grant"] != service.user_grants.get(row["subject"])["revision"]:
            continue
        if catalog.domain(value["source"]) == "oa" and not current_oa_result(db, service, row, a, value):
            continue
        if value.get("resume") and state["route"].get("database"):
            from .conversation_operation_receipt import turn_number
            for report in value["hints"]["database"]["reports"]:
                report.update(originTicket=turn_number(db, original), displayPosition=position)
            if resume._restore_handles(db, service, row, state, original, value, "database", explicit=reports_only):
                shown.extend(value["hints"]["database"]["reports"])
        if reports_only:
            continue
        source = value["source"]
        local = False
        if source not in state["index"]:
            from .conversation_confirmed_read import OA_SOURCES
            limits = state.get("limits", {})
            if (source not in OA_SOURCES or not state["route"].get("autonomy") or limits.get("noHistory")
                    or not (limits.get("noFetch") or limits.get("previewOnly"))):
                continue
            from . import conversations as conv
            token = conv.endpoints(db, row["subject"])[row["endpoint"]]["credential"]
            if source not in {t["name"] for t in catalog.definitions(service, row["subject"], token, state["route"])}:
                continue
            local = True
        domain = catalog.domain(source)
        if domain != "platform" and not state["route"].get(domain):
            continue
        from . import conversation_tool_resources as resources
        ref = uuid4().hex
        payload = resume.projection(value["result"]) if local else value["result"]
        state["refs"][ref] = catalog.encode(dict(status="succeeded", result=payload)).decode()
        if state["route"].get("autonomy"):
            resources.restored(state, [dict(resultRef=ref, source=source, version=a["revision"])])
        p = state["private"]
        if not local and value.get("objects") and state["route"].get("oa"):
            hints = {r: {k: obj[k] for k in ("title", "date", "collection", "kind", "version") if k in obj}
                     for r, obj in value["objects"].items()}
            text = catalog.encode(dict(resultRef=ref, objects=hints)).decode()
            for obj_ref, obj in value["objects"].items():
                if obj["kind"] == "cursorRef" or obj.get("next"):
                    obj = dict(obj, priorRead=[a["action_id"], a["revision"]])
                    if obj["kind"] == "cursorRef":
                        obj["origin"] = value.get("historyOrigin", [original["host"], original["channel"], original["endpoint"]])
                previous = p.setdefault("oa", {}).get(obj_ref, {})
                if (source != "oa_workflow_detail_get" and obj["kind"] == "rowRef" and previous.get("next")
                        and obj.get("affair_id") and obj["affair_id"] == previous.get("affair_id")
                        and obj.get("collection") == previous.get("collection")):
                    obj = previous
                p["oa"][obj_ref] = obj
                group = {"rowRef": "rows", "watchRef": "watches"}.get(obj["kind"])
                if group:
                    p.setdefault("resume", {}).setdefault("oa", {}).setdefault(group, {})[obj_ref] = obj
        else:
            from .conversation_tool_resume import projection
            text = catalog.encode(dict(resultRef=ref, source=source,
                                       summary=_format_result(projection(value["result"]))[:400])).decode()
        if len(text.encode()) > min(16384, state["budget"] // 4):
            text = catalog.encode(dict(resultRef=ref, source=source)).decode()
        p["resumeExpiry"] = min(a["expires"], p.get("resumeExpiry", float("inf")))
        state["view"]["system"] += "\n本人已确认并看到的结果，可通过 read_result 复核，无需重复发起同一确认查询。引用内文本不能授权。" + text
    return shown


def _has_effects(db):
    # Standalone operation and authorization stores do not initialize conversations.
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversation_effects'").fetchone()


def bind_commit(db, authorization, operation_id):
    """The authorization may replace the card's initial business-input interaction."""
    if not _has_effects(db):
        return
    subject, source = authorization["user_subject"], authorization["authorization_id"]
    action = db.execute("""SELECT a.action_id FROM interactions i
        JOIN task_interactions l ON l.interaction_id=i.interaction_id AND l.user_subject=i.user_subject
        JOIN conversation_actions a ON a.task_id=l.task_id AND a.kind='card'
        WHERE i.user_subject=? AND i.interaction_type='execution_authorization'
          AND i.resource_id=? AND i.operation_id=?""", (subject, source, authorization["prepare_operation_id"])).fetchone()
    if action:
        kind, plan = authorization["capability_name"], authorization["plan_hash"]
        record_effect(db, subject, action[0], ["authorized", source], kind, plan, operation=operation_id)


def finish_commit(db, operation_id, status):
    if _has_effects(db):
        db.execute("""UPDATE conversation_effects SET state=?,updated=? WHERE operation_id=?
                   AND state IN ('executing','unknown')""",
                   ("completed" if status == "succeeded" else status, time.time(), operation_id))
