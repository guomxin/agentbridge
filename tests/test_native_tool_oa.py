"""OA native reads against isolated Central authorities and synthetic adapter facts."""

from datetime import datetime, timezone
import json
from unittest.mock import patch
from uuid import uuid4

import pytest

from agentbridge.adapters.seeyon_leave import LEAVE_TEMPLATE_ID, LEAVE_FORM_APP_ID
from agentbridge.core import conversation_tool_catalog as catalog, conversation_tool_oa as oa
from agentbridge.core.mcp_identities import McpIdentityTokenStore
from agentbridge.workspace.telegram_pilot_links import TelegramPilotLinks
from tests.support.native_tool_scenarios import OWNER, QUESTIONS, grant_permissions, workspace
from tests.test_native_tool_protocol import Host
from tests.test_pi_workspace import pi  # noqa: F401

SENT = "oa_workflow_sent_list"
DETAIL = "oa_workflow_detail_get"
OPINIONS = "oa_workflow_opinions_list"
QUERY = "oa_workflow_history_query"
NEXT = "oa_workflow_history_next"
STATE = "oa_workflow_state_get"
GROUPS = "oa_addressbook_group_list"
MEMBERS = "oa_addressbook_group_members"
PERSON = "oa_addressbook_person_search"
PRIVATE = "oa_addressbook_private_contact_search"
MEETING = "oa_meeting_room_availability_list"
CERT = "oa_certificate_search"
PROGRESS = "oa_observation_progress"
PROMPT = dict(QUESTIONS)
CONSENT = "，我同意本次查询将事项标为已读"
ITEM = dict(affair_id="secret-affair", title="合成流程", date="2026-11-01", status="进行中")
TEMPORAL = dict(collection="sent", temporal=dict(kind="previous_calendar_month"))


@pytest.fixture
def lab(tmp_path):
    with workspace(tmp_path) as fixture:
        yield fixture


def _new(lab):
    service, _, endpoint, _, host, token = lab
    row = dict(subject=OWNER, endpoint=endpoint, prompt=PROMPT["B01"] + CONSENT, id=uuid4().hex, run="r",
               created=datetime(2026, 11, 30, 16, tzinfo=timezone.utc).timestamp())
    state = dict(route={"oa": True, "host": host["agentHost"]}, view={"groups": []}, private={})

    def call(key, **kwargs):
        return oa.execute(service, host, token, row, state, key, kwargs, uuid4().hex)

    return call, row, state


def _client(lab, monkeypatch):
    client = Host(lab, monkeypatch)
    monkeypatch.setenv(catalog.ROUTES, json.dumps([{**client.rule, "oa": True}]))
    return client


def _ok(**facts):
    return dict(status="succeeded", result=facts)


def test_all_oa_r1_only_and_original_token_scope(lab):
    service, _, _, _, host, token = lab
    route = {"host": host["agentHost"], "oa": True}
    tools = oa.definitions(service, OWNER, token, route)
    assert len(tools) == 24 and {t["name"] for t in tools} == set(oa.KEYS)
    assert not oa.definitions(service, OWNER, token, {"oa": False})
    assert not oa.definitions(service, "other", token, route)
    assert all("additionalProperties" in t["parameters"] for t in tools)
    assert all(not any(s in t["name"] for s in ("prepare", "export", "download", "commit")) for t in tools)
    assert {DETAIL, OPINIONS, STATE, NEXT, QUERY} <= oa.SINGLE_ONLY


