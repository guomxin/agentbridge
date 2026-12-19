"""Exact approved version edges; no automatic compatibility for a new release."""

import json
from copy import deepcopy

import pytest

from agentbridge.core import conversation_tasks, conversation_worklog
from agentbridge.core.business_skills import (
    SkillRejected,
    SkillStore,
    skill_bundle,
    validate_skill_bundle,
)
from tests import test_conversation_opinions as oa
from tests import test_conversation_skills as reading
from tests import test_conversation_worklog as logs

lab, shared_oa, editor = oa.lab, oa.shared_oa, oa.editor
case = logs.case
read_lab = reading.lab


def upgraded(service, sid):
    old = service.skills.registry.items[sid]
    updated = deepcopy(old)
    updated["manifest"]["version"] = "9.1.7"
    updated["resources"]["SKILL.md"] += "\n新版合成说明\n"
    new = validate_skill_bundle(updated["manifest"], updated["resources"])
    service.skills.registry.items[sid] = new
    SkillStore(service.skills.db_path, service.skills.registry)
    return old, new


def approve(service, old, new, profile, purpose="resume", ref="QA-09"):
    from agentbridge.core import skill_continuity

    with service.skills._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        return skill_continuity.approve(
            db,
            old,
            new,
            profile,
            purpose,
            actor={"role": "admin", "username": "fixture"},
            request_id=ref,
            reason="已核对隔离升级合同",
        )


def test_upgrade_oa_original_binding_stays_on_the_original_card(lab, shared_oa, editor, monkeypatch):
    app, task, sid = editor
    service = lab.service
    subject = oa.cases.OWNER
    tid = task["task_id"]
    old, new = upgraded(service, "oa-pending")
    # New controlled OA packages also require the independent action review.
    monkeypatch.setattr(oa.cases.actions, "REVIEWED_SKILL_HASH", new["content_hash"])

    def binding():
        with service.skills._connect() as db:
            return conversation_tasks._binding(service, db, subject, tid, "single")

    with pytest.raises(PermissionError):
        binding()
    approve(service, old, new, "single")
    assert binding()["snapshot"] == old
    with monkeypatch.context() as gate:
        gate.setenv("AGENTBRIDGE_CONTEXT_DISABLED","skill-upgrade")
        with pytest.raises(PermissionError):
            binding()
    reply, origin = shared_oa("帮我拟一个审批意见")
    assert origin == tid and reply.startswith(oa.OPINION_SAVED)
    assert app.open(sid)["state"]["values"]["opinion"]


def test_log_original_version_and_new_work_after_rollback(case):
    service = case.service
    logs.start(case)
    expected = case.binding
    old, new = upgraded(service, "oa-work-log")

    def pinned():
        return conversation_worklog._binding(service, logs.OWNER, case.task_id)

    with pytest.raises((PermissionError, ValueError)):
        pinned()
    approve(service, old, new, "fill")
    assert pinned() == expected
    assert "新版合成说明" not in skill_bundle(pinned())["content"]
    second = service.skills.bind(logs.OWNER, "oa-work-log", "fill")
    assert "新版合成说明" in skill_bundle(service.skills.binding(logs.OWNER, second))["content"]
    service.skills.registry.items["oa-work-log"] = old
    third = service.skills.bind(logs.OWNER, "oa-work-log", "fill")
    assert service.skills.binding(logs.OWNER, third)["snapshot"] == old
    assert pinned() == expected
    from agentbridge.core import skill_continuity as sc

    with service.skills._connect() as db:
        recent = service.skills.binding(logs.OWNER, second, db)
        assert not sc.compatible(service.skills, db, recent, "resume")
    approve(service, new, old, "fill", ref="QA-rollback")
    with service.skills._connect() as db:
        assert sc.compatible(service.skills, db, recent, "resume")


