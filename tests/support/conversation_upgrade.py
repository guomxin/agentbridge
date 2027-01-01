"""Offline §9.1 rehearsal. Run via python -m tests.support.conversation_upgrade.

Only the two pinned predecessors seed data. No live database path, external model,
business call, or delivery endpoint is accepted by the comparison stages.
"""

from contextlib import contextmanager, closing
from datetime import date
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from uuid import uuid4

PREVIOUS = {
    2: "cf6cb080e9e8b7dcc07eb849226e069dc3b8919d",
    3: "6a3489c4e8018a3146df34f83a43986d134badc9",
}
SCOPES = {
    2: ["32", "32", "unfiltered", "log_date"],
    3: ["32", "clarify", "clarify", "comment_created_at"],
}
CANDIDATE = 4
PROTECTED = (
    "agent_tasks",
    "task_interactions",
    "task_operations",
    "write_authorizations",
    "conversation_resumptions",
    "conversation_task_cancellations",
    "conversation_turns",
    "conversation_memory_items",
    "conversation_memory_events",
    "conversation_pending",
    "business_draft_decisions",
    "conversation_presentations",
    "field_submissions",
    "interactions",
    "operations",
)


def snapshot(db):
    def digest(table):
        rows = sorted(repr(tuple(r)) for r in db.execute("SELECT * FROM " + table))
        return len(rows), sha256(repr(rows).encode()).hexdigest()

    assert db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    return {name: digest(name) for name in PROTECTED}


def copy_db(db, dest):
    with closing(sqlite3.connect(dest)) as target:
        db.backup(target)


def seed(home, previous):
    from pytest import MonkeyPatch
    from agentbridge.core import (
        conversation_decisions as decisions,
        conversation_turns as turns,
    )
    from agentbridge.core import conversations as conv, conversation_memory as memory
    from agentbridge.core.store_transactions import store_transaction
    from tests import (
        test_conversation_context as turns_fixture,
        test_conversation_lifecycle as fixture,
    )

    owner = fixture.oa.OWNER
    with (
        MonkeyPatch.context() as mp,
        contextmanager(fixture.lab.__wrapped__)(home, mp) as lab,
    ):
        service = lab.service
        ask = fixture.shared_oa.__wrapped__(lab)
        ask(fixture.oa.QUERY)
        _, a = ask(fixture.oa.ONE)
        _, b = ask("办理第二条")
        original = fixture.current(service, a)[0]
        ask("取消原任务 " + original["code"])
        assert fixture.decide(lab, fixture.cancellation(lab, False)) == {
            "canceled": False
        }
        other = fixture.current(service, b)[0]
        with store_transaction(service.tasks) as db:
            db.execute(
                "INSERT INTO conversation_resumptions VALUES(?,?,'uncertain')",
                (b, other["current_interaction_id"]),
            )
            routes = conv.endpoints(db, owner)

            def manage(operation, **data):
                return memory.manage(
                    db,
                    owner,
                    routes,
                    {
                        "action": "memory",
                        "operation": operation,
                        "conversationId": lab.cid,
                        "expectedRevision": conv.cursor(db, owner)["revision"],
                        "requestId": uuid4().hex,
                        "data": data,
                        "memoryRevision": memory.settings(db, owner)["revision"],
                    },
                )

            manage("settings", reading=True, writing=True)
            (item,) = manage(
                "save",
                field="report",
                value="first",
                scope="account",
                audience="both",
                days=1,
            )["items"]
            manage("delete", id=item["id"])
        for msg in [
            "星桥项目交付日约定为周三。",
            "取消周三交付，日期待定。",
            "蓝桐项目交付日约定为周四。",
        ] + [f"普通交流第{i}轮。" for i in range(22)]:
            tid = turns_fixture.queued(lab, msg)
            with store_transaction(service.tasks) as db:
                row = db.execute(
                    "SELECT * FROM conversation_turns WHERE id=?", (tid,)
                ).fetchone()
                claim = decisions.claim(db, row, tid, msg)
            result = decisions.resolve_claim(
                service.workspace,
                service,
                lab.host,
                routes[row["endpoint"]]["credential"],
                claim,
            )
            assert "directReply" not in result and result["mode"] == "shared"
            with store_transaction(service.tasks) as db:
                row = db.execute(
                    "SELECT * FROM conversation_turns WHERE id=?", (tid,)
                ).fetchone()
                assert turns._operate(
                    db, row, "check", dict(result, runId=tid, attempt=1), service
                )["allowed"]
                row = db.execute(
                    "SELECT * FROM conversation_turns WHERE id=?", (tid,)
                ).fetchone()
                assert turns._operate(
                    db, row, "finish", dict(result, runId=tid, answer="已记录"), service
                )["allowed"]
        fixture.assert_no_write(service)
        with service.tasks._connect() as db:
            assert db.execute(
                "SELECT count(*) FROM conversation_fact_index WHERE policy=?", (previous,)
            ).fetchone()[0]
            assert (
                db.execute(
                    "SELECT state FROM conversation_task_cancellations"
                ).fetchone()[0]
                == "declined"
            )
            assert (
                db.execute("SELECT state FROM conversation_memory_items").fetchone()[0]
                == "revoked"
            )
            assert db.execute("SELECT count(*) FROM agent_tasks").fetchone()[0] >= 3
            copy_db(db, home / "backup.db")