@pytest.mark.parametrize("grant,types", [
    ("oa.addressbook.read", ["personal", "system", "project"]),
    ("oa.addressbook.private.read", ["private"]),
])
def test_a06_directory_group_permissions_and_forgery(lab, grant, types):
    service, _, _, _, host, token = lab
    grant_permissions(service.user_grants, OWNER, [grant])
    call, _, state = _new(lab)
    tools = {t["name"]: t["parameters"] for t in oa.definitions(service, OWNER, token, state["route"])}
    assert tools[GROUPS]["required"] == ["group_type"]
    assert tools[GROUPS]["properties"]["group_type"]["enum"] == types
    assert (PRIVATE in tools) == (PERSON not in tools) == ("private" in types)
    assert not {PROGRESS, SENT, CERT, MEETING}.intersection(tools)
    wrong = "system" if "private" in types else "private"
    with patch.object(service, "invoke", return_value=_ok(items=[
            dict(group_id="secret-group", group_type=types[0], name="合成组")])) as read:
        with pytest.raises(PermissionError):
            call(GROUPS)
        with pytest.raises(PermissionError):
            call(GROUPS, group_type=wrong)
        read.assert_not_called()
        result = call(GROUPS, group_type=types[0])["result"]
        assert "secret-group" not in json.dumps(result)
        ref = result["items"][0]["groupRef"]
        with pytest.raises(PermissionError):
            call(MEMBERS, group_type=wrong, groupRef=ref)
        with pytest.raises(PermissionError):
            call(MEMBERS, group_type=types[0], groupRef=uuid4().hex)
        read.return_value = _ok(items=[])
        call(MEMBERS, group_type=types[0], groupRef=ref)
        assert read.call_args.kwargs["arguments"] == dict(group_type=types[0], group_id="secret-group")
        assert read.call_count == 2


def test_a06_templates_are_filtered_by_draft_access(lab):
    service = lab[0]
    grant_permissions(service.user_grants, OWNER, ["oa.leave.draft"])
    call, _, _ = _new(lab)
    templates = [dict(title="假期", template_id=LEAVE_TEMPLATE_ID, form_app_id=LEAVE_FORM_APP_ID),
                 dict(title="其他", template_id="blocked", form_app_id="blocked")]
    with patch.object(service, "invoke", return_value=_ok(items=templates, count=2)):
        assert call("oa_template_list")["result"] == dict(count=1, total=1, items=[dict(title="假期")])


def test_b02_tree_links_only_visible_parents_without_exposing_locators(lab):
    call, _, _ = _new(lab)
    departments = [
        dict(name="巡检组", department_id="secret-1", parent_department_id="secret-4", path=[]),
        dict(name="巡检组", department_id="secret-2", parent_department_id="secret-3", path=[]),
        dict(name="南区", department_id="secret-3", parent_department_id="secret-root"),
        dict(name="北区", department_id="secret-4", parent_department_id="secret-root"),
    ]
    groups = [
        dict(name="一组", group_type="system", group_id="secret-a", parent_group_id="secret-b"),
        dict(name="二组", group_type="private", group_id="secret-b"),
        dict(name="三组", group_type="private", group_id="secret-c", parent_group_id="secret-b"),
    ]
    with patch.object(lab[0], "invoke", side_effect=[_ok(items=departments), _ok(items=[]), _ok(items=groups)]) as invoke:
        tree = call("oa_addressbook_organization_tree")["result"]["items"]
        assert tree[0]["parentDepartmentRef"] == tree[3]["departmentRef"]
        assert tree[1]["parentDepartmentRef"] == tree[2]["departmentRef"]
        assert all("parentDepartmentRef" not in item for item in tree[2:])
        call("oa_addressbook_department_members", departmentRef=tree[0]["parentDepartmentRef"])
        assert invoke.call_args.kwargs["arguments"] == {"department_id": "secret-4"}
        items = call(GROUPS)["result"]["items"]
        assert "parentGroupRef" not in items[0]
        assert items[2]["parentGroupRef"] == items[1]["groupRef"]
        assert "secret" not in json.dumps([tree, items])


