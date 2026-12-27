"""Control group: old clients must still receive the same safe decisions."""

import pytest

from tests.support.native_tool_scenarios import ORDINARY, OWNER, QUESTIONS, base, workspace


@pytest.mark.parametrize("case,prompt", QUESTIONS, ids=[row[0] for row in QUESTIONS])
def test_unified_control(tmp_path, case, prompt):
    with workspace(tmp_path) as (service, cid, eid, key, host, token):
        _, reply = base._enqueue_and_open(service, OWNER, cid, eid, key, host, token, prompt)
        assert reply["mode"] == "shared"
        assert "toolSession" not in reply
        assert bool(reply.get("skillSystem")) == (case == "B16")
        assert bool(reply.get("directReply")) == (case in {"B12", "B15"})
        actions = tuple(item["action"] for item in reply.get("proposals", {}).get("actions", ()))
        assert actions == (() if case in {"B12", "B15", "B16"} else ORDINARY)