def select(db):
    from agentbridge.core import (
        conversation_compaction as compact,
        conversation_decisions as decisions,
    )
    from agentbridge.core import (
        conversation_skill_logs as logs,
        conversation_lifecycle,
        conversation_tasks,
    )
    from agentbridge.core.business_skills import SkillRejected

    tasks = db.execute(conversation_tasks._JOIN + " WHERE b.kind='single'").fetchall()
    assert len(tasks) == 2
    actions = []
    for task in tasks:
        resumption = db.execute(
            "SELECT state FROM conversation_resumptions WHERE task_id=?",
            (task["task_id"],),
        ).fetchone()
        state = conversation_lifecycle.describe(db, task)
        assert not state["canRestore"] and state["canCancel"] == (resumption is None)
        if resumption:
            assert resumption[0] == "uncertain"
        actions.append("lookup" if resumption else "pending")
    assert sorted(actions) == ["lookup", "pending"]
    latest = dict(
        db.execute(
            "SELECT * FROM conversation_turns ORDER BY ticket DESC LIMIT 1"
        ).fetchone()
    )
    row = dict(latest, ticket=latest["ticket"] + 1, id="synthetic-probe")

    def lookup(project):
        question = project + "项目交付日是哪天？"
        claim = SimpleNamespace(row=row, message=question)
        result = compact.assemble(
            db, None, claim, {}, None, "", decisions.permitted, {}
        )
        return result.system or ""

    changed, stable = lookup("星桥"), lookup("蓝桐")
    scopes = []
    for suffix in [
        "，项目编号32",
        "，项目编号32、33",
        "，仅限标题包含考勤的记录",
        "下的评论，按评论发表日期复核",
    ]:
        try:
            scope = logs.scope_for(
                {"source_names": {"synthetic_logs": "合成日志库"}},
                "请总结合成日志库中人员编号17在2026-08-30的工作日志" + suffix,
                ["synthetic_logs"],
                None,
                date(2026, 8, 31),
            )
        except SkillRejected:
            scopes.append("clarify")
        else:
            scopes.append(
                scope.get("project_id") or scope.get("date_basis") or "unfiltered"
            )
    return dict(
        stable="周四" in stable,
        stale="交付日约定为周三" in changed,
        pending="本人废止并待定" in changed and "不再有效" in changed,
        scopes=scopes,
    )