def test_b04_meeting_alias_and_visible_booking_owner_without_private_details(lab):
    call, _, _ = _new(lab)
    interval = dict(start_time="2026-12-28 15:00", end_time="2026-12-28 16:00")
    slot = dict(**interval, status_label="已预订", booked_by_name="合成甲", booked_by_department="北区")
    match = dict(status="multiple", candidate_count=2, strategy="numeric_alias")
    room = dict(room_id="secret", room_name="4层3#会议室", available=False, requires_approval=False,
                approval_requirement_code="2", busy_intervals=[
                    dict(slot, meeting_name="secret", per_id="secret", mobile_phone="secret")])
    with patch.object(lab[0], "invoke", return_value=_ok(
            room_match=match, rooms=[room, dict(room_name="5层3#会议室", available=True)])):
        result = call(MEETING, room_name="三号会议室", **interval)["result"]
    assert result["room_match"] == match
    assert "roomRef" not in result["rooms"][0] and len(result["rooms"][1]["roomRef"]) == 32
    assert result["rooms"][0]["busy_intervals"] == [slot]
    assert result["rooms"][0]["approval_requirement_code"] == "2"
    assert not result["rooms"][0]["requires_approval"] and "secret" not in json.dumps(result)


def test_b01_frozen_month_direct_read_and_detail_source(lab):
    service = lab[0]
    call, row, state = _new(lab)
    with patch.object(service, "invoke", return_value=_ok(collection="sent", items=[ITEM],
            coverage=dict(status="partial", hasMore=True, queryHash="secret-hash"))) as read:
        first = call(SENT, temporal=dict(kind="previous_calendar_month"))["result"]
        assert read.call_args.kwargs["arguments"] == dict(start_date="2026-11-01", end_date="2026-11-30")
        assert first["coverage"] == dict(status="partial", hasMore=True)
        assert "secret" not in json.dumps(first)
        ref = first["items"][0]["rowRef"]
        row.update(prompt=PROMPT["B01"])
        with pytest.raises(ValueError):
            call(DETAIL, rowRef=ref, allow_mark_read=True)
        with pytest.raises(ValueError):
            call(DETAIL, collection="sent", affair_id=ITEM["affair_id"])
        with pytest.raises(PermissionError):
            call(STATE, rowRef=ref)
        with pytest.raises(PermissionError):
            _new(lab)[0](DETAIL, rowRef=ref)
        assert read.call_count == 1
        read.return_value = _ok(collection="sent", source_item=ITEM, detail=dict(text="首段", textOffset=0,
            textRevision="secret-revision", nextTextOffset=2, attachments=[dict(name="附件甲", id="secret")],
            fields=[dict(name="备注", value="https://example.invalid/secret")]))
        public = call(DETAIL, rowRef=ref, text_limit=2)["result"]
        assert public["detail"]["text"] == "首段" and "secret" not in json.dumps(public)
        assert public["detail"]["attachments"] == [dict(name="附件甲")]
        assert "未读取附件内容" in public["detail"]["attachmentCoverage"]
        read.return_value["result"]["detail"].update(text="尾段", textOffset=2, nextTextOffset=None, textRevision="other")
        with pytest.raises(PermissionError):
            call(DETAIL, rowRef=ref, continueText=True)
        read.return_value["result"]["detail"]["textRevision"] = "secret-revision"
        call(DETAIL, rowRef=ref, continueText=True)
        assert read.call_args.kwargs["arguments"] == dict(affair_id=ITEM["affair_id"], collection="sent",
                                                            text_offset=2, expected_text_revision="secret-revision")
        read.return_value = _ok(collection="sent", source_item=ITEM, count=1, items=[dict(handler="甲", opinion="同意")])
        assert call(OPINIONS, rowRef=ref)["result"]["items"][0]["opinion"] == "同意"
        read.return_value["result"]["source_item"] = dict(ITEM, affair_id="swapped")
        with pytest.raises(PermissionError):
            call(OPINIONS, rowRef=ref)


