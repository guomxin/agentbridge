"""Private credential cards in a shared conversation. Only OA list reads may resume."""

import logging
import re
import secrets
import time
from uuid import uuid4

from . import actionable_results as actions
from . import conversation_pending as pending
from . import conversation_tasks as tasks
from . import conversations as conv
from .conversation_controls import enabled
from .conversation_quality import direct
from .store_transactions import store_transaction

SYSTEMS = {"oa": "OA", "taihua": "泰华", "yuque": "语雀", "smartlight": "照明"}


def intent(message):
    text = re.sub(r"[ \t]", "", message.strip().lower()).rstrip("。！!")
    for system, label in SYSTEMS.items():
        name = rf"(?:{system}|{label.lower()})(?:系统)?"
        if re.fullmatch(
            rf"(?:请)?(?:帮我|为我|我要)?(?:重新|再次)?(?:登[录陆](?:一下)?{name}|{name}(?:重新)?登[录陆])",
            text,
        ):
            return system


def _check(service, db, row, system, read):
    if system not in SYSTEMS or not enabled("task-actions") or not enabled("presentation-use"):
        raise PermissionError
    service.user_grants.require_tool(row["subject"], system + "_session_login")
    routes = conv.endpoints(db, row["subject"])
    if (
        not conv.available(db, row["conversation"], routes)
        or row["endpoint"] not in conv.members(db, row["conversation"])
        or conv.require(db, row["subject"], row["conversation"], routes, row["endpoint"])["epoch"]
        != row["epoch"]
    ):
        raise PermissionError
    scopes = {system + ":read"}
    if read:
        if system != "oa":
            raise PermissionError
        service.user_grants.require_capability(row["subject"], pending.CAPABILITY)
        scopes.update(tasks._pending_scopes(service))
    credential = routes[row["endpoint"]]["credential"]
    tasks._authorize(service, row["subject"], credential, scopes)
    return credential


def begin(service, host, claim, system, *, read=False, existing=None, query_filter=None):
    from .conversation_skills import _authorized

    row = claim.row
    subject = row["subject"]
    label = SYSTEMS[system]
    unavailable = direct(
        f"暂时无法确认本人的{label}登录状态，请稍后重试。请勿在对话中输入密码或验证码。",
        "decline",
        "oa_login",
        purpose="task",
    )
    tid = existing
    try:
        registration = service.require_host_registration(
            user_subject=subject,
            agent_host=host["agentHost"],
            host_instance_id=host["hostInstanceId"],
            host_version=host["hostVersion"],
            minimum_level="L3",
        )
        with store_transaction(service.tasks) as db:
            tasks._active(db, claim)
            credential = _check(service, db, row, system, read)
            if not _authorized(service, subject, credential, host):
                raise PermissionError
            workspace = pending._workspace(db, subject, registration, row)
            if not existing:
                tid, _, _ = pending._queue(service, db, subject, workspace, claim, "query", None)
                tasks._attach(db, service, host, claim, tid, "login", request_hash=system)
            else:
                # Never make an old list readable on an expired authority.
                if not db.execute(
                    """DELETE FROM conversation_pending WHERE task=? AND subject=?
                        AND turn=? AND profile='query' AND operation IS NULL""",
                    (tid, subject, row["id"]),
                ).rowcount:
                    raise PermissionError
                db.execute(
                    "UPDATE conversation_business_tasks SET kind='login',request_hash=? WHERE task_id=?",
                    (system, tid),
                )
            db.execute(
                "UPDATE agent_tasks SET title=? WHERE task_id=? AND user_subject=?",
                ("登录后查询 OA 待办" if read else "登录 " + label, tid, subject),
            )
        pin = dict(
            sharedTurn=row["id"],
            tokenId=credential,
            operationId=None,
            pendingRead=read,
            grantRevision=service.user_grants.get(subject)["revision"],
        )
        if query_filter is not None:
            # Pin the bounded display criteria only. Never carry a prepare action through login.
            pin["pendingFilter"] = query_filter
        response = service.start_login(
            user_subject=subject,
            expected_principal_ref=None,
            system_id=system,
            task_id=tid,
            card_base_url=service.trusted_card_base_url,
            continue_after_login=read,
            workspace_login=pin,
        )
        if response.get("interaction"):
            msg = f"请在本人安全卡片中登录{label}。" + ("验证后会自动查询待办。" if read else "")
            return direct(msg, "continue", "oa_login", purpose="task")
        if response.get("status") == "succeeded":
            if read:
                with store_transaction(service.tasks) as db:
                    authority = pending._authority(service, db, subject)
                    code = secrets.token_hex(4)
                    db.execute("UPDATE conversation_business_tasks SET kind='query' WHERE task_id=?", (tid,))
                    db.execute(
                        """INSERT INTO conversation_pending(task,turn,subject,conversation,epoch,authority,profile,code)
                        VALUES(?,?,?,?,?,?,'query',?)""",
                        (tid, row["id"], subject, row["conversation"], row["epoch"], authority, code),
                    )
                return pending._read(
                    service, subject, registration, claim, tid, authority, code, allow_login=False,
                    query_filter=query_filter,
                )
            service.tasks.complete_task(
                user_subject=subject, task_id=tid, reason="session_verified", causation_ref=row["id"]
            )
            return direct(f"本人{label}登录已验证，可以继续办理。", "continue", "oa_login", purpose="task")
    except (ValueError, KeyError, PermissionError):
        pass
    if tid:
        service.fail_host_task(
            user_subject=subject,
            task_id=tid,
            error_code="LOGIN_UNAVAILABLE",
            message=unavailable["reply"],
            causation_ref=row["id"],
        )
    return unavailable


