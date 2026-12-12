"""Account-wide metadata and read receipts using the authenticated production HTTP routes."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from tests.authorization_fixtures import grant_permissions
from tests.test_workspace import _request
from tests.test_workspace_watches import http_context, request, seed, _snapshot  # noqa: F401

PATH = "/api/notifications"


def publish(ctx, kind, *, web=True, age=0):
    owner = "user-a"
    service, account = ctx.service, ctx.accounts[owner]
    stamp = datetime.now(timezone.utc) - timedelta(days=age)
    day, at = stamp.date().isoformat(), stamp.isoformat()
    with service.tasks._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        entry = None
        if web:
            key = ("taihua-log:" if kind == "log" else "oa-daily-digest:scheduled:") + day
            row, _ = service.tasks._append_timeline_message_in_connection(
                db, user_subject=owner, source_endpoint_id=account["endpoint_id"], message_key=key,
                role="assistant", text="private-body-not-in-inbox", enqueue_notifications=False,
                payload={"oaDailyDigest": {"localDate": day, "trial": False}} if kind == "digest" else {})
            entry = row["entry_id"]
            db.execute("UPDATE user_timeline SET created_at=? WHERE entry_id=?", (at, entry))
        if kind == "log":
            db.execute("INSERT INTO taihua_log_checks VALUES (?,?,?,1,?,?,'published',?,?)",
                       (owner, day, account["account_id"], at, at, entry, None if web else day))
        else:
            db.execute("INSERT INTO oa_digest_runs VALUES (?,?,1,?,?,?,?)",
                       (owner, day, at, at, entry, None if web else day))


def setup_log(ctx):
    grant_permissions(ctx.service.user_grants, "user-a", ["taihua.work_log.my.read", "oa.workflow.read", "oa.workflow.watch"])
    sessions = ctx.service.sessions
    session = sessions.get_or_create(user_subject="user-a", system_id="taihua", expected_principal_ref="Alice")
    sessions.activate(session["session_id"], observed_principal_ref="Alice")


def change(ctx, item, name):
    return ctx.service.business_watch.store.apply_observation(
        item["watch_id"], user_subject="user-a", expected_version=item["version"], snapshot=_snapshot(name))["watch"]


def test_inbox_is_account_wide_and_never_republishes(http_context):
    ctx = http_context
    setup_log(ctx)
    for kind in ("log", "digest"):
        publish(ctx, kind)
        publish(ctx, kind, age=1, web=False)
        publish(ctx, kind, age=31)
    change(ctx, seed(ctx), "新节点")
    status, headers, result = request(ctx, "GET", PATH)
    assert status == 200 and headers["Cache-Control"] == "no-store"
    assert [x["kind"] for x in result["items"]] == ["watch", "digest", "log"]
    assert not result["hasMore"] and all(not x["read"] for x in result["items"])
    assert "private-body" not in str(result) and "新节点" not in str(result)
    for host in ("nanobot", "pi", "openclaw"):
        assert ctx.app.notifications({**ctx.accounts["user-a"], "_workspace_view_instance":host}) == result
    assert not request(ctx, "GET", PATH, subject="user-b")[2]["items"]
    grant_permissions(ctx.service.user_grants, "user-a", [])
    assert not request(ctx, "GET", PATH)[2]["items"]
    assert not ctx.workers and not ctx.read.called and not ctx.service.tasks.list_outbox(user_subject="user-a")


def test_batch_receipts_cannot_consume_new_changes_or_be_replayed_across_owners(http_context):
    ctx = http_context
    first = change(ctx, seed(ctx), "first")
    item, = request(ctx, "GET", PATH)[2]["items"]
    def mark(**opts):
        return request(ctx, "POST", PATH + "/read", body={"ids":[item["id"]]}, **opts)
    assert mark(subject="user-b")[0] == 400
    assert not request(ctx, "GET", PATH)[2]["items"][0]["read"]
    change(ctx, seed(ctx, number=2), "second")
    with ThreadPoolExecutor(2) as pool:
        answers = list(pool.map(lambda _: mark(), range(2)))
    for status, _, response in answers:
        assert status == 200 and [x["read"] for x in response["items"]] == [False, True]
    assert request(ctx, "GET", PATH)[2] == answers[0][2]
    change(ctx, first, "another change")
    assert mark()[0] == 400
    current = request(ctx, "GET", PATH)[2]["items"]
    assert len(current) == 2 and not any(x["read"] for x in current)
    assert request(ctx, "POST", PATH + "/read", body={"ids":[current[0]["id"], item["id"]]})[0] == 400
    assert request(ctx, "GET", PATH)[2]["items"] == current
    with ctx.app.store._connect() as db:
        assert db.execute("SELECT count(*) FROM workspace_notification_reads").fetchone()[0] == 1


def test_auth_and_session_scope(http_context):
    ctx = http_context
    watch = change(ctx, seed(ctx), "changed")
    assert _request(ctx.port, "GET", PATH)[0] == 401
    assert _request(ctx.port, "POST", PATH + "/read", origin=ctx.origin, cookies=ctx.cookies["user-a"],
                    body={"ids":["0"*64]})[0] == 401
    for body in ({}, {"ids":[]}, {"ids":[1]}, {"ids":["a"*64]*101}, {"ids":["a"*64], "subject":"user-b"}):
        assert request(ctx, "POST", PATH + "/read", body=body)[0] == 400
    assert request(ctx, "GET", PATH)[2]["items"][0]["watchId"] == watch["watch_id"]
    ctx.service.sessions.mark_expired(ctx.sessions["user-a"]["session_id"], "test", source="test")
    assert not request(ctx, "GET", PATH)[2]["items"]


def test_rebinding_hides_prior_identity_and_rejects_old_receipts(http_context):
    ctx = http_context
    setup_log(ctx)
    publish(ctx, "log")
    publish(ctx, "digest")
    change(ctx, seed(ctx), "流程变化")
    old = request(ctx, "GET", PATH)[2]["items"]
    assert len(old) == 3
    sessions = ctx.service.sessions
    for system in ("oa", "taihua"):
        sid = sessions.find(user_subject="user-a", system_id=system)["session_id"]
        sessions.rebind_expected_principal(sid, expected_principal_ref="Carol", reason="fixture")
        sessions.activate(sid, observed_principal_ref="Carol")
    assert not request(ctx, "GET", PATH)[2]["items"]
    assert request(ctx, "POST", PATH + "/read", body={"ids":[x["id"] for x in old]})[0] == 400


def test_reserved_digest_metadata_required_and_trial_not_shown(http_context):
    ctx = http_context
    publish(ctx, "digest")
    with ctx.app.store._connect() as db:
        db.execute("DELETE FROM oa_digest_runs")
    assert len(request(ctx, "GET", PATH)[2]["items"]) == 1  # original publisher
    with ctx.app.store._connect() as db:
        db.execute("UPDATE user_timeline SET payload_json=json_set(payload_json,'$.oaDailyDigest.trial',json('true'))")
    assert not request(ctx, "GET", PATH)[2]["items"]