def _pages():
    return [dict(collection="sent", query_id="secret-query", state="scanning", has_more=True, items=[],
                 next_cursor="secret-cursor", coverage=dict(status="partial", scan_complete=False)),
            dict(collection="sent", query_id="secret-query", state="complete", has_more=False, next_cursor=None,
                 items=[dict(ITEM, target_ref="secret-target", current_nodes=[dict(name="复核", handlers=["甲"])])],
                 coverage=dict(status="complete"), delivery=dict(offset=0, complete=True))]


def test_l11_bound_history_cursor_and_state_without_watch(lab):
    from agentbridge.core.conversation_actions import _summary

    service = lab[0]
    call, row, state = _new(lab)
    responses = [_ok(**page) for page in _pages()] + [_ok(workflow_state="ended", completeness="complete")]
    responses[0]["result"].update(delivery=dict(offset=10, complete=False), selection=dict(kind="latest", count=50))
    with patch.object(service, "invoke", side_effect=responses) as read:
        page = call(QUERY, **TEMPORAL, keyword="合成筛选", limit=10)["result"]
        assert read.call_args.kwargs["arguments"]["temporal"] == dict(kind="absolute_range",
            start="2026-11-01", end="2026-11-30", date_basis="initiated_at")
        assert "secret" not in json.dumps(page)
        summary = _summary(row, NEXT, dict(cursorRef=page["cursorRef"]), state)
        assert "secret" not in summary and page["cursorRef"] not in summary
        for expected in ("合成筛选", "10", "initiated_at", "2026-11-01", "2026-11-30", "50"):
            assert expected in summary
        last = call(NEXT, cursorRef=page["cursorRef"])["result"]
        assert read.call_args.kwargs["arguments"] == dict(cursor="secret-cursor")
        assert "secret" not in json.dumps(last)
        with pytest.raises(PermissionError):
            call(NEXT, cursorRef=page["cursorRef"])
        assert call(STATE, rowRef=last["items"][0]["rowRef"])["result"]["workflow_state"] == "ended"
        assert read.call_args.kwargs["arguments"] == dict(target_ref="secret-target")
        assert read.call_count == 3


def test_pi_original_task_lease_and_current_cursor(pi):
    service, subject = pi.service, "user-a"
    identities = McpIdentityTokenStore(service.db_path)
    token = identities.issue(user_subject=subject, expected_principal_ref=subject, label="workspace-pi:pi-office:pi-a")["token_id"]
    grant_permissions(service.user_grants, subject, ["oa.workflow.read"])
    service.set_task_plan_authority_resolver(lambda tok, scopes: identities.resolve_client(tok, required_scopes=scopes))
    links = TelegramPilotLinks(service)
    target = (pi.accounts["a"]["account_id"], "pi-office", "8801")
    challenge = links.begin(*target)
    confirmation = links.present(subject, "pi-office", "8801", "501", challenge["code"])
    links.confirm(*target, challenge["challenge_id"], confirmation)
    endpoint = links.ensure_endpoint(subject, token, "pi-office", "8801", "501")["endpointId"]
    host = dict(agentHost="pi", hostInstanceId="pi-office")
    call, row, state = _new((service, None, endpoint, None, host, token))
    row.update(subject=subject)
    with patch.object(service, "_invoke_adapter", side_effect=_pages()) as downstream:
        first = call(QUERY, **TEMPORAL)
        last = call(NEXT, cursorRef=first["result"]["cursorRef"])
        assert last["result"]["delivery"]["complete"] is True
        task_ids = {c.kwargs["task_id"] for c in downstream.call_args_list}
        assert len(task_ids) == 1
        task = service.tasks.get_task(task_ids.pop(), user_subject=subject)
        assert task["agent_host"] == "pi" and task["origin_endpoint_id"] == endpoint
        assert task["status"] == "succeeded"