def _existing_login_action(db, turn_id, system):
    return db.execute(
        """SELECT a.action_id, a.task_id, a.interaction_id
        FROM conversation_actions a
        JOIN conversation_business_tasks b ON b.task_id=a.task_id
        JOIN agent_tasks t ON t.task_id=a.task_id AND t.current_interaction_id=a.interaction_id
        JOIN interactions i ON i.interaction_id=a.interaction_id AND i.user_subject=t.user_subject
        WHERE a.turn=? AND a.kind='login' AND a.state='waiting' AND a.expires>?
          AND b.kind='login' AND b.request_hash=? AND t.status='waiting_user'
          AND i.interaction_type='credential' AND julianday(i.expires_at)>julianday('now')
        ORDER BY a.created ASC LIMIT 1""",
        (turn_id, time.time(), system),
    ).fetchone()


def start_native(service, host, token, row, state, system, check_current, *, action_id=None):
    """Verify session or create a real owner-bound trusted login card inside an autonomous turn."""
    from .conversation_skills import _authorized

    if system not in SYSTEMS:
        raise PermissionError
    label = SYSTEMS[system]
    unavailable = {
        "status": "unavailable",
        "system": system,
        "message": f"暂时无法确认本人的{label}登录状态，请稍后重试。请勿在对话中输入密码或验证码。",
    }
    limits = state.get("limits", {})
    if (
        not state.get("route", {}).get("autonomy")
        or not enabled("task-actions")
        or not enabled("presentation-use")
        or any(limits.get(k) for k in ("previewOnly", "noFetch", "noSend"))
    ):
        return {"status": "login_required", "system": system, "nextStep": f"登录{label}"}
    subject = row["subject"]
    aid = action_id or state.get("actionId")
    if not aid:
        return {"status": "login_required", "system": system, "nextStep": f"登录{label}"}
    tid = None
    try:
        registration = service.require_host_registration(
            user_subject=subject,
            agent_host=host["agentHost"],
            host_instance_id=host["hostInstanceId"],
            host_version=host["hostVersion"],
            minimum_level="L3",
        )
        with store_transaction(service.tasks) as db:
            if callable(check_current):
                check_current(db)
            credential = _check(service, db, row, system, False)
            if credential != token or not _authorized(service, subject, credential, host):
                raise PermissionError
            if _existing_login_action(db, row["id"], system):
                db.execute(
                    "DELETE FROM conversation_actions WHERE action_id=? AND state='reserved' AND task_id IS NULL",
                    (aid,),
                )
                return {
                    "status": "login_card_prepared",
                    "cardPrepared": True,
                    "reused": True,
                    "system": system,
                    "nextStep": f"本轮已为本人准备{label}安全登录卡，请提示用户在安全卡片中完成登录。请勿在对话中输入密码或验证码。",
                }
            endpoint_row = db.execute(
                "SELECT conversation_ref FROM client_endpoints WHERE endpoint_id=? AND user_subject=?",
                (row["endpoint"], subject),
            ).fetchone()
            if not endpoint_row:
                raise PermissionError
            task, reused = service.tasks.ensure_task(
                user_subject=subject,
                agent_host=registration["agentHost"],
                host_task_key="login:" + aid,
                origin_endpoint_id=row["endpoint"],
                active_conversation_ref=endpoint_row[0],
                title="登录 " + label,
                summary={},
                connection=db,
            )
            if reused:
                raise PermissionError
            tid = task["task_id"]
            lease = service.host_contract.acquire_coordinator_lease(
                task_id=tid,
                user_subject=subject,
                host_instance_id=registration["hostInstanceId"],
                agent_host=registration["agentHost"],
                lease_seconds=600,
                connection=db,
            )
            tasks.register_task(db, row, host, tid, "login", lease["version"], request=system)
            tasks.reserve(db, row, aid, tid)
        with service._task_call_lock(tid):
            before = service.sessions.find(user_subject=subject, system_id=system)
            # A stop can commit while the preflight read is in progress.
            if callable(check_current):
                with service.tasks._connect() as db:
                    db.execute("BEGIN")
                    check_current(db)
            try:
                response = service.start_login(
                    user_subject=subject,
                    expected_principal_ref=None,
                    system_id=system,
                    task_id=tid,
                    card_base_url=service.trusted_card_base_url,
                    continue_after_login=False,
                    workspace_login=None,
                )
            except Exception:
                # The coordinator may already have committed the interaction. Resolve
                # the original task below, never call start_login a second time.
                response = {}
            # A local read, bind or commit acknowledgement may have failed.
            # Only repeat the original ledger check, never the coordinator call.
            for attempt in range(2):
                try:
                    return _settle_native(service, host, token, row, system, check_current, aid, tid, before, response)
                except (PermissionError, KeyError, ValueError):
                    raise
                except Exception:
                    if attempt:
                        raise
    except Exception as exc:
        if not isinstance(exc, (PermissionError, KeyError, ValueError)):
            logging.getLogger(__name__).warning("Native login unavailable (%s)", type(exc).__name__)
    try:
        with service._task_call_lock(tid or aid), store_transaction(service.tasks) as db:
            _close_reservation(service, db, row["id"], aid, tid, subject)
    except Exception as exc:
        # The existing observer can settle the original reservation after a
        # writer outage, even if the turn stopped before this handler ran.
        logging.getLogger(__name__).warning("Native login settlement deferred (%s)", type(exc).__name__)
    return unavailable


