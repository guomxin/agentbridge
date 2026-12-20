"""Delivered log summaries have narrower invalidation than in-flight reads."""

from unittest.mock import patch

import pytest

from agentbridge.core import conversation_decisions as decisions
from agentbridge.core.conversation_skill_logs import source_revision
from agentbridge.core.sqlite_pool import sqlite_connection
from agentbridge.database.independent import IndependentDatabase
from agentbridge.database.sources import Sources
from tests import test_conversation_log_followups as logs

lab, chat = logs.lab, logs.chat
OWNER, SID = logs.OWNER, logs.skills.SOURCE


@pytest.fixture
def source_history(lab, chat):
    store = Sources(lab.service.home)

    def write(action, **params):
        return store.write(SID, action, revision=store.get(SID)["revision"],
                           actor="test", reason="synthetic", **params)

    draft = store.public(store.get(SID))["draft"]
    saved = write("save", config={**draft, "description": "旧草稿"})
    write("save", config={**draft, "description": "尚未启用"})
    chat(logs.skills.LOGS, "合成总结", choose=logs.skills.MODE)

    def permitted():
        with lab.service.tasks._connect() as db:
            row = db.execute("SELECT * FROM conversation_turns WHERE ticket=1").fetchone()
            view = logs.conv.view(db, OWNER, logs.conv.endpoints(db, OWNER), service=lab.service)
            seen = any("合成总结" in m["text"] for m in view["messages"])
            assert seen == decisions.permitted(db, lab.service, row)
            return seen

    assert permitted() and len(lab.queries) == 1
    return store, draft, saved["revision"], write, permitted


def test_drafts_preflight_and_restore_preserve_history_but_recheck_new_reads(lab, chat, source_history):
    store, draft, revision, write, permitted = source_history
    pin = source_revision(lab.service.home, OWNER, SID)
    active = store.get(SID)["active"]
    write("save", config={**draft, "description": "仅改说明"}, password="synthetic-draft-only")
    assert permitted()
    write("restore_draft", target_revision=revision)
    assert permitted()
    with patch("agentbridge.database.sources.preflight", return_value=[]):
        write("preflight")
    assert permitted() and store.get(SID)["active"] == active
    assert source_revision(lab.service.home, OWNER, SID) != pin
    assert len(lab.queries) == 1
    chat("把上面的总结改成三点", "三点", reply=1)
    assert len(lab.queries) == 1
    chat("换成昨天的日志", "新查询", reply=1)
    assert len(lab.queries) == 2


@pytest.mark.parametrize("event", ["enable", "reactivate", "grant", "gap", "damaged", "different"])
def test_lost_or_unprovable_activation_stops_before_query(lab, chat, source_history, event):
    store, draft, _, write, permitted = source_history
    first = write("save", config=draft)["revision"]
    with patch("agentbridge.database.sources.preflight", return_value=[]):
        write("preflight")
    if event == "grant":
        grants = IndependentDatabase(lab.service.home).grants
        grants.set(OWNER, [], source_id=SID)
        grants.set(OWNER, ["database.directory", "database.logs.query"], source_id=SID)
    elif event in ("enable", "reactivate"):
        if event == "reactivate":
            write("disable")
            assert not permitted()
        write("enable")
    else:
        with sqlite_connection(store.path, row_factory=None) as db:
            if event == "gap":
                db.execute("DELETE FROM source_revisions WHERE source=? AND revision=?", (SID, first))
            elif event == "different":
                db.execute("UPDATE source_revisions SET snapshot=json_set(snapshot, '$.active.description', 'changed') "
                           "WHERE source=? AND revision=?", (SID, first))
            else:
                db.execute("UPDATE source_revisions SET snapshot='?' WHERE source=? AND revision=?", (SID, first))
    assert not permitted()
    assert "未重新查询" in chat("换成昨天的日志")["directReply"]
    assert len(lab.queries) == 1
