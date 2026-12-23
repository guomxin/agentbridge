"""Resume a registered private task on a second endpoint, using synthetic systems."""

import pytest

from agentbridge.core import conversations
from agentbridge.core.business_drafts import BusinessDraftService
from agentbridge.core.business_draft_profiles import BATCH_PREPARES
from agentbridge.workspace.stores import WorkspaceConflictError
from uuid import uuid4
from tests import test_conversation_pending
from tests.support.action_matrix_acceptance import MATRIX_CAPABILITIES
from tests.support.card_material_acceptance import CardMaterialAcceptanceFixture
from tests.support.latency_action_matrix import MatrixHttpWorkload
from tests.test_action_matrix_acceptance import effects
from tests.test_conversation_business_views import (
    OWNER, chats, check_blocked, displayed, execution, morning, other, paired, shared_oa, view,
)


@pytest.fixture
def lab(tmp_path, monkeypatch):
    fixture = CardMaterialAcceptanceFixture(tmp_path, seed="empty")
    try:
        test_conversation_pending.register_fixture(fixture, monkeypatch)
        yield fixture
    finally:
        fixture.close()


def decide(service, case, presentation):
    if "authorization_id" in case:
        aid = case["authorization_id"]
        csrf = service.write_authorizations.issue_csrf(aid, presentation_id=presentation)
        service.write_authorizations.decide(aid, csrf_token=csrf, csrf_cookie=csrf, decision="approve",
                                             presentation_id=presentation)
        return aid
    source = case["input_id"]
    drafts = BusinessDraftService(service)
    page = drafts.open(source, presentation_id=presentation)
    state = page["state"]
    args = dict(source_submission_id=source, csrf_token=page["csrfToken"], csrf_cookie=page["csrfToken"],
                presentation_id=presentation)
    values = MatrixHttpWorkload.values(state)
    state = drafts.save(**args, expected_revision=state["revision"], values=values)
    if state["ui"]["viewKind"] == "meeting_room":
        state = drafts.options(**args, expected_revision=state["revision"])
        values["room"] = state["options"]["items"][0]["value"]
        state = drafts.save(**args, expected_revision=state["revision"], values=values)
    checked = drafts.preview(**args, expected_revision=state["revision"])
    decision = drafts.approve(**args, expected_revision=checked["revision"],
                              preview_id=checked["preview"]["previewId"], request_key="synthetic-resume-approval")
    return decision["receipt"]["authorizationId"]


@pytest.mark.parametrize("capability", (*MATRIX_CAPABILITIES, "oa.meeting.reply.prepare", *sorted(BATCH_PREPARES)))
@pytest.mark.parametrize("scenario", ["success", "revoke", "lost", "legacy_unknown"])
def test_existing_controlled_action(lab, other, chats, capability, scenario, monkeypatch):
    service = lab.service
    if capability == "oa.meeting.reply.prepare":
        case = lab.add_meeting_case()
    elif capability == "oa.workflow.pending.batch.prepare":
        case = lab.add_material_batch(("business_settlement",))
    elif capability == "oa.missed_punch.approval.batch.prepare":
        lab.oa.add_affair("batch-missed", profile="missed_punch")
        case = lab._prepare(capability, {}, key="batch-missed",
                            profile="missed_punch", title="合成补签批次")
    else:
        case = lab.add_matrix_case(capability)
    tid = case["task_id"]
    service.host_contract.acquire_coordinator_lease(
        task_id=tid, user_subject=OWNER, host_instance_id="openclaw-gateway", agent_host="openclaw")
    store = service.workspace
    account = dict(lab.account, session_id=store.create_session(lab.account["account_id"])["session_id"])
    page = uuid4().hex

    def request(action, **params):
        body = dict(action=action, webPage=page, headProtocol=1, **params)
        return conversations.workspace(store, account, body, service=service)

    status = request("page")
    original = dict(conversationId=lab.cid, expectedRevision=status["revision"], epoch=status["epoch"], taskId=tid)
    entry = request("taskSources", **original)["source"]
    assert entry["kind"] == "candidate" and entry["taskId"] == tid
    for changes in ({"expectedRevision": status["revision"] - 1}, {"taskId": "other-task"},
                    {"epoch": status["epoch"] + 1}, {"key": "0" * 64}):
        with pytest.raises(WorkspaceConflictError):
            request("taskClaim", **{**original, "key": entry["key"], **changes})
    assert request("taskClaim", **original, key=entry["key"])["saved"]
    assert request("taskSources", **original)["source"]["kind"] == "existing"
    displayed(lab)
    assert view(lab)["messages"][-1]["task"]["card"]["action"] == "open"
    linked = chats("继续原任务", "two")
    assert linked.task == tid, linked.text
    presentation = other()["interaction"]["presentation"]["presentationId"]
    aid = decide(service, case, presentation)
    assert effects(lab) == 0
    if scenario != "success":
        check_blocked(service, aid, scenario, monkeypatch)
        assert effects(lab) == 0
        return
    execution.cycle(service)
    execution.cycle(service)
    assert effects(lab) == 1
    authorization = service.write_authorizations.get(aid)
    assert authorization["state"] == "consumed"
    assert service.operations.get(authorization["commit_operation_id"])["status"] == "succeeded"
    assert view(lab)["messages"][-1]["task"]["card"]["action"] is None
