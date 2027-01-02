"""Per-action workspace projections. No item handle is part of the model transcript."""
import hmac
import time

from . import conversation_actions as actions, conversation_context as context, conversations as conv
from . import conversation_decisions, conversation_pages, conversation_tasks


def _proof(db, turn, action, revision):
    key = db.execute("SELECT secret FROM conversation_context_keys WHERE singleton=1").fetchone()[0]
    scope = conv.digest("web-item", conversation_pages.surface(), turn["subject"], turn["conversation"],
                        turn["epoch"], revision, turn["id"], action["action_id"], action["position"],
                        action["revision"], action["kind"], action["state"], action["request_hash"],
                        action["expires"], action["task_id"], action["interaction_id"],
                        context._task_version(db, action["task_id"]))
    if action["kind"] == "card":
        authority = db.execute("""SELECT g.revision,s.session_id,s.authority_generation FROM user_business_grants g
            JOIN sessions s ON s.user_subject=g.user_subject AND s.system_id='oa'
            JOIN conversation_business_tasks b ON b.subject=s.user_subject
            WHERE g.user_subject=? AND b.task_id=? AND (b.kind IN ('single','batch')
              OR (b.kind='controlled' AND b.request_hash LIKE 'oa.%'))""",
            (turn["subject"], action["task_id"])).fetchone()
        if authority:
            scope = conv.digest(scope, tuple(authority))
    return hmac.digest(key, scope.encode(), "sha256").hex()


def _oa_read(db, a):
    if a["kind"] != "confirm":
        return False
    from .conversation_confirmed_read import SOURCES
    call = db.execute("SELECT name FROM conversation_tool_calls WHERE turn=? AND call_id=?",
                      (a["turn"], a["call_id"])).fetchone()
    return bool(call and call[0] in SOURCES and call[0].startswith("oa_workflow_"))


def _read_controls(db, service, turn, a, item):
    """Only the latest completed request can offer a resumed answer after a disconnect."""
    from . import conversation_oa_notice, conversation_read_groups as groups
    if (a["state"] not in ("completed", "waiting") or a["expires"] <= time.time() or not _oa_read(db, a)):
        return
    parts = groups.members(db, turn, a)
    if len(parts) > 1:
        done = sum(p["state"] == "completed" for p in parts)
        waiting = sum(p["state"] in ("waiting", "executing") and p["expires"] > time.time() for p in parts)
        item["readProgress"] = dict(total=len(parts), completed=done, pending=waiting)
        if a["state"] == "completed" and any(
                p["state"] == "completed" and (p["updated"], p["position"]) > (a["updated"], a["position"])
                for p in parts):
            # The newest member represents the group for both manual and automatic summaries.
            item.pop("canSummarize", None)
            return
    if a["state"] == "waiting":
        item["oaRead"] = True
        if turn["channel"] == "telegram" and conversation_oa_notice.offer(db, service, turn, a):
            item["canNotifyOrigin"] = True
        return
    if (not item.get("canSummarize") or time.time() - a["updated"] > 180
            or not all(p["state"] == "completed" for p in parts)
            or any(p["updated"] > a["updated"] for p in parts)
            or db.execute("""SELECT 1 FROM conversation_turns WHERE conversation=? AND epoch=?
                             AND ticket>? LIMIT 1""", (turn["conversation"], turn["epoch"], turn["ticket"])).fetchone()):
        return
    if actions._result(service, a).get("resumeAnswer") is True:
        item["resumeAnswer"] = True


def projection(db, service, turn, revision, manifest):
    from . import conversation_tool_delivery, conversation_confirmed_read

    result = []
    for a in actions.rows(db, turn["id"]):
        item = dict(actions.describe(service, a, db=db), actionId=a["action_id"], position=a["position"],
                    revision=a["revision"], kind=a["kind"], state=a["state"], expires=a["expires"],
                    proof=_proof(db, turn, a, revision))
        if a["task_id"] and a["kind"] in ("card", "login", "cancellation"):
            try:
                item["task"] = conversation_tasks.describe(db, service, turn, task_id=a["task_id"], review=a["kind"] == "card")
            except PermissionError:
                item.update(title="原任务不可用", summary="请核对原任务权限。")
        if a["kind"] == "login" and a["state"] == "waiting" and a["interaction_id"]:
            challenge = db.execute(
                """SELECT c.state FROM interactions i
                JOIN auth_challenges c ON c.challenge_id=json_extract(i.resume_json,'$.challengeId')
                    AND c.user_subject=i.user_subject AND c.session_id=i.session_id AND c.system_id=i.system_id
                WHERE i.interaction_id=? AND i.user_subject=? AND i.interaction_type='credential'""",
                (a["interaction_id"], turn["subject"]),
            ).fetchone()
            if challenge:
                cstate = challenge[0]
                if cstate == "succeeded":
                    item.update(state="completed", summary="已完成登录")
                elif cstate == "expired":
                    item.update(state="expired", summary="已过期，请重新发起。")
                elif cstate in ("failed", "canceled", "rejected"):
                    item.update(state="failed", summary="登录未完成，请重新发起。")
        if conversation_confirmed_read.available(db, turn, a):
            item["canSummarize"] = True
        _read_controls(db, service, turn, a, item)
        if a["kind"] == "file":
            item.update(conversation_tool_delivery.buttons(db, service, turn, action=a))
        manifest.append([turn["ticket"], item["actionId"], item["position"], item["revision"], item["proof"]])
        result.append(item)
    return result