def test_published_history_read_only_permit_and_independent_revocation(read_lab):
    service = read_lab.service
    proof = read_lab.ask(reading.LOGS)["proof"]
    old, new = upgraded(service, "log-review")

    def permitted():
        with service.skills._connect() as db:
            return reading.revalidate(service, reading.OWNER, proof, db=db)

    assert not permitted()
    approve(service, old, new, "review", "history")
    assert permitted()
    assert len(read_lab.queries) == 1
    from agentbridge.core import skill_continuity as sc

    with service.skills._connect() as db:
        binding = service.skills.binding(reading.OWNER, proof["binding_id"], db)
        assert not sc.compatible(service.skills, db, binding, "resume")
        sc.withdraw(db, "QA-09", actor={"role": "admin", "username": "fixture"}, reason="停止兼容")
    assert not permitted()
    assert len(read_lab.queries) == 1


def test_review_roundtrip_scoped_audit_and_mismatched_hash_fail_closed(read_lab):
    from agentbridge.core import skill_continuity as sc

    actor = {"role": "admin", "username": "qa"}
    service = read_lab.service
    store = service.skills
    proof = read_lab.ask(reading.LOGS)["proof"]
    old, new = upgraded(service, "log-review")
    review = next(m for m in sc.overview(store)["pending"] if m["skill"] == "log-review")
    assert set(review["from"]["resources"]) == set(old["resources"])
    assert set(review["to"]["resources"]) == set(new["resources"])
    audit = []

    def decide(data, who=actor):
        return sc.decide(store, who, data, lambda db, result: audit.append(result))

    body = {
        "decision": "approve",
        "reason": "合成版本已核对",
        "skill": "log-review",
        "profile": "review",
        "previous": review["from"]["version"],
        "fingerprint": review["fingerprint"],
        "checked": True,
    }
    with pytest.raises(PermissionError):
        decide(body, {"role": "reader", "username": "qa"})
    for change in ({"checked": False}, {"reason": ""}, {"fingerprint": "other"}, {"purpose": "resume"}):
        with pytest.raises(ValueError):
            decide({**body, **change})
    assert not audit
    published = decide(body)
    assert audit == [published]
    assert sc.overview(store)["active"][0]["review"] == published["review"]
    with store._connect() as db:
        assert reading.revalidate(service, reading.OWNER, proof, db=db)
        db.execute(
            """UPDATE skill_versions SET payload_json=json_remove(payload_json,'$.resources."SKILL.md"')
                   WHERE skill_id='log-review' AND version=?""",
            (old["manifest"]["version"],),
        )
        assert not reading.revalidate(service, reading.OWNER, proof, db=db)
    decide({"decision": "withdraw", "reason": "隔离停止", "review": published["review"]})
    assert not sc.overview(store)["active"]


def test_changed_contract_and_same_version_edits_do_not_qualify(case):
    from agentbridge.core import skill_continuity as sc

    service = case.service
    logs.start(case)
    old, new = upgraded(service, "oa-work-log")
    wrong = deepcopy(new)
    wrong["manifest"]["profiles"]["fill"]["all"] = ["oa.workflow.read"]
    wrong = validate_skill_bundle(wrong["manifest"], wrong["resources"])
    with service.skills._connect() as db:
        db.execute(
            "UPDATE skill_versions SET payload_json=?,content_hash=? WHERE skill_id=? AND version=?",
            (json.dumps(wrong), wrong["content_hash"], "oa-work-log", wrong["manifest"]["version"]),
        )
    service.skills.registry.items["oa-work-log"] = wrong
    with pytest.raises(SkillRejected):
        approve(service, old, wrong, "fill")
    with pytest.raises(SkillRejected):
        approve(service, old, old, "fill")
    assert not sc.overview(service.skills)["pending"]


def test_source_change_and_reassignment_never_restore_old_result(read_lab):
    store = read_lab.service.skills
    proof = read_lab.ask(reading.LOGS)["proof"]
    owner = "user:" + reading.OWNER
    cfg = store.config(owner)
    for src in ("another", cfg["value"]["log-review"]["source_id"]):
        values = deepcopy(cfg["value"])
        values["log-review"]["source_id"] = src
        store.save(
            owner, values, expected_revision=store.config(owner)["revision"], actor="fixture", reason="演练"
        )
    with store._connect() as db:
        assert not reading.revalidate(read_lab.service, reading.OWNER, proof, db=db)
