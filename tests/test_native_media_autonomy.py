"""One consent for bounded, independently selectable reads of a single confirmed device code."""
import json
import os

import pytest

from tests.support.legacy_material_offer import archived_offer

from agentbridge.core import conversation_media_lookup as lookup, conversation_tool_catalog as catalog
from tests.support.shared_media_samples import attachment, pdf
from tests import test_native_media_lookup as media

conversation, lab = media.conversation, media.lab


@pytest.mark.parametrize("endpoint,first", [
    ("pi-telegram", lookup.REPAIRS), ("nanobot-web", lookup.ALARMS), ("openclaw-web", lookup.REPAIRS)])
def test_confirmed_code_supports_either_read_order(lab, monkeypatch, endpoint, first):
    _, start, _, wire, _ = lab
    rules = [dict(r, autonomy=True) for r in json.loads(os.environ[catalog.ROUTES])]
    monkeypatch.setenv(catalog.ROUTES, json.dumps(rules))
    prompt = "根据第 1 个文件第 2 页的设备编码，核对智慧照明告警和维修记录"
    with archived_offer():
        assert "已收到" in start(endpoint, "上传", attachment=attachment(pdf("RTU CODE: OTHER", "RTU CODE: RT-63")), direct=True)
    with archived_offer(page=2, operation="text"):
        import re
        confirm = re.search("确认查询照明 [A-F0-9]{8}", start(endpoint, prompt, direct=True))[0]
    wire.assert_not_called()
    args = {lookup.ALARMS: dict(keyword="RT-63", page=2, size=20, sort_by="occurred_at"),
            lookup.REPAIRS: dict(keyword="RT-63", last_days=45, page=1, size=20)}

    def invoke(**call):
        key = call["capability_name"].replace(".", "_")
        assert call["arguments"] == args[key]
        if key == lookup.ALARMS:
            return dict(status="succeeded", result=dict(items=[dict(id="1", deviceCode="RT-63")]))
        return dict(status="succeeded", result=dict(items=[
            dict(recordId="1", deviceCode="RT-63", deviceType="rtu"),
            dict(recordId="2", deviceCode="RT-631", deviceType="rtu", road="private-marker"),
            dict(recordId="3", deviceCode="RT-63", deviceType="lamppost", road="private-marker")]))
    wire.side_effect = invoke
    op, opened = start(endpoint, confirm)
    assert prompt in opened["toolSession"]["system"]
    assert {t["name"] for t in opened["toolSession"]["tools"]} == {*args, "read_result"}
    second, = set(args) - {first}
    for key in (first, second):
        opened, value = media._step(op, opened, key, args[key])
        assert len(value["items"]) == 1 and value["items"][0]["deviceCode"] == "RT-63"
        assert value["page"] == args[key]["page"] and value.get("last_days") == args[key].get("last_days")
    assert {t["name"] for t in opened["toolSession"]["tools"]} == {*args, "read_result"}
    media._finish(op, opened, "在第 2 页告警和 45 天内维修记录中各找到一条匹配。")
    assert wire.call_count == 2
    assert lookup.DENIED in start(endpoint, confirm, direct=True)


def test_legacy_grant_does_not_expand_even_after_route_change():
    args = {"keyword": "RT-63", "last_days": 30, "page": 1, "size": 20}
    state = {"route": {"autonomy": True}, "private": {"mediaLookup": {"key": lookup.REPAIRS, "args": args}}}
    for other in (dict(args, last_days=45), dict(args, page=2), dict(args, size=50)):
        with pytest.raises(PermissionError):
            lookup.check(state, [dict(key=lookup.REPAIRS, args=other)])
    lookup.check(state, [dict(key=lookup.REPAIRS, args=args)])
    lookup.consume(state["private"]["mediaLookup"], lookup.REPAIRS, args)
    with pytest.raises(PermissionError):
        lookup.check(state, [dict(key=lookup.REPAIRS, args=args)])