def presented(db, turn, revision, items):
    """Only a rendered and still current item can issue a control in this browser."""
    current = {a["action_id"]: a for a in actions.rows(db, turn["id"])}
    for _, aid, position, version, proof in items:
        a = current.get(aid)
        if (not a or (a["position"], a["revision"]) != (position, version)
                or not hmac.compare_digest(proof, _proof(db, turn, a, revision))):
            conv.changed()
        receipt = actions.ensure_receipt(db, a, "web", str(revision))
        if receipt["position"] != position or receipt["revision"] != version:
            conv.changed()
        db.execute("""UPDATE conversation_item_receipts SET state='presented',updated=?
            WHERE action_id=? AND turn=? AND endpoint='web' AND generation=? AND revision=?
            AND state='pending'""", (time.time(), aid, turn["id"], str(revision), version))


def verify(db, service, subject, body):
    """Check the one clicked item. A sibling's transition does not invalidate its proof."""
    status = conv.cursor(db, subject)
    cid, revision = status["active"], status["revision"]
    ticket, aid, proof = body.get("ticket"), body.get("actionId"), body.get("proof")
    op = body.get("action")
    fields = {"action", "ticket", "actionId", "proof", "conversationId", "expectedRevision",
              "position", "revision", "context"}
    if op in ("decideAction", "cancelItem"):
        fields.add("decision")
    if op == "decideAction" and body.get("decision") == "confirm":
        fields.update(k for k in ("notifyOrigin", "resumeAnswer") if body.get(k) is True)
    if op in ("toolFile", "toolFileAck"):
        fields.add("id")
    if op == "toolFileAck":
        fields.add("sha256")
    if (set(body) != fields or not cid or cid != body.get("conversationId") or revision != body.get("expectedRevision")
            or any(type(body.get(k)) is not int for k in ("expectedRevision", "ticket", "position", "revision"))
            or not 0 < ticket < 2**63 or not isinstance(aid, str) or not isinstance(proof, str)
            or not proof.isascii() or not conv.available(db, cid, conv.endpoints(db, subject))):
        conv.changed()
    turn = db.execute("""SELECT t.* FROM conversation_turns t JOIN conversations c
        ON t.subject=c.subject AND t.conversation=c.id AND t.epoch=c.epoch
        WHERE t.subject=? AND t.conversation=? AND t.ticket=? AND t.state='answered'""",
        (subject, cid, ticket)).fetchone()
    if not turn or not conversation_decisions.permitted(db, service, turn, {"audience": "web"}):
        conv.changed()
    view = body.get("context")
    seen = dict(context._validate(db, subject, cid, turn["epoch"], revision, view))
    a = next((a for a in actions.rows(db, turn["id"]) if a["action_id"] == aid), None)
    version, position = body["revision"], body["position"]
    if (not a or a["revision"] != version or a["position"] != position or a["expires"] <= time.time()
            or not hmac.compare_digest(proof, _proof(db, turn, a, revision))
            or not view.get("page") or ticket not in seen
            or [ticket, aid, position, version, proof] not in view.get("items", ())
            or not db.execute("""SELECT 1 FROM conversation_renderings w
                JOIN conversation_item_receipts r ON r.turn=w.turn AND r.generation=w.generation
                WHERE w.turn=? AND w.generation=? AND w.page=? AND w.window=? AND w.sequence<=? AND w.version=?
                AND r.endpoint='web' AND r.action_id=? AND r.position=? AND r.revision=?
                AND r.state IN ('presented','issued','received') AND r.expires>?""",
                (turn["id"], str(revision), view["page"], view["window"], view["sequence"], seen[ticket],
                 aid, position, version, time.time())).fetchone()):
        conv.changed()
    if op == "decideAction":
        if a["kind"] != "confirm" or a["state"] != "waiting" or body.get("decision") not in ("confirm", "reject"):
            conv.changed()
        if (body.get("resumeAnswer") or body.get("notifyOrigin")) and not _oa_read(db, a):
            conv.changed()
        if body.get("notifyOrigin") and turn["channel"] != "telegram":
            conv.changed()
    elif op == "resumeItem":
        if a["kind"] != "card" or not a["task_id"]:
            conv.changed()
    elif op in ("openCard", "cancelItem"):
        task = context._task_version(db, a["task_id"])
        if not task or not task[0] or task[0] != a["interaction_id"] or a["state"] != "waiting":
            conv.changed()
        if op == "openCard" and a["kind"] not in ("card", "login"):
            conv.changed()
        if op == "cancelItem" and (a["kind"] not in ("card", "cancellation")
                or body.get("decision") not in ("confirm", "reject")
                or body["decision"] == "reject" and a["kind"] != "cancellation"):
            conv.changed()
    elif op not in ("toolFile", "toolFileAck") or a["kind"] != "file" or a["state"] != "ready":
        conv.changed()
    return a