def _settle_native(service, host, token, row, system, check_current, aid, tid, before, response):
    from .conversation_skills import _authorized

    subject, label = row["subject"], SYSTEMS[system]
    verified = isinstance(response, dict) and not response.get("interaction") and response.get("status") == "succeeded"
    with store_transaction(service.tasks) as db:
        if callable(check_current):
            check_current(db)
        if (_check(service, db, row, system, False) != token
                or not _authorized(service, subject, token, host)):
            raise PermissionError
        task = db.execute("""SELECT status,current_interaction_id FROM agent_tasks
                WHERE task_id=? AND user_subject=? AND origin_endpoint_id=?""",
                (tid, subject, row["endpoint"])).fetchone()
        if not task:
            raise PermissionError
        if not response and before and not task["current_interaction_id"]:
            # Reuse is a read-only check. A stale active flag alone is not a new verification.
            after = service.sessions.find(user_subject=subject, system_id=system)
            verified = (after and after["state"] == "active" and after["session_id"] == before["session_id"]
                        and after.get("expected_principal_ref") == before.get("expected_principal_ref")
                        and after.get("downstream_principal_ref") == before.get("expected_principal_ref")
                        and after.get("last_verified_at") and after["last_verified_at"] != before.get("last_verified_at"))
        if task["status"] == "succeeded" or (verified and task["status"] == "active" and not task["current_interaction_id"]):
            if task["status"] == "active":
                service.tasks.complete_task(user_subject=subject, task_id=tid, reason="session_verified",
                                            causation_ref=row["id"], connection=db)
            db.execute("DELETE FROM conversation_actions WHERE action_id=? AND task_id=? AND state='reserved'", (aid, tid))
            return {
                "status": "active",
                "system": system,
                "message": f"本人{label}登录已验证，当前会话有效，可直接继续。",
            }
        live = db.execute("""SELECT a.state FROM agent_tasks t
            JOIN conversation_business_tasks b ON b.task_id=t.task_id
            JOIN conversation_actions a ON a.task_id=t.task_id
            JOIN interactions i ON i.user_subject=t.user_subject AND i.interaction_id=t.current_interaction_id
            JOIN auth_challenges c ON c.challenge_id=json_extract(i.resume_json,'$.challengeId')
                AND c.user_subject=i.user_subject AND c.session_id=i.session_id AND c.system_id=i.system_id
            WHERE t.task_id=? AND t.user_subject=? AND t.origin_endpoint_id=? AND t.status='waiting_user'
              AND b.kind='login' AND b.request_hash=? AND i.system_id=? AND i.interaction_type='credential'
              AND a.turn=? AND a.action_id=? AND a.kind='login' AND a.expires>?
              AND ((a.state='reserved' AND a.interaction_id IS NULL)
                   OR (a.state='waiting' AND a.interaction_id=i.interaction_id))
              AND json_extract(i.resume_json,'$.taskId')=t.task_id
              AND c.state IN ('pending','processing') AND julianday(c.expires_at)>julianday('now')
              AND julianday(i.expires_at)>julianday('now')""",
            (tid, subject, row["endpoint"], system, system, row["id"], aid, time.time())).fetchone()
        if not live:
            raise PermissionError
        described = tasks.describe(db, service, row, task_id=tid)
        if described["status"] != "waiting_user" or (described.get("card") or {}).get("action") != "open":
            raise PermissionError
        if live["state"] == "reserved":
            tasks.bind_card(db, aid, tid, kind="login")
        return {
            "status": "login_card_prepared",
            "cardPrepared": True,
            "system": system,
            "nextStep": f"已在本人安全卡片中提供{label}登录入口，请提示用户点击安全登录卡片完成登录。请勿在对话中输入密码或验证码。",
        }