def test_b02_protocol_keeps_authorized_references_private(lab, monkeypatch):
    client = _client(lab, monkeypatch)
    opened = client.open(PROMPT["B02"])
    assert "toolSession" in opened
    row = dict(name="王甲", person_ref="secret-person", person_id="secret-id", mobile_phone="1***",
               url="https://example.invalid/secret", position="Cookie: secret")
    with patch.object(client.service, "invoke", side_effect=[_ok(items=[row]), _ok(item=row)]) as read:
        first, = client.call((PERSON, {"query": "王"}))
        assert "secret" not in json.dumps(first)
        ref = first["result"]["items"][0]["personRef"]
        result, = client.call(("oa_addressbook_person_get", {"personRef": ref}))
        assert result["result"]["item"]["mobile_phone"] == "1***"
        assert read.call_args.kwargs["arguments"] == {"person_ref": "secret-person"}
        assert "secret" not in json.dumps(client.reply)
    client.finish("组织目录中找到王甲。")
    assert client.rows("SELECT sealed FROM conversation_tool_runs") == [dict(sealed=None)]


def test_b03_b04_b18_reads_without_download_or_application(lab):
    call, _, _ = _new(lab)
    with patch.object(lab[0], "invoke", return_value=_ok(unmatched_queries=["营业执照"],
            items=[dict(title="合成证书", download_id="secret-id", download_url="secret-url")])) as read:
        public = call(CERT, names=["营业执照", "合成证书"])["result"]
        assert public["unmatched_queries"] == ["营业执照"]
        assert "secret" not in json.dumps(public)
        read.return_value = _ok(rooms=[dict(room_name="会议室一", available=True, room_id="secret-room")],
                                availability_evaluated=True, coverage=dict(status="complete"))
        rooms = call(MEETING, start_time="2026-12-02 13:00", end_time="2026-12-02 17:00", only_available=True)
        room, = rooms["result"]["rooms"]
        assert len(room.pop("roomRef")) == 32
        assert room == dict(room_name="会议室一", available=True, busy_intervals=[])
        assert call(PROGRESS)["result"]["total"] > 0
        assert [c.kwargs["capability_name"] for c in read.call_args_list] == [
            "oa.document.certificate.search", "oa.meeting_room.availability.list"]


@pytest.mark.parametrize("key,args", [
    (MEETING, dict(start_time="2026-12-02 13:00")), (PERSON, dict(query="甲", limit=True)),
    (SENT, dict(start_date="2026-02-30")), (SENT, dict(limit=1001)),
    (QUERY, dict(collection="sent", temporal={"kind": "all", "hidden": True})),
    (CERT, dict(documents=[{"name": "合成证书", "download": True}])), (CERT, {}),
    (DETAIL, dict(rowRef="0" * 32, text_offset=1)), (STATE, dict(target_ref="secret-target")),
])
def test_invalid_calls_rejected_before_invocation(key, args):
    with pytest.raises(ValueError):
        oa.validate(key, args)


def test_revocation_during_real_central_read_hides_result(lab):
    service = lab[0]
    call, _, _ = _new(lab)

    def changed(**_):
        grant_permissions(service.user_grants, OWNER, [])
        return dict(collection="sent", items=[ITEM])

    with patch.object(service, "_invoke_adapter", side_effect=changed):
        with pytest.raises(PermissionError):
            call(SENT)


def test_department_members_and_private_contacts_keep_distinct_references(lab):
    call, _, _ = _new(lab)
    person = dict(name="甲", person_ref="secret-person", department="研究室")
    contact = dict(name="乙", contact_ref="secret-contact", company="合成公司")
    with patch.object(lab[0], "invoke", side_effect=[
            _ok(items=[dict(name="研究室", department_id="secret-department", path=["总部", "研究室"])]),
            _ok(items=[person]), _ok(items=[contact]), _ok(item=contact)]) as read:
        tree = call("oa_addressbook_organization_tree")["result"]
        department = tree["items"][0]["departmentRef"]
        org = call("oa_addressbook_department_members", departmentRef=department)["result"]
        assert read.call_args.kwargs["arguments"] == {"department_id": "secret-department"}
        with pytest.raises(PermissionError):
            call("oa_addressbook_private_contact_get", contactRef=org["items"][0]["personRef"])
        contacts = call(PRIVATE, query="乙")["result"]
        entry = call("oa_addressbook_private_contact_get", contactRef=contacts["items"][0]["contactRef"])
        assert entry["result"]["item"]["name"] == "乙"
        assert "secret" not in json.dumps([tree, org, contacts, entry])


