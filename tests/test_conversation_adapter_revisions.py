"""A native adapter update must not silently revoke or transfer a shared conversation."""

from hashlib import sha256
import sqlite3

import pytest

from agentbridge.admin.stores import AdminAuditStore
from agentbridge.core import conversation_adapter_revisions as revisions
from agentbridge.core import conversations as conv
from tests import test_conversation_media as media

chat, projection = media.chat, media.projection


def step(db, audit, *, host="pi", revision=37, patch=26, directory=True, **changes):
    label, prefix = ("Pi", "0.1.") if host == "pi" else ("NanoBot", "0.3.")
    reason = f"发布已审核的 {label} 适配器补丁"
    if directory:
        db.execute(
            "INSERT INTO workspace_host_directory_audit VALUES(?,?,?,?)",
            (host, revision, "native-publish", reason),
        )
    fields = dict(
        actor={"username": "native-publish", "role": "admin"},
        request_ip="local-release",
        action="workspace.host.adapter-version",
        target_type="workspace_host",
        target_id=host,
        reason=reason,
        result="succeeded",
        before={"revision": revision - 1, "version": prefix + str(patch - 1)},
        after={"revision": revision, "version": prefix + str(patch), "candidate": f"{revision:012x}"},
    )
    audit.append(connection=db, **(fields | changes))
    return dict(
        host=host,
        instance=host,
        revision=revision,
        adapter_version=prefix + str(patch),
        version=prefix + str(patch),
        all_subjects=0,
        credential="current",
        credential_ref="ref",
        endpoint_id="web",
        session_key="private",
    )


@pytest.fixture
def registry(tmp_path):
    path = tmp_path / "r.db"
    audit = AdminAuditStore(path)
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.execute("""CREATE TABLE workspace_host_directory_audit (
                   instance_id TEXT, revision INTEGER, actor TEXT, reason TEXT,
                   PRIMARY KEY(instance_id, revision))""")
    try:
        yield db, audit
    finally:
        db.close()


@pytest.mark.parametrize("host,patch", [("pi", 26), ("nanobot", 18)])
def test_only_the_contiguous_reviewed_suffix_is_eligible(registry, host, patch):
    db, audit = registry
    step(db, audit, host=host, revision=22, patch=patch)
    row = step(db, audit, host=host, revision=23, patch=patch + 1)
    assert revisions.previous(db, row) == (22, 21)
    assert not revisions.previous(db, dict(row, all_subjects=1))
    assert not revisions.previous(db, dict(row, host="openclaw"))
    assert not revisions.previous(db, dict(row, version="0.3.99"))
    assert not revisions.previous(db, dict(row, revision=24))
    # A missing record, a revoked/re-enabled instance, or an intervening grant
    # change cannot be bridged by the next legitimate patch.
    db.execute("DELETE FROM workspace_host_directory_audit WHERE revision=22")
    assert revisions.previous(db, row) == (22,)
    db.execute("UPDATE workspace_host_directory_audit SET reason='重新授权' WHERE revision=23")
    assert not revisions.previous(db, row)


@pytest.mark.parametrize(
    "changes",
    [
        {"directory": False},
        {"action": "workspace.host.save"},
        {"target_type": "other"},
        {"target_id": "other"},
        {"result": "denied"},
        {"reason": "恢复原 Pi 适配器版本"},
        {"request_ip": "remote"},
        {"actor": {"username": "other", "role": "admin"}},
        {"actor": {"username": "native-publish", "role": "auditor"}},
        {"before": {"version": "0.1.24", "revision": 36}},
        {"before": {"version": "0.1.25", "revision": 37}},
        {"after": {"revision": 37, "version": "0.1.26", "candidate": "invalid"}},
        {"after": {"revision": 37, "version": "0.1.26", "candidate": "a" * 12, "subjects": []}},
    ],
)
def test_untrusted_or_incomplete_transition_never_matches(registry, changes):
    db, audit = registry
    row = step(db, audit, **changes)
    assert not revisions.previous(db, row)


def test_cannot_substitute_identity_pairing_or_oid_after_audited_patch(registry):
    db, audit = registry
    row = step(db, audit)
    end = dict(endpoint_id="telegram", endpoint_key="telegram:1:7", conversation_ref="chat")

    def proofs(r=row, e=end, subject="owner", proof="same"):
        return conv._generations(r, subject, e, proof, revisions.previous(db, r))

    current, original = proofs()
    assert current != original
    assert original == conv.digest(
        "owner", "pi", "current", "ref", "web", "private", 36, "telegram", "telegram:1:7", "chat", "same"
    )
    for key in ("credential", "credential_ref", "endpoint_id", "session_key", "instance"):
        assert original not in proofs(r={**row, key: "other"})
    for key in end:
        assert original not in proofs(e={**end, key: "other"})
    assert original not in proofs(proof="revoked and paired again")
    assert original not in proofs(subject="another")
    step(db, audit, directory=False)
    assert not revisions.previous(db, row)