# Restrict cleanup to the exact login shell created by start_native. A
# credential challenge can be shared by other tasks, so do not cancel it.
_UNBOUND = """
    SELECT a.turn,a.action_id,a.task_id,o.subject,t.status FROM conversation_actions a
    JOIN conversation_turns o ON o.id=a.turn
    LEFT JOIN agent_tasks t ON t.task_id=a.task_id
    LEFT JOIN conversation_business_tasks b ON b.task_id=a.task_id
    WHERE a.kind='login' AND a.interaction_id IS NULL
      AND (a.state='reserved' OR (a.state='canceled' AND t.status IN ('active','running','waiting_user')))
      AND (a.task_id IS NULL OR (
          t.host_task_key='login:'||a.action_id AND t.user_subject=o.subject AND t.origin_endpoint_id=o.endpoint
          AND t.current_operation_id IS NULL AND b.kind='login' AND b.subject=o.subject
          AND b.conversation=o.conversation AND b.epoch=o.epoch AND b.endpoint=o.endpoint))
"""

# A form can start a login long after its turn answered. Its executing
# confirmation, not the original turn deadline, owns this reservation.
_ABANDONED = """
    AND (o.state='stopped' OR a.expires<=? OR
         (o.state IN ('queued','running') AND o.deadline<=?) OR
         (o.state='running' AND EXISTS (
            SELECT 1 FROM conversation_tool_calls c WHERE c.turn=a.turn AND c.call_id=a.call_id
              AND c.state IN ('done','skipped','unknown'))) OR
         (o.state='answered' AND NOT EXISTS (
            SELECT 1 FROM conversation_actions parent
            WHERE parent.turn=a.turn AND parent.call_id=a.call_id AND parent.kind='confirm'
              AND parent.state='executing' AND parent.expires>?)))
"""


