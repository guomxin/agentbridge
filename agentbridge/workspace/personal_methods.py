"""Owner-only text methods. This entry never creates a chat turn, tool session or publication."""
from contextlib import closing
import json

from agentbridge.core.business_skills import skill_bundle, validate_skill_bundle
from agentbridge.core.skill_authoring import revision, text
from agentbridge.core.skill_job_origin import public_model_origin
from agentbridge.core.user_grants import UserGrantConflict


def _text_only(bundle):
    manifest = bundle["manifest"]
    if manifest["executionMode"] != "read_exploration":
        return False
    # A mixed draft or a legacy profile with unspecified capabilities must go
    # through the editor before the private shortcut can be offered.
    for rule in manifest["profiles"].values():
        if rule.get("all") or rule.get("any") or "database" in rule:
            return False
        if rule.get("execution") != {"effects": ["read"], "allow_batch": False, "capabilities": []}:
            return False
    return True


def _state(draft, bundle, event):
    eligible = draft["state"] != "archived" and _text_only(bundle)
    latest = json.loads(event["payload_json"]) if event else {}
    enabled = bool(eligible and latest.get("enabled") and latest.get("revision") == draft["revision"]
                   and latest.get("content_hash") == bundle["content_hash"]
                   and latest.get("profile") in bundle["manifest"]["profiles"])
    return {"draft_id": draft["draft_id"], "revision": draft["revision"], "eligible": eligible,
            "enabled": enabled, "profile": latest["profile"] if enabled else None,
            "event_id": event["event_id"] if event else None}


def _current(authoring, db, owner, draft_id, expected_revision):
    draft = authoring._owned(db, owner, draft_id, revision(expected_revision))
    row, bundle = authoring._bundle(db, draft_id, draft["revision"])
    verified = validate_skill_bundle(bundle["manifest"], bundle["resources"])
    if verified["content_hash"] != row["content_hash"] or verified["content_hash"] != bundle["content_hash"]:
        raise UserGrantConflict("方法内容已变化，请重新核对草稿。")
    event = db.execute("""SELECT event_id,payload_json FROM skill_authoring_events
        WHERE owner_subject=? AND object_id=? AND kind='personal.method' ORDER BY rowid DESC LIMIT 1""",
        (owner, draft_id)).fetchone()
    return _state(draft, bundle, event), bundle


def catalog(authoring, owner, draft_id=None, expected_revision=None):
    with closing(authoring.store.connect()) as db:
        db.execute("BEGIN")
        if draft_id is not None:
            return _current(authoring, db, owner, draft_id, expected_revision)[0]
        rows = db.execute("""WITH latest AS (
            SELECT object_id,MAX(rowid) AS last_row FROM skill_authoring_events
            WHERE owner_subject=? AND kind='personal.method' GROUP BY object_id)
            SELECT d.draft_id,d.revision,d.state,r.payload_json AS bundle,e.event_id,e.payload_json
            FROM latest l JOIN skill_authoring_events e ON e.rowid=l.last_row
            JOIN skill_drafts d ON d.draft_id=l.object_id
            JOIN skill_draft_revisions r ON r.draft_id=d.draft_id AND r.revision=d.revision
            WHERE d.owner_subject=? AND d.state!='archived' ORDER BY e.rowid DESC""", (owner, owner))
        methods = []
        for row in rows:
            bundle = json.loads(row["bundle"])
            current = _state(row, bundle, row)
            if current["enabled"]:
                manifest = bundle["manifest"]
                methods.append({**current, "name": manifest["name"], "description": manifest["description"]})
        return {"items": methods}


def _check_state(authoring, db, owner, body):
    current, bundle = _current(authoring, db, owner, body["draft_id"], body["expected_revision"])
    if current["event_id"] != body["expected_event"]:
        raise UserGrantConflict("个人方法已在其他页面更新，请刷新。")
    if not current["eligible"]:
        raise ValueError("仅可启用本人未归档的纯文字方法。业务依赖和共享须经发布审批。")
    return current, bundle


def _binding(application, db, account, body):
    binding = application.hosts.resolve(db, account["account_id"], instance_id=body["instanceId"],
                                        expected_revision=body["expectedRevision"], allow_selected=True)
    if binding["user_subject"] != account["user_subject"] or not public_model_origin(binding):
        raise PermissionError("无法核实当前工作台的模型身份。")
    return binding


def action(application, account, body):
    authoring = application.service.skill_authoring
    owner = account["user_subject"]
    op = body.get("action")
    fields = {"action", "draft_id", "expected_revision", "expected_event", "request_key"}
    if op == "run":
        fields.update({"message", "instanceId", "expectedRevision"})
    elif op == "enable":
        fields.add("profile")
    elif op != "disable":
        raise ValueError("请选择启用、停用或使用个人方法。")
    if set(body) != fields or not isinstance(body["draft_id"], str):
        raise ValueError("个人方法请求只接受本次操作指定的字段。")
    if op == "run":
        text(body["message"], "输入材料", 16000)
        if not isinstance(body["instanceId"], str) or not body["instanceId"] or type(body["expectedRevision"]) is not int:
            raise ValueError("请确认本人当前的工作台宿主。")
    key = body["request_key"]
    with closing(authoring.store.connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        digest, previous = authoring._command(db, owner, key, {"op": "personal.method", "data": body})
        if previous:
            if op == "run":
                raise UserGrantConflict("原请求已受理，请查看原窗口。相同请求不会重复运行。")
            return previous
        current, bundle = _check_state(authoring, db, owner, body)
        if op != "run":
            profile = body.get("profile")
            if op == "enable" and (not isinstance(profile, str) or profile not in bundle["manifest"]["profiles"]):
                raise ValueError("请选择当前草稿中有效的模式。")
            authoring._event(db, owner, "personal.method", body["draft_id"], {
                "revision": current["revision"], "content_hash": bundle["content_hash"],
                "enabled": op == "enable", "profile": profile})
            result = _current(authoring, db, owner, body["draft_id"], current["revision"])[0]
            return authoring._receipt(db, owner, key, digest, result)
        if not current["enabled"]:
            raise UserGrantConflict("此修订未启用，请先在工作台核对个人方法。")
        binding = _binding(application, db, account, body)
        # Reserve before contacting the model. Only the request hash and the
        # acceptance are durable; user text and output never become test cases.
        authoring._receipt(db, owner, key, digest, {"status": "accepted"})

    method = skill_bundle({"snapshot": bundle, "profile": current["profile"]})
    system = ("你只整理本轮提供的文字。没有工具和外部访问能力，不得声称已查询、执行、发送或提交。"
              "缺少材料时说明缺口。以下是个人处理方法，适用模式为" + current["profile"] + "。\n" + method["content"])
    result = application._bound_skill_completion(owner, binding, system, body["message"])
    origin = public_model_origin(binding)
    if (not isinstance(result, dict) or result.get("execution") != "tool_free_completion"
            or result.get("model_origin") != origin):
        raise ValueError("未能核对本次无工具模型的回执。")
    text(result.get("text"), "纯文字处理结果", 48000)
    with closing(authoring.store.connect()) as db, db:
        db.execute("BEGIN")
        _check_state(authoring, db, owner, body)
        if _binding(application, db, account, body) != binding:
            raise PermissionError("原宿主绑定已变化，请重新核对。")
    return {"text": result["text"], "execution": "tool_free_completion", "origin": origin,
            "draft_id": current["draft_id"], "revision": current["revision"], "profile": current["profile"]}