def test_same_title_different_rows_cannot_mark_an_arbitrary_one_read(lab):
    call, row, state = _new(lab)
    with patch.object(lab[0], "invoke", return_value=_ok(collection="sent", items=[
            ITEM, dict(ITEM, affair_id="secret-other", date="2026-11-03")])) as read:
        first = call(SENT, temporal=dict(kind="previous_calendar_month"))["result"]["items"]
        assert first == call(SENT)["result"]["items"]
        row.update(prompt="按原顺序核对两项")
        read.return_value = _ok(collection="sent", source_item=ITEM, detail=dict(text="第一项的正文"))
        assert call(DETAIL, rowRef=first[0]["rowRef"])["result"]["detail"]["text"] == "第一项的正文"
        assert read.call_args.kwargs["arguments"]["affair_id"] == ITEM["affair_id"]
        with pytest.raises(PermissionError):
            call(DETAIL, rowRef=first[1]["rowRef"])
        assert read.call_args.kwargs["arguments"]["affair_id"] == "secret-other"
        for limit in ("noFetch", "previewOnly"):
            state["limits"] = {limit: True}
            for key in (DETAIL, OPINIONS):
                with pytest.raises(PermissionError):
                    call(key, rowRef=first[0]["rowRef"])
            with pytest.raises(PermissionError):
                call(QUERY, **TEMPORAL)
        state["limits"] = {}
        grant_permissions(lab[0].user_grants, OWNER, [])
        with pytest.raises(PermissionError):
            call(DETAIL, rowRef=first[0]["rowRef"])
        assert read.call_count == 4


def test_native_mixed_group_never_starts_and_session_rebinding_stops(lab, monkeypatch):
    client = _client(lab, monkeypatch)
    client.open(PROMPT["B01"] + CONSENT)
    with patch.object(client.service, "invoke", return_value=_ok(collection="sent", items=[ITEM])) as read:
        client.check()
        invalid = client.batch((SENT, {}), (QUERY, TEMPORAL))
        assert not client.op("toolStep", **invalid)["allowed"]
        read.assert_not_called()
        client.call((SENT, {}))
        client.service.sessions.get_or_create(user_subject=OWNER, system_id="oa", expected_principal_ref="new")
        assert not client.op("check", **{**client.proof(), "attempt": 2}).get("allowed")
        assert read.call_count == 1


def test_login_status_never_returns_card_without_user_login(lab):
    call, _, _ = _new(lab)
    with patch.object(lab[0], "start_login") as login:
        for key in ("oa_session_status", "oa_session_login", SENT):
            result = call(key)
            assert result == {"status": "login_required", "nextStep": "登录 OA"}
        login.assert_not_called()


@pytest.mark.parametrize("name", ["pending", "done", "tracked"])
def test_workflow_lists_map_to_registered_read(name, lab):
    call, _, _ = _new(lab)
    with patch.object(lab[0], "invoke", return_value=_ok(collection=name, items=[ITEM])) as read:
        result = call(f"oa_workflow_{name}_list")["result"]
        assert result["collection"] == name and result["items"][0]["rowRef"]
        assert read.call_args.kwargs["capability_name"] == f"oa.workflow.{name}.list"


def test_room_applications_show_only_public_fields(lab):
    call, _, _ = _new(lab)
    with patch.object(lab[0], "invoke", return_value=_ok(
            items=[dict(room_name="会议室一", audit_status="approved", application_id="secret")])):
        result = call("oa_meeting_room_my_applications_list", usage_start_date="2026-12-02")
        assert result["result"]["items"] == [dict(room_name="会议室一", audit_status="approved")]