def _close_reservation(service, db, turn, aid, tid, subject, *, abandoned=False):
    from .commit_notifications import mark_transaction_change

    now = time.time()
    match = _UNBOUND + " AND a.turn=? AND a.action_id=? AND (a.task_id IS NULL OR a.task_id=?) AND o.subject=?"
    args = (turn, aid, tid, subject)
    if abandoned:
        match += _ABANDONED
        args += (now, now, now)
    current = db.execute(match, args).fetchone()
    if not current:
        return 0
    if current["status"] in tasks.ACTIVE_TASK_STATUSES:
        service.tasks.fail_task(user_subject=subject, task_id=current["task_id"], error_code="LOGIN_UNAVAILABLE",
                                message="未能提供登录卡，请稍后重试。", causation_ref=turn, connection=db)
    db.execute("DELETE FROM conversation_actions WHERE action_id=? AND state='reserved'", (aid,))
    mark_transaction_change(db, user_subject=subject, topics=("conversation", "notifications"))
    return 1


def reconcile_native_actions(service) -> int:
    """Close abandoned reservations and sync terminal cards, never retry login."""
    from .commit_notifications import mark_transaction_change

    with service.tasks._connect() as db:
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversation_actions'"
        ).fetchone():
            return 0
        rows = db.execute(
            """SELECT a.action_id, t.user_subject, t.task_id, i.interaction_id
            FROM conversation_actions a
            JOIN agent_tasks t ON t.task_id=a.task_id AND t.current_interaction_id=a.interaction_id
            JOIN interactions i ON i.interaction_id=a.interaction_id AND i.user_subject=t.user_subject
            JOIN auth_challenges c ON c.challenge_id=json_extract(i.resume_json,'$.challengeId')
                AND c.user_subject=i.user_subject AND c.session_id=i.session_id AND c.system_id=i.system_id
            WHERE a.kind='login' AND a.state='waiting' AND i.interaction_type='credential'
                AND (c.state NOT IN ('pending','processing') OR julianday(c.expires_at)<=julianday('now'))
            ORDER BY c.updated_at, a.action_id"""
        ).fetchall()
        now = time.time()
        abandoned = db.execute(_UNBOUND + _ABANDONED, (now, now, now)).fetchall()
    updated = 0
    for turn, aid, tid, subject, _ in abandoned:
        try:
            with service._task_call_lock(tid or aid), store_transaction(service.tasks) as db:
                closed = _close_reservation(service, db, turn, aid, tid, subject, abandoned=True)
            updated += closed
        except Exception as exc:
            logging.getLogger(__name__).warning("Native login settlement deferred (%s)", type(exc).__name__)
    state_map = {
        "completed": "completed",
        "expired": "expired",
        "declined": "canceled",
        "superseded": "canceled",
        "failed": "failed",
    }
    for action_id, subject, task_id, interaction_id in rows:
        try:
            with service._task_call_lock(task_id):
                card = service.get_interaction(user_subject=subject, interaction_id=interaction_id)["interaction"]
                target = state_map.get(card.get("state"))
                if not target:
                    continue
                with store_transaction(service.tasks) as db:
                    cur = db.execute(
                        """UPDATE conversation_actions
                           SET state=?, revision=revision+1, updated=?
                           WHERE action_id=? AND state='waiting'""",
                        (target, time.time(), action_id),
                    )
                    if cur.rowcount == 1:
                        mark_transaction_change(db, user_subject=subject, topics=("conversation", "notifications"))
                        updated += 1
        except Exception:
            continue
    return updated


