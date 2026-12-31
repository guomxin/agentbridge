"""Exercise the real native signed direct answer and endpoint receipt protocol."""
from types import SimpleNamespace
from uuid import uuid4

from tests.support.native_tool_scenarios import mark_rendered
from tests.test_native_cross_endpoint import _checked, _hash


def direct(setup, op, view, key, args, shown=True, *, display="list"):
    proof = _checked(op, view)
    call = dict(key=key, args=dict(args, display=display), nativeId=uuid4().hex, callId=uuid4().hex)
    request = dict(**proof, calls=[call], batchId=uuid4().hex)
    result = op("toolStep", **request)
    assert result["mode"] == "direct", result.get("mode")
    assert op("toolStatus", **request) == op("toolStep", **request) == result
    answer = result["directReply"]
    proof["snapshotId"] = result["snapshotId"]
    assert not op("finish", **proof, answer=answer + "1. 插入其他项")["allowed"]
    assert op("finish", **proof, answer=answer)["allowed"]
    assert op("deliver", answerHash=_hash(answer))["allowed"]
    if shown:
        mark_rendered(SimpleNamespace(store=setup.service.workspace, reply=result))
    return answer