def test_telegram_uses_original_pairing_for_history_and_current_proof_for_choices(chat):
    p = chat.start()
    assert chat.call("check", attempt=1, **p)["allowed"]
    assert chat.call("finish", answer="reply", **p)["allowed"]
    receipt = {"answerHash": sha256(b"reply").hexdigest(), "messageIds": [4, 5], "complete": True}
    assert chat.call("present", **receipt)["allowed"]
    chat.routes["pi"].update(generation="now", generations=("now", "first"))
    assert "shared" in chat.command(6, "/threads")
    with chat.store._connect() as db:
        assert db.execute("SELECT generation FROM conversation_choices").fetchone()[0] == "now"
    assert chat.call("receive", 8, replyTo=5, headProtocol=1)["mode"] == "shared"
    with chat.store._connect() as db:
        assert (
            db.execute("SELECT selected FROM conversation_turn_contexts WHERE selection='reply'").fetchone()[
                0
            ]
            == 1
        )
        assert conv.members(db, chat.cid)["pi"] == "first"
        chat.routes["pi"]["generation"] = "relinked"
        assert not conv.available(db, chat.cid, chat.routes)
    assert "shared" not in chat.command(10, "/threads")


def test_new_page_in_prepatch_conversation_keeps_pinned_source(chat, projection):
    chat.routes["pi"].update(generation="now", generations=("now", "first"))
    assert "第 1 个文件" in media.upload(chat, 10, [media.attachment(media.pdf("SELECTED"))])
    assert "SELECTED" in media.send(chat, 20, "提取第 1 个文件第 1 页", host="nanobot")["directReply"]
    with chat.store._connect() as db:
        assert db.execute("SELECT generation FROM conversation_media_origins").fetchone()[0] == "first"


@pytest.mark.parametrize(
    "host,label,before_ver,after_ver",
    [
        ("pi", "Pi", "0.1.28", "0.2.0"),
        ("nanobot", "NanoBot", "0.3.20", "0.4.0"),
        ("openclaw", "OpenClaw", "0.4.155", "0.5.0"),
    ],
)
def test_audited_minor_version_bump_and_openclaw_supported_with_cache(registry, host, label, before_ver, after_ver):
    db, audit = registry
    reason = f"发布已审核的 {label} 适配器版本"
    db.execute(
        "INSERT INTO workspace_host_directory_audit VALUES(?,?,?,?)",
        (host, 40, "native-publish", reason),
    )
    audit.append(
        connection=db,
        actor={"username": "native-publish", "role": "admin"},
        request_ip="local-release",
        action="workspace.host.adapter-version",
        target_type="workspace_host",
        target_id=host,
        reason=reason,
        result="succeeded",
        before={"revision": 39, "version": before_ver},
        after={"revision": 40, "version": after_ver, "candidate": "abcdef012345"},
    )
    row = dict(
        host=host,
        instance=host,
        revision=40,
        adapter_version=after_ver,
        version=after_ver,
        all_subjects=0,
        credential="current",
        credential_ref="ref",
        endpoint_id="web",
        session_key="private",
    )
    assert revisions.previous(db, row) == (39,)
    # Cached hit still invalidates immediately when audit trail is mutated.
    assert revisions.previous(db, row) == (39,)
    db.execute("UPDATE workspace_host_directory_audit SET reason='重新授权' WHERE instance_id=?", (host,))
    assert revisions.previous(db, row) == ()


def test_major_bump_and_version_jump_rejected(registry):
    db, audit = registry
    for idx, (before_ver, after_ver) in enumerate([("0.1.28", "1.0.0"), ("0.1.28", "0.3.0"), ("0.1.28", "0.1.27")], start=1):
        rev = 50 + idx
        reason = "发布已审核的 Pi 适配器版本"
        db.execute(
            "INSERT INTO workspace_host_directory_audit VALUES(?,?,?,?)",
            ("pi", rev, "native-publish", reason),
        )
        audit.append(
            connection=db,
            actor={"username": "native-publish", "role": "admin"},
            request_ip="local-release",
            action="workspace.host.adapter-version",
            target_type="workspace_host",
            target_id="pi",
            reason=reason,
            result="succeeded",
            before={"revision": rev - 1, "version": before_ver},
            after={"revision": rev, "version": after_ver, "candidate": f"{rev:012x}"},
        )
        row = dict(
            host="pi",
            instance="pi",
            revision=rev,
            adapter_version=after_ver,
            version=after_ver,
            all_subjects=0,
            credential="current",
            credential_ref="ref",
            endpoint_id="web",
            session_key="private",
        )
        assert revisions.previous(db, row) == ()
