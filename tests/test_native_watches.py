"""T092–T095. Real owner, history references and watch ledger, synthetic OA observation."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest

from agentbridge.core import conversation_tool_catalog as catalog, conversation_tool_watches as tools
from agentbridge.core.conversation_tool_watches import CREATE, GET, LIST, UPDATE
from tests.authorization_fixtures import PERMISSIONS, grant_permissions
from tests.support.native_actions import confirm, present
from tests.support.native_tool_scenarios import OWNER, QUESTIONS, mark_rendered, workspace
from tests.test_business_watch_service import reference, snapshot, source
from tests.test_native_tool_protocol import Host

TITLE = source()["title"]
CONSENT = "，我同意关注期间将事项标为已读"
PROMPT = f"请关注《{TITLE}》7天，每小时检查一次，不推送" + CONSENT
ROUTE = dict(oa=True, watches=True, watchCreate=True)


@pytest.fixture
def lab(tmp_path, monkeypatch):
    with workspace(tmp_path) as setup:
        service, _, endpoint, _, host, credential = setup
        session = service.sessions.get_or_create(user_subject=OWNER, system_id="oa", expected_principal_ref=OWNER)
        service.sessions.activate(session["session_id"], observed_principal_ref=OWNER)
        watches = service.business_watch
        ctx = SimpleNamespace(service=service, watches=watches, client=Host(setup, monkeypatch), ref=uuid4().hex,
                              credential=credential, route=dict(ROUTE, host=host["agentHost"]))
        ctx.row = dict(id=uuid4().hex, endpoint=endpoint, channel="web", subject=OWNER, prompt=PROMPT)
        ctx.selection = dict(kind="rowRef", collection="done", title=TITLE, date="2026-12-01", sender="合成甲",
                             affair_id=source()["affair_id"], target_ref=reference(ctx, subject=OWNER))
        ctx.state = dict(route=ctx.route, private=dict(resume=dict(oa=dict(rows={ctx.ref: ctx.selection}))))

        def call(key, **args):
            return tools.execute(service, host, credential, ctx.row, ctx.state, key, args, uuid4().hex)

        def authorized(key, **args):
            # Adapter-level synthetic effect. The actual signed page is exercised below.
            with patch.dict(ctx.state, confirmed=True, actionId=ctx.row["id"]):
                return call(key, **args)

        def follow(text):
            ctx.row.update(prompt=text, id=uuid4().hex)
            ctx.state["private"] = dict(resume=deepcopy(ctx.state["private"]["resume"]))

        ctx.call, ctx.follow, ctx.authorized = call, follow, authorized
        with patch.object(watches, "_observe", side_effect=lambda *_a, **_kw: snapshot()) as ctx.observe:
            yield ctx


@pytest.mark.parametrize("missing", ["oa.workflow.read", "oa.workflow.watch"])
def test_b14_identity_permissions_and_rollout(lab, missing):
    def names(**changes):
        definitions = tools.definitions(lab.service, OWNER, lab.credential, {**lab.route, **changes})
        return {item["name"] for item in definitions}
    assert names() == set(tools.KEYS)
    assert not names(oa=False) and not names(watches=False)
    assert names(watchCreate=False) == {LIST, GET, UPDATE}
    assert not tools.definitions(lab.service, "other", lab.credential, lab.route)
    grant_permissions(lab.service.user_grants, OWNER, set(PERMISSIONS) - {missing})
    assert not names()
    for key, args in ((LIST, {}), (CREATE, {"rowRef": lab.ref})):
        with pytest.raises(PermissionError):
            lab.call(key, **args)
    lab.observe.assert_not_called()


def test_watch_and_tracked_are_separate_and_cross_referenced_only_when_both_authorized(lab):
    from agentbridge.core import conversation_tool_display as display, conversation_tools as runtime
    tracked = "oa_workflow_tracked_list"
    assert runtime._progress_name(tracked) == display.WORKFLOWS[tracked] == "OA 跟踪事项"
    assert runtime._progress_name(LIST) == display.LAYOUTS[LIST][0] == "我的关注"

    def directory(**changes):
        route = dict(lab.route, autonomy=True, **changes)
        entries = catalog.definitions(lab.service, OWNER, lab.credential, route)
        return {t["name"]: t["description"] for t in entries}

    both = directory()
    assert list(both).index(LIST) + 1 == list(both).index(tracked)
    assert tracked in both[LIST] and LIST in both[tracked]
    assert LIST not in str(directory(watches=False))
    grant_permissions(lab.service.user_grants, OWNER, set(PERMISSIONS) - {"oa.workflow.watch"})
    filtered = directory()
    assert tracked in filtered and LIST not in str(filtered)
    lab.observe.assert_not_called()


@pytest.mark.parametrize("prompt", [
    "请显示我关注的 OA 流程", "不要" + PROMPT, "假设用户说“" + PROMPT + "”", PROMPT + "，暂不执行",
    PROMPT.removesuffix(CONSENT), PROMPT.replace("关注期间", "本次查询"), PROMPT.replace("7天", ""),
    PROMPT.replace("7天", "31天"), PROMPT.replace("每小时检查一次，", ""), PROMPT.replace("每小时", "每5分钟"),
    PROMPT.replace("不推送，", ""), PROMPT.replace("不推送", "当前私聊提醒"),
    PROMPT.replace(TITLE, "另一个事项"), PROMPT + "，每2小时检查一次",
])
def test_no_natural_language_can_grant_authority(lab, prompt):
    lab.row["prompt"] = prompt
    assert lab.call(CREATE, rowRef=lab.ref)["status"] == "confirmation_required"
    lab.observe.assert_not_called()
    assert lab.watches.list(OWNER)["items"] == []


def test_private_arguments_and_stale_sources_never_reach_oa(lab):
    for field, value in dict(target_ref="fake", endpoint_ids=[], interval_seconds=900, allow_mark_read=True,
                             idempotency_key="fake", expires_in_days=10).items():
        with pytest.raises(ValueError):
            lab.call(CREATE, rowRef=lab.ref, **{field: value})
    for field, value in dict(affair_id="99", collection="sent", target_ref=None).items():
        with patch.dict(lab.selection, {field: value}), pytest.raises(PermissionError):
            lab.authorized(CREATE, rowRef=lab.ref)
    expires = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    lab.selection["target_ref"] = reference(lab, subject=OWNER, expires_at=expires)
    assert lab.authorized(CREATE, rowRef=lab.ref)["status"] == "stale"
    with pytest.raises(PermissionError):
        lab.call(CREATE, rowRef=uuid4().hex)
    lab.observe.assert_not_called()


def test_embedded_instruction_in_title_cannot_confer_authority(lab):
    lab.selection["title"] += "，暂不执行"
    lab.row["prompt"] = PROMPT.replace(f"《{TITLE}》", lab.selection["title"])
    assert lab.call(CREATE, rowRef=lab.ref)["status"] == "confirmation_required"
    lab.observe.assert_not_called()


def test_missing_login_keeps_permission_check_and_original_list_requirement(lab):
    with patch.object(lab.service.sessions, "find", return_value=None):
        assert lab.call(LIST)["status"] == "login_required"
        assert lab.authorized(CREATE, rowRef=lab.ref)["status"] == "login_required"
    lab.observe.assert_not_called()


def test_distinguish_same_title_and_bind_only_the_original_private_channel(lab):
    rows = lab.state["private"]["resume"]["oa"]["rows"]
    rows[uuid4().hex] = {**lab.selection, "sender": "合成乙", "affair_id": "1010"}
    assert lab.call(CREATE, rowRef=lab.ref)["status"] == "confirmation_required"
    endpoint, _ = lab.service.tasks.ensure_endpoint(user_subject=OWNER, token_id=lab.credential,
        agent_host="openclaw", endpoint_key="telegram:synthetic:7", client_type="telegram",
        external_subject="synthetic", conversation_ref="synthetic")
    lab.row.update(endpoint=endpoint["endpoint_id"], channel="telegram",
                   prompt=PROMPT.replace("不推送", "当前私聊提醒") + "，发起人合成甲，仅提醒节点变化、流程结束")
    lab.route.update(autonomy=True)
    # This endpoint is not a verified recipient. A name in the prompt cannot add it.
    result = lab.authorized(CREATE, rowRef=lab.ref, proposal=dict(event_types=["nodes", "ended"]))
    watch, = lab.watches.list(OWNER)["items"]
    assert watch["endpoint_ids"] == []
    assert set(watch["event_types"]) == {"nodes", "ended"} and watch["allow_mark_read"] is True
    assert result["result"]["watch"]["pushCount"] == 0
    assert all(value not in str(result) for value in [endpoint["endpoint_id"], watch["watch_id"], "target_ref"])
    assert lab.observe.call_count == 1


def _change(lab, watch, action, text, *, confirmed=True, **options):
    lab.follow(text)
    run = lab.authorized if confirmed else lab.call
    return run(UPDATE, watchRef=watch["watchRef"], expected_version=watch["version"], action=action, **options)


def test_create_replay_details_configure_pause_resume_stop_and_disable_new(lab):
    created = lab.authorized(CREATE, rowRef=lab.ref)["result"]
    assert not created["reused"] and created["watch"]["interval_seconds"] == 3600
    assert lab.authorized(CREATE, rowRef=lab.ref)["result"]["reused"]
    watch, = lab.watches.list(OWNER)["items"]
    assert watch["endpoint_ids"] == []
    assert watch["watch_id"] not in str(lab.state["private"]["hints"])
    lab.watches.store.apply_observation(watch["watch_id"], user_subject=OWNER, expected_version=watch["version"],
                                         snapshot=snapshot(name="业务复核"))
    assert _change(lab, created["watch"], "stop", f"停止关注《{TITLE}》")["status"] == "stale"
    current = lab.call(GET, watchRef=created["watch"]["watchRef"])["result"]
    assert current["events"][0]["diff"]["nodes"]["after"] == ["业务复核"]
    assert current["watch"]["snapshot"]["observed_at"]
    assert not {"watch_id", "event_id", "endpoint_ids", "source", "principal_ref"}.intersection(current["watch"])
    assert watch["watch_id"] not in str(current)
    item = current["watch"]
    lab.route["autonomy"] = True
    assert _change(lab, item, "configure", f"停止关注《{TITLE}》", confirmed=False,
                   proposal={"interval_seconds": 3600})["status"] == "confirmation_required"
    item = _change(lab, item, "configure", f"调整《{TITLE}》的关注，每30分钟检查一次",
                   proposal={"interval_seconds": 1800})["result"]["watch"]
    assert item["interval_seconds"] == 1800
    item = _change(lab, item, "pause", f"暂停关注《{TITLE}》")["result"]["watch"]
    assert item["state"] == "paused"
    assert _change(lab, item, "resume", f"恢复关注《{TITLE}》", confirmed=False)["status"] == "confirmation_required"
    item = _change(lab, item, "resume", f"恢复关注《{TITLE}》" + CONSENT)["result"]["watch"]
    assert item["state"] == "active"
    lab.route["watchCreate"] = False
    with pytest.raises(PermissionError):
        lab.call(CREATE, rowRef=lab.ref)
    item = _change(lab, item, "stop", f"停止关注《{TITLE}》")["result"]["watch"]
    assert item["state"] == "stopped" and lab.observe.call_count == 1


def test_b14_real_list_cursor_bound_to_owner_and_filter_no_same_turn_mutation(lab):
    for number in (1, 2):
        lab.watches.create(OWNER, dict(target_ref=reference(lab, subject=OWNER, number=number), allow_mark_read=True))
    lab.row.update(prompt=dict(QUESTIONS)["B14"])
    page = lab.call(LIST, state="active", limit=1)["result"]
    assert page["hasMore"] and "nextCursor" not in str(page)
    with pytest.raises(ValueError):
        lab.call(LIST, cursorRef=page["cursorRef"], state="all")
    with pytest.raises(PermissionError):
        lab.call(LIST, cursorRef=uuid4().hex)
    last = lab.call(LIST, state="active", limit=1, cursorRef=page["cursorRef"])["result"]
    assert not last["hasMore"] and last["items"][0]["title"] != page["items"][0]["title"]
    item = last["items"][0]
    assert lab.call(GET, watchRef=item["watchRef"])["result"]["watch"] == item
    lab.row["prompt"] = f"停止关注《{item['title']}》"
    pending = lab.call(UPDATE, watchRef=item["watchRef"], expected_version=item["version"], action="stop")
    assert pending["status"] == "confirmation_required"
    lab.follow(lab.row["prompt"])
    with pytest.raises(PermissionError):
        lab.call(UPDATE, watchRef=item["watchRef"], expected_version=item["version"] + 1, action="stop")
    assert lab.observe.call_count == 2 and len(lab.watches.list(OWNER, state="active")["items"]) == 2


def test_unknown_notification_endpoint_rejects_only_the_proposal(lab, monkeypatch):
    client = lab.client
    lab.authorized(CREATE, rowRef=lab.ref)
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(client.rule, **ROUTE, links=True, autonomy=True)]))
    client.open("查看已有关注和提醒设置")
    listing, = client.call((LIST, {}))
    watch, = listing["result"]["items"]
    args = dict(watchRef=watch["watchRef"], expected_version=watch["version"], action="configure",
                proposal=dict(endpointRefs=[uuid4().hex]))
    bad, other = client.call((UPDATE, args), (LIST, {}))
    assert bad["status"] == "invalid_arguments" and not bad["executed"]
    assert other["result"]["items"] == [watch]
    assert not client.rows("SELECT 1 FROM conversation_actions")
    client.finish("未更改关注设置。")


def test_registered_watch_read_and_group_denial(lab, monkeypatch):
    client = lab.client
    monkeypatch.setenv(catalog.ROUTES, json.dumps([{**client.rule, **ROUTE}]))
    opened = client.open(dict(QUESTIONS)["B14"])
    assert set(tools.KEYS) <= {t["name"] for t in opened["toolSession"]["tools"]}
    client.check()
    with patch.object(lab.watches, "list", wraps=lab.watches.list) as listing:
        for bad in ((CREATE, dict(rowRef=lab.ref)), (GET, dict(watchRef=uuid4().hex))):
            assert not client.op("toolStep", **client.batch((LIST, {}), bad))["allowed"]
        listing.assert_not_called()
    result, = client.call((LIST, {}))
    assert result == {"status": "succeeded", "result": {"items": [], "hasMore": False}}
    client.finish("当前没有设置 OA 关注。")
    assert "当前没有设置 OA 关注。" in client.view()
    grant_permissions(lab.service.user_grants, OWNER, set(PERMISSIONS) - {"oa.workflow.watch"})
    assert client.view() == []


@pytest.mark.parametrize("rendered,channel,suffix", [
    (False, "不推送", ""), (True, "不推送", "补充"), (True, "不推送", ""), (True, "只在工作台查看", "")])
def test_only_a_presented_history_row_can_start_a_watch_and_supply_a_stop_selection(
        lab, monkeypatch, rendered, channel, suffix):
    client = lab.client
    monkeypatch.setenv(catalog.ROUTES, json.dumps([{**client.rule, **ROUTE}]))
    client.open("查我上月已办的 OA 流程")
    history = dict(collection="done", query_id="synthetic", has_more=False, items=[lab.selection])
    with patch.object(lab.service, "invoke", return_value=dict(status="succeeded", result=history)):
        page, = client.call(("oa_workflow_history_query", dict(collection="done",
                             temporal=dict(kind="previous_calendar_month"))))
        assert page["status"] == "succeeded" and not client.rows("SELECT 1 FROM conversation_actions")
        client.finish(f"已办流程《{TITLE}{suffix}》。")
    ref = page["result"]["items"][0]["rowRef"]
    if rendered:
        mark_rendered(client)
    opened = client.open(PROMPT.replace("不推送", channel))["toolSession"]
    eligible = rendered and not suffix
    assert (ref in opened["system"]) is eligible
    if eligible:
        assert TITLE in opened["system"] and TITLE + "补充" not in opened["system"]
    assert lab.selection["target_ref"] not in str(opened)
    if not eligible:
        client.check()
        assert not client.op("toolStep", **client.batch((CREATE, dict(rowRef=ref))))["allowed"]
        lab.observe.assert_not_called()
        return
    created = confirm(client, (CREATE, dict(rowRef=ref)), answer=f"拟关注《{TITLE}》。")
    item = created["result"]["watch"]
    present(client.service, OWNER)
    opened = client.open(f"停止关注《{TITLE}》")["toolSession"]
    assert item["watchRef"] in opened["system"]
    assert lab.watches.list(OWNER)["items"][0]["watch_id"] not in str(opened)
    changed = confirm(client, (UPDATE, dict(watchRef=item["watchRef"], expected_version=item["version"], action="stop")))
    assert changed["result"]["watch"]["state"] == "stopped"
    assert lab.watches.list(OWNER)["items"][0]["state"] == "stopped"
    lab.observe.assert_called_once()


def test_preview_changes_and_owned_delivery_choices_is_read_only(lab):
    lab.route["autonomy"] = True
    created = lab.authorized(CREATE, rowRef=lab.ref)["result"]["watch"]
    lab.follow("把频次改为每半小时，同时给我看看可以提醒到哪些端，先不改。")
    prior = lab.watches.list(OWNER)["items"]
    options = lab.call(LIST)["result"]["endpoints"]
    assert all(set(e) == {"channel", "host", "current", "endpointRef", "recipientCode"} for e in options)
    proposal = dict(interval_seconds=1800, expires_in_days=14, event_types=["ended"],
                    endpointRefs=[e["endpointRef"] for e in options])
    ref = created["watchRef"]
    preview = lab.call(GET, watchRef=ref, preview=proposal)["result"]["preview"]
    assert preview["before"]["interval_seconds"] == 3600 and preview["proposed"] == proposal
    assert not preview["sent"] and not preview["changed"] and preview["requiresConfirmation"]
    with pytest.raises(ValueError):
        lab.call(GET, watchRef=ref, preview=dict(endpointRefs=[uuid4().hex]))
    with pytest.raises(ValueError):
        lab.call(GET, watchRef=ref, preview=dict(allow_mark_read=True))
    assert lab.watches.list(OWNER)["items"] == prior and lab.observe.call_count == 1


def test_resume_never_clears_explicit_mark_read_restriction(lab):
    lab.authorized(CREATE, rowRef=lab.ref)
    current, = lab.watches.list(OWNER)["items"]
    stopped = lab.watches.update(OWNER, current["watch_id"], {"expected_version": current["version"],
        "action": "configure", "allow_mark_read": False})["watch"]
    lab.follow("查看我的关注")
    watch, = lab.call(LIST)["result"]["items"]
    result = _change(lab, watch, "resume", "恢复关注")
    assert result["status"] == "unavailable"
    assert lab.watches.list(OWNER)["items"] == [stopped]
    lab.observe.assert_called_once()


def test_watch_preview_never_relabels_a_newer_version_as_the_selected_one(lab):
    lab.route["autonomy"] = True
    selected = lab.authorized(CREATE, rowRef=lab.ref)["result"]["watch"]
    prior, = lab.watches.list(OWNER)["items"]
    lab.watches.update(OWNER, prior["watch_id"], {"action": "configure", "expected_version": prior["version"],
                                                  "interval_seconds": 1800})
    lab.follow("试算改为每 45 分钟一次")
    result = lab.call(GET, watchRef=selected["watchRef"], preview={"interval_seconds": 2700})
    assert result["status"] == "stale"
    lab.observe.assert_called_once()


def _listed_watch(lab, monkeypatch):
    lab.authorized(CREATE, rowRef=lab.ref)
    c = lab.client
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(c.rule, **ROUTE, autonomy=True, links=True)]))
    c.open("查关注并修改频率")
    page, = c.call((LIST, {}))
    watch, = page["result"]["items"]
    return c, page["result"], watch


@pytest.mark.parametrize("named", [False, True])
def test_resume_after_watch_update_uses_confirmed_version(lab, monkeypatch, named):
    c, _, w = _listed_watch(lab, monkeypatch)
    args = dict(watchRef=w["watchRef"], expected_version=w["version"], action="configure",
                proposal=dict(interval_seconds=1800))
    result = confirm(c, (UPDATE, args), answer=f"请核对《{w['title']}》。" if named else "请核对。")
    new = result["result"]["watch"]
    present(c.service, OWNER)
    system = c.open("查看修改后的这条关注")["toolSession"]["system"]
    assert new["watchRef"] in system and w["watchRef"] not in system
    got, = c.call((GET, dict(watchRef=new["watchRef"])))
    assert got["result"]["watch"]["version"] == w["version"] + 1


def test_lost_watch_recipient_is_not_an_unknown_write(lab, monkeypatch):
    from tests.support.web_items import post
    choices = [dict(client_type="telegram", agent_host="openclaw", endpoint_id="fixture", _proof="synthetic")]
    monkeypatch.setattr(lab.watches, "_recipient_endpoints", lambda *_: choices)
    c, page, w = _listed_watch(lab, monkeypatch)
    args = dict(watchRef=w["watchRef"], expected_version=w["version"], action="configure",
                proposal=dict(endpointRefs=[page["endpoints"][0]["endpointRef"]]))
    result, = c.call((UPDATE, args))
    assert result["status"] == "confirmation_required"
    c.finish("核对更改提醒端。")
    (_, body), = present(c.service, OWNER)
    choices.clear()
    with patch.object(lab.watches, "update", wraps=lab.watches.update) as update:
        claim = post(c.service, OWNER, body, decision="confirm")
        assert claim["state"] == "failed"
        update.assert_not_called()
    assert lab.watches.list(OWNER)["items"][0]["version"] == w["version"]