def _origin(service, db, subject, tid, record, pin):
    origin = db.execute(
        """SELECT t.*,a.status,a.current_interaction_id FROM conversation_turns t
         JOIN conversation_task_turns l ON l.turn=t.id JOIN conversation_business_tasks b ON b.task_id=l.task_id
         JOIN agent_tasks a ON a.task_id=l.task_id AND a.user_subject=t.subject AND a.origin_endpoint_id=t.endpoint
         JOIN conversation_directory d ON d.conversation=t.conversation AND d.archived=0
         WHERE l.task_id=? AND t.id=? AND t.subject=? AND t.state='answered' AND b.kind='login'
         AND b.request_hash='oa' AND b.endpoint=t.endpoint AND b.subject=t.subject
         AND b.conversation=t.conversation AND b.epoch=t.epoch""",
        (tid, pin["sharedTurn"], subject),
    ).fetchone()
    if (
        not origin
        or origin["status"] not in ("active", "running", "waiting_user")
        or record["interaction_id"] != origin["current_interaction_id"]
        or _check(service, db, origin, "oa", True) != pin["tokenId"]
        or service.user_grants.get(subject)["revision"] != pin["grantRevision"]
    ):
        raise PermissionError
    session = actions._oa_session(db, subject)
    challenge = db.execute(
        """SELECT state,expected_principal_ref FROM auth_challenges
        WHERE challenge_id=? AND user_subject=? AND system_id='oa' AND session_id=?""",
        (record["resume_spec"]["challengeId"], subject, record["session_id"]),
    ).fetchone()
    if (
        not challenge
        or not session
        or session["state"] != "active"
        or session["session_id"] != record["session_id"]
        or not actions._principal(session)
        or actions._principal(session) != challenge["expected_principal_ref"]
        or challenge["state"] != "succeeded"
    ):
        raise PermissionError
    from . import conversation_heads
    if (
        origin["channel"] == "telegram" and not conversation_heads.enabled(db, subject)
        and conv.cursor(db, subject, origin["endpoint"])["active"] != origin["conversation"]
    ):
        raise PermissionError
    return origin, pending._authority(service, db, subject)


