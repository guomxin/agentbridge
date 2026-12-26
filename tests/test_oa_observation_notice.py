"""Workspace-only sample milestones using synthetic accounts and loopback HTTP."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import sqlite3

import pytest

from agentbridge.core import oa_observation_progress
from agentbridge.core.oa_observation_notice import notify
from agentbridge.core.oa_observation_progress import LABELS
from tests.authorization_fixtures import grant_permissions
from tests.test_workspace_notifications import PATH, http_context, request  # noqa: F401

CAPABILITY = "oa.standard_collaboration.approve"
OTHER = "oa.efficiency_data.approve"


def _publish(db, capability=CAPABILITY, **overrides):
    data = dict(user_subject="user-a", capability=capability, label=LABELS[capability], samples=3,
                now=datetime.now(timezone.utc).isoformat())
    return notify(db, **{**data, **overrides})


def _send(ctx, capability=CAPABILITY, **overrides):
    with ctx.app.store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        published = _publish(db, capability, **overrides)
        assert db.in_transaction
        return published


def test_local_only_once_per_owner_and_capability_across_transactions_and_days(http_context):
    ctx = http_context
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(lambda _: _send(ctx), range(2))) == [False, True]
    assert not _send(ctx, now=(datetime.now(timezone.utc) + timedelta(days=1)).isoformat(), samples=7)
    assert _send(ctx, OTHER)
    status, headers, result = request(ctx, "GET", PATH)
    assert status == 200 and headers["Cache-Control"] == "no-store"
    latest, first = result["items"]
    assert [row["title"] for row in (latest, first)] == [LABELS[OTHER], LABELS[CAPABILITY]]
    assert first["kind"] == "observation" and first["detail"] and not first["read"]
    assert set(first) == {"id", "title", "kind", "at", "detail", "read"}
    detail = PATH + "?detail=" + first["id"]
    mark = {"ids": [first["id"]]}
    assert not request(ctx, "GET", PATH, subject="user-b")[2]["items"]
    assert request(ctx, "GET", detail, subject="user-b")[0] == 400
    assert request(ctx, "POST", PATH + "/read", subject="user-b", body=mark)[0] == 400
    item = request(ctx, "GET", detail)[2]["item"]
    assert "3 个有效样本" in item["text"] and "未自动切换" in item["text"]
    assert not item["numbers"] and "user-a" not in str(item) and CAPABILITY not in str(item)
    for _ in range(2):
        read = request(ctx, "POST", PATH + "/read", body=mark)[2]["items"]
        assert [row["read"] for row in read] == [False, True]
    assert not _send(ctx, samples=9)
    assert request(ctx, "GET", PATH)[2]["items"] == read
    assert _send(ctx, user_subject="user-b")
    second, = request(ctx, "GET", PATH, subject="user-b")[2]["items"]
    assert not second["read"] and second["id"] != first["id"]
    with ctx.app.store._connect() as db:
        assert db.execute("SELECT count(*) FROM workspace_notification_reads").fetchone()[0] == 1
        assert not db.execute("SELECT 1 FROM user_timeline").fetchone()
        assert not db.execute("SELECT 1 FROM notification_outbox").fetchone()
    assert not ctx.workers and not ctx.read.called


@pytest.mark.parametrize("host", ["nanobot", "pi"])
def test_direct_workspace_notice_rechecks_binding_before_returning_detail(http_context, monkeypatch, host):
    ctx = http_context
    owner = "user-a"
    account = ctx.accounts[owner]
    aid = account["account_id"]
    with ctx.app.store._connect() as db:
        db.execute("UPDATE workspace_accounts SET endpoint_id=NULL WHERE account_id=?", (aid,))
        db.execute("UPDATE client_endpoints SET state='revoked' WHERE endpoint_id=?", (account["endpoint_id"],))
    directory = ctx.app.hosts
    directory.save_instance("office", host_type=host, display_name="office", route_ref="route-office",
                            adapter_version="0.4.2", state="enabled", subjects=[owner], expected_revision=0,
                            actor="admin", reason="synthetic test")
    endpoint, _ = ctx.service.tasks.ensure_endpoint(
        user_subject=owner, agent_host=host, account_id=aid, token_id="test", client_type="web",
        external_subject=aid, endpoint_key="direct-web", conversation_ref="direct-session")
    directory.bind(aid, "office", endpoint_id=endpoint["endpoint_id"], credential_ref="cred-synthetic")
    assert directory.choices(aid)["default_instance_id"] == "office"
    assert _send(ctx)
    status, _, page = request(ctx, "GET", PATH)
    assert status == 200
    notice, = page["items"]
    assert notice["kind"] == "observation" and not notice["read"]
    detail = PATH + "?detail=" + notice["id"]
    mark = {"ids": [notice["id"]]}
    assert "3 个有效样本" in request(ctx, "GET", detail)[2]["item"]["text"]
    assert request(ctx, "GET", detail, subject="user-b")[0] == 400
    assert request(ctx, "POST", PATH + "/read", subject="user-b", body=mark)[0] == 400
    assert request(ctx, "POST", PATH + "/read", body=mark)[0] == 200
    assert request(ctx, "GET", detail)[2]["item"]["read"]
    assert request(ctx, "GET", PATH + "?view_instance=office")[0] == 400

    # Revocation between resolving a private body and writing the HTTP response must win.
    original = ctx.app.notifications

    def revoke_after_read(*args, **kwargs):
        result = original(*args, **kwargs)
        with ctx.app.store._connect() as db:
            db.execute("UPDATE client_endpoints SET state='revoked' WHERE endpoint_id=?", (endpoint["endpoint_id"],))
        return result

    monkeypatch.setattr(ctx.app, "notifications", revoke_after_read)
    status, _, rejected = request(ctx, "GET", detail)
    assert status == 401 and "item" not in rejected
    assert request(ctx, "GET", PATH)[0] in (401, 403)
    assert not ctx.workers and not ctx.read.called


def test_read_permission_and_oa_rebinding_gate_publication_detail_and_receipts(http_context):
    ctx = http_context
    assert _send(ctx)
    old, = request(ctx, "GET", PATH)[2]["items"]
    grant_permissions(ctx.service.user_grants, "user-a", [])
    assert not _send(ctx, OTHER)
    assert not request(ctx, "GET", PATH)[2]["items"]
    assert request(ctx, "GET", PATH + "?detail=" + old["id"])[0] == 400
    grant_permissions(ctx.service.user_grants, "user-a", ["oa.workflow.read"])
    assert request(ctx, "GET", PATH)[2]["items"] == [old]
    sid = ctx.sessions["user-a"]["session_id"]
    ctx.service.sessions.rebind_expected_principal(sid, expected_principal_ref="Carol", reason="fixture")
    assert not _send(ctx, OTHER)
    ctx.service.sessions.activate(sid, observed_principal_ref="Carol")
    assert not request(ctx, "GET", PATH)[2]["items"]
    assert _send(ctx)
    new, = request(ctx, "GET", PATH)[2]["items"]
    assert new["id"] != old["id"]
    assert request(ctx, "POST", PATH + "/read", body={"ids": [old["id"]]})[0] == 400


def test_missing_endpoint_and_invalid_publication_do_not_consume_slot(http_context):
    ctx = http_context
    with ctx.app.store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("UPDATE client_endpoints SET state='disabled' WHERE user_subject='user-a'")
        assert not _publish(db)
        db.execute("UPDATE client_endpoints SET state='active' WHERE user_subject='user-a'")
        assert not _publish(db, samples=True)
        assert not _publish(db, label="untrusted title")
    assert not request(ctx, "GET", PATH)[2]["items"]
    assert _send(ctx)
    with ctx.app.store._connect() as db:
        db.execute("UPDATE service_events SET body_hash='altered'")
    assert not request(ctx, "GET", PATH)[2]["items"]


def test_publication_failure_rolls_back_only_the_notice_and_allows_later_retry(http_context, monkeypatch):
    ctx = http_context
    row = dict(user_subject="user-a", capability_name=CAPABILITY, finished_at=datetime.now(timezone.utc).isoformat())
    monkeypatch.setattr(oa_observation_progress, "_read", lambda *_: [{"state": "sufficient", "samples": 3}])
    publications = []

    def failed_publication(*args, **kwargs):
        publications.append(notify(*args, **kwargs))
        raise RuntimeError("synthetic post-publication failure")

    with ctx.app.store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        assert _publish(db, OTHER)
        with monkeypatch.context() as patch:
            patch.setattr("agentbridge.core.oa_observation_notice.notify", failed_publication)
            oa_observation_progress.after_success(db, row)
        assert publications == [True] and db.in_transaction
    assert [r["title"] for r in request(ctx, "GET", PATH)[2]["items"]] == [LABELS[OTHER]]
    with ctx.app.store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        oa_observation_progress.after_success(db, row)
    assert len(request(ctx, "GET", PATH)[2]["items"]) == 2


def test_standalone_operation_store_has_no_workspace_and_creates_no_schema():
    with sqlite3.connect(":memory:") as db:
        db.row_factory = sqlite3.Row
        with pytest.raises(RuntimeError):
            _publish(db)
        db.execute("BEGIN IMMEDIATE")
        assert not _publish(db)
        assert db.in_transaction and not db.execute("SELECT 1 FROM sqlite_master").fetchone()