def probe(home, phase, previous):
    from agentbridge.core import conversations as conv, conversation_facts as facts
    from agentbridge.core import conversation_controls as controls

    file = home / "upgraded.db"
    if phase == "seed":
        seed(home, previous)
        file = home / "backup.db"
    with closing(sqlite3.connect(file)) as db:
        db.row_factory = sqlite3.Row
        base = snapshot(db)
        for _ in range(2):
            conv.initialize(db)
            assert snapshot(db) == base
        if phase == "seed":
            assert facts.POLICY == previous
            result = select(db)
            db.rollback()
            assert result == dict(
                stable=True,
                stale=previous == 2,
                pending=previous == 3,
                scopes=SCOPES[previous],
            ), result
            copy_db(db, home / "upgraded.db")
        elif phase == "compare":
            assert facts.POLICY == CANDIDATE
            result = select(db)
            assert result == dict(
                stable=True,
                stale=False,
                pending=True,
                scopes=["32", "clarify", "clarify", "comment_created_at"],
            ), result
            db.commit()
            assert snapshot(db) == base
            counts = dict(
                db.execute(
                    "SELECT policy,count(*) FROM conversation_fact_index GROUP BY policy"
                )
            )
            assert set(counts) == {previous, CANDIDATE}
            assert select(db) == result
            assert (
                dict(
                    db.execute(
                        "SELECT policy,count(*) FROM conversation_fact_index GROUP BY policy"
                    )
                )
                == counts
            )
            db.commit()
        elif phase == "restart":
            with closing(sqlite3.connect(home / "backup.db")) as source:
                assert snapshot(source) == base
            counts = dict(
                db.execute(
                    "SELECT policy,count(*) FROM conversation_fact_index GROUP BY policy"
                )
            )
            assert set(counts) == {previous, CANDIDATE}
            result = select(db)
            assert result["pending"] and not result["stale"]
            assert counts == dict(
                db.execute(
                    "SELECT policy,count(*) FROM conversation_fact_index GROUP BY policy"
                )
            )
        elif phase == "compat":
            assert facts.POLICY == previous
            assert not controls.enabled("summary-read") and not controls.enabled(
                "summary-index"
            )
            assert db.execute(
                "SELECT count(*) FROM conversation_fact_index WHERE policy=?", (CANDIDATE,)
            ).fetchone()[0]
            result = select(db)
            assert not result["stable"] and not result["stale"]
            # Older parsers are evaluated offline only with their original scope semantics.
            assert result["scopes"] == SCOPES[previous]
            assert snapshot(db) == base
        elif phase == "interrupt":
            db.execute("BEGIN IMMEDIATE")
            result = select(db)
            assert db.execute(
                "SELECT count(*) FROM conversation_fact_index WHERE policy=?", (CANDIDATE,)
            ).fetchone()[0]
            print(json.dumps({"phase": "interrupt", "uncommitted": True}), flush=True)
            os._exit(43)
        elif phase == "restore":
            with closing(sqlite3.connect(home / "backup.db")) as source:
                assert snapshot(source) == base
                assert not db.execute(
                    "SELECT 1 FROM conversation_fact_index WHERE policy=?", (CANDIDATE,)
                ).fetchone()
                source.backup(db)
            # Restoring the predecessor replaces even the catalog tables just
            # initialized above. Bootstrap the restored copy as on restart.
            for _ in range(2):
                conv.initialize(db)
                assert snapshot(db) == base
            assert select(db)["pending"] and snapshot(db) == base
            db.commit()
            result = {"recovered": True}
        elif phase == "clear":
            subject, cid = db.execute("SELECT subject,id FROM conversations").fetchone()
            conv.handle_web(
                db,
                subject,
                None,
                None,
                {},
                dict(
                    action="clear",
                    conversationId=cid,
                    expectedRevision=conv.cursor(db, subject)["revision"],
                ),
            )
            db.commit()
            assert not db.execute("SELECT 1 FROM conversation_fact_index").fetchone()
            assert not db.execute("SELECT 1 FROM conversation_fact_progress").fetchone()
            assert not db.execute(
                "SELECT 1 FROM conversation_turns WHERE prompt!='' OR answer IS NOT NULL"
            ).fetchone()
            after = snapshot(db)
            for key in (
                "agent_tasks",
                "task_interactions",
                "task_operations",
                "write_authorizations",
                "conversation_memory_items",
                "business_draft_decisions",
            ):
                assert after[key] == base[key]
            result = {"cleared": True}
        else:
            raise ValueError(phase)
        print(
            json.dumps(
                {
                    "phase": phase,
                    "decisions": result,
                    "counts": {k: v[0] for k, v in base.items()},
                }
            )
        )


def rehearse(previous, revision):
    from scripts.validation_plan import test_environment

    assert __debug__
    with tempfile.TemporaryDirectory() as tmp, test_environment() as env:
        root = Path(tmp).resolve()
        old = root / "previous"
        old.mkdir()
        path = Path(__file__).resolve()
        archive = root / "source.tar"
        subprocess.run(["git", "archive", "-o", archive, revision], check=True)
        subprocess.run(["tar", "-xf", archive, "-C", old], check=True)
        # Import each version from its own Git tree. Share only the temporary SQLite fixtures.
        code = (
            "import runpy,sys,pathlib;"
            "runpy.run_path(sys.argv[1])['probe'](pathlib.Path(sys.argv[2]),sys.argv[3],int(sys.argv[4]))"
        )
        home = root / "fixture"
        home.mkdir()
        for stage in (
            "seed",
            "interrupt",
            "restore",
            "compare",
            "compat",
            "restart",
            "clear",
        ):
            if stage == "compare":
                (home / "upgraded.db").unlink()
                with closing(sqlite3.connect(home / "backup.db")) as source:
                    copy_db(source, home / "upgraded.db")
            disabled = (
                "summary-read,summary-index,task-actions,comment-continuation"
                if stage == "compat"
                else ""
            )
            worker = subprocess.run(
                [sys.executable, "-B", "-c", code, path, home, stage, str(previous)],
                cwd=old if stage in ("seed", "compat") else path.parents[2],
                env={
                    **env,
                    "HOME": str(root),
                    "PYTHONPATH": "",
                    "AGENTBRIDGE_CONTEXT_DISABLED": disabled,
                },
            )
            assert worker.returncode == (43 if stage == "interrupt" else 0), stage
        print("OK", revision, "policy", previous, "->", CANDIDATE, flush=True)


def main():
    for previous, revision in PREVIOUS.items():
        rehearse(previous, revision)


if __name__ == "__main__":
    main()