def resume(service, subject, tid, record, pin):
    """Claim the original read once, then bind the result and receipt atomically."""
    from . import conversation_context as context, conversation_decisions as decisions
    from . import conversation_mirrors as mirrors

    if not pin.get("pendingRead"):
        return
    with service.tasks._connect() as db:
        db.execute("BEGIN")
        origin, authority = _origin(service, db, subject, tid, record, pin)
    key = "shared-login-read:" + origin["id"]
    result = service.invoke(
        user_subject=subject,
        capability_name=pending.CAPABILITY,
        arguments={},
        idempotency_key=key,
        host_type=origin["host"],
        host_instance_id=origin["instance"],
        host_run_id=key,
        origin_endpoint_id=origin["endpoint"],
    )
    if result.get("status") != "succeeded":
        raise PermissionError
    op = service.operations.get(result["operationId"])
    if (
        op["idempotency_key"] != key
        or op["capability_name"] != pending.CAPABILITY
        or op["input_summary"] != {}
    ):
        raise PermissionError
    with store_transaction(service.tasks) as db:
        if _origin(service, db, subject, tid, record, pin)[1] != authority:
            raise PermissionError
        service.tasks.link_operation(task_id=tid, user_subject=subject, operation=op, connection=db)
        if actions._owned_task(db, subject, tid)["status"] != "succeeded":
            service.tasks.complete_task(
                task_id=tid,
                user_subject=subject,
                reason="login_read_complete",
                causation_ref=key,
                connection=db,
            )
        current = pending.checked_query(db, subject, tid, op["operation_id"])
        if current is None:
            answer = "OA 登录已验证。" + pending.INCOMPLETE
        elif "pendingFilter" in pin:
            answer = pending.filtered_lookup(current["items"], pin["pendingFilter"])
        else:
            answer = pending._list(None, current["items"], labeled=True)[0]
        choice = db.execute("""SELECT json_extract(options,'$.digestSelection')
            FROM conversation_turn_contexts WHERE turn=?""", (origin["id"],)).fetchone()
        if current is not None and choice and choice[0]:
            import json
            from .service_events import review_selection
            original = dict(origin, context={"options": {"digestSelection": json.loads(choice[0])}})
            answer += "\n" + review_selection(service, db, original, current["items"])
        # Append a separate, verifiable list. Keep the earlier login receipt immutable.
        turn = str(uuid4())
        now = time.time()
        db.execute(
            """INSERT INTO conversation_turns(id,subject,conversation,epoch,endpoint,channel,instance,host,
            request_key,input_hash,prompt,state,cursor_revision,created,deadline,run,snapshot,answer)
            SELECT ?,subject,conversation,epoch,endpoint,channel,instance,host,?,input_hash,prompt,'answered',
            cursor_revision,?,?,?,?,? FROM conversation_turns WHERE id=?""",
            (turn, key, now, now, key, conv.digest(turn, key, answer), answer, origin["id"]),
        )
        db.execute(
            "INSERT INTO conversation_decisions(turn,reply_hash) VALUES(?,?)",
            (turn, decisions.digest(answer)),
        )
        db.execute(
            "INSERT INTO conversation_turn_contexts(turn,sources,options) VALUES(?,'[]','{}')", (turn,)
        )
        if current is not None:
            db.execute("INSERT INTO conversation_task_turns VALUES(?,?)", (turn, tid))
            db.execute("UPDATE conversation_business_tasks SET kind='query' WHERE task_id=?", (tid,))
        db.execute(
            """INSERT INTO conversation_pending(task,turn,subject,conversation,epoch,authority,profile,code,operation,source_hash)
            VALUES(?,?,?,?,?,?,'query',?,?,?)""",
            (
                tid,
                turn,
                subject,
                origin["conversation"],
                origin["epoch"],
                authority,
                secrets.token_hex(4) if current is not None else None,
                op["operation_id"] if current is not None else None,
                actions._hash(current) if current is not None else None,
            ),
        )
        row = db.execute("SELECT * FROM conversation_turns WHERE id=?", (turn,)).fetchone()
        context.completed(db, row, answer)
        if origin["channel"] == "web":
            if mirrors._source(db, origin["id"]):
                mirrors.pin(db, turn, conv.endpoints(db, subject))
        else:
            _pin_reply(db, row)
        mirrors.project(db, turn)


def _pin_reply(db, row):
    from . import workspace_query_delivery as delivery
    from .endpoint_instances import endpoint_instances

    consumer = db.execute(
        """SELECT * FROM telegram_notification_consumers
        WHERE subject=? AND endpoint_id=? AND host=? AND instance=?""",
        (row["subject"], row["endpoint"], row["host"], row["instance"]),
    ).fetchone()
    if not consumer:
        return
    pair = (row["endpoint"], row["host"], consumer["token_id"])
    if delivery._pin_destination(
        db, row["id"], row["subject"], consumer["source"], [pair], endpoint_instances(db, row["subject"])
    ):
        db.execute(
            """INSERT INTO conversation_mirrors SELECT ?,?,?,sync_revision,'results','OA 待办',0
             FROM conversation_directory WHERE conversation=? AND archived=0""",
            (
                row["id"],
                row["endpoint"],
                conv.members(db, row["conversation"])[row["endpoint"]],
                row["conversation"],
            ),
        )
