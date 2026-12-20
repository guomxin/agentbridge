"""Observe one real, isolated Workspace echo per account and correlate the original runs."""
from contextlib import ExitStack
from hashlib import sha256
import json
import os
import re
import secrets
import stat
import tempfile
import threading
import time
from unittest.mock import patch


_SLOTS = ("first", "second")
_PROMPT = "请原样回复这个随机串，不调用工具，不加标点或解释。 "
_FIELDS = ("subjectSha256", "markerSha256", "runSha256", "captureSha256", "dispatchSha256")


def _digest(text):
    return sha256(text.encode()).hexdigest()


def _capture(path, started=0):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_mtime_ns < started):
            raise ValueError("Expected a fresh owner-only Workspace capture")
        data = stream.read(1024)
    # Only the two visible messages belong in a capture, never unrelated history.
    lines = data.decode("utf-8").splitlines()
    if (len(lines) != 2 or not re.fullmatch(r"AB-[0-9a-f]{32}", lines[1])
            or lines[0] != _PROMPT + lines[1]):
        raise ValueError("Expected only the exact Workspace question and echo on separate lines")
    return lines[1], sha256(data).hexdigest()


def verify_captures(directory, rows):
    """Recheck the saved evidence without retaining a live fixture or any credentials."""
    if not isinstance(rows, list) or len(rows) != 2:
        raise ValueError("Two Workspace observations required")
    for slot, row in zip(_SLOTS, rows):
        if (not isinstance(row, dict) or set(row) != set(_FIELDS)
                or not all(isinstance(v, str) and re.fullmatch(r"[0-9a-f]{64}", v) for v in row.values())):
            raise ValueError("Invalid Workspace observation digests")
        marker, capture = _capture(directory / (slot + ".txt"))
        if row["markerSha256"] != _digest(marker) or row["captureSha256"] != capture:
            raise ValueError("Workspace capture changed after observation")
    if any(rows[0][field] == rows[1][field] for field in _FIELDS):
        raise ValueError("Workspace accounts must have independent runs and captures")


def _correlate(db, store, account, host, marker, capture):
    binding = store._view_host(db, account)
    if not binding or binding["host_type"] != host:
        raise ValueError("Unexpected Workspace host selection")
    # The isolated timeline must contain exactly this pair, including across
    # other users. Check the original endpoint, request and host completion.
    entries = db.execute("""
        SELECT user_subject, source_endpoint_id, role, text, dedupe_key FROM user_timeline
        WHERE instr(text, ?) > 0 ORDER BY sequence
    """, (marker,)).fetchall()
    owner = account["user_subject"]
    if (len(entries) != 2 or [(r["role"], r["text"]) for r in entries] !=
            [("user", _PROMPT + marker), ("assistant", marker)]
            or any(r["user_subject"] != owner or r["source_endpoint_id"] != binding["endpoint_id"]
                   for r in entries)):
        raise ValueError("Unexpected or cross-account Workspace timeline")
    matches = db.execute("""
        SELECT d.*, e.payload_json FROM agent_host_dispatches d
        LEFT JOIN agent_host_dispatch_events e
          ON d.dispatch_id=e.dispatch_id AND e.event_name='host_dispatch_completed'
        WHERE d.user_subject=? AND 'message:' || d.message_key=?
    """, (owner, entries[0]["dedupe_key"])).fetchall()
    if len(matches) != 1 or not matches[0]["payload_json"]:
        raise ValueError("Expected exactly one completed Workspace dispatch")
    row = matches[0]
    event = json.loads(row["payload_json"])
    run = row["accepted_run_id"]
    if (row["account_id"] != account["account_id"] or row["agent_host"] != host
            or row["instance_id"] != binding["instance_id"] or row["origin_endpoint_id"] != binding["endpoint_id"]
            or row["host_binding_ref"] != binding["endpoint_key"] or row["conversation_ref"] != binding["session_key"]
            or row["attachment_refs_json"] != "[]" or row["state"] != "completed" or row["had_tool_activity"]
            or not run or entries[1]["dedupe_key"] != "message:workspace:assistant:" + run
            or event.get("type") != "chat" or event.get("state") != "final" or event.get("runId") != run
            or event.get("text") != marker or event.get("hadToolActivity")):
        raise ValueError("Workspace echo did not match the original tool-free host run")
    return {"subjectSha256": _digest(owner), "markerSha256": _digest(marker),
            "runSha256": _digest(run), "captureSha256": capture, "dispatchSha256": _digest(row["dispatch_id"])}


def _serve(stack, app, domain, account):
    from agentbridge.workspace.server import create_workspace_http_server, validate_workspace_server_config
    from tests.support.interaction_acceptance import free_port
    from tests.support.workspace_host_acceptance import add_fixture_signin
    from tests.test_workspace import PASSWORD

    port = free_port()
    origin = f"http://{domain}:{port}"
    config = validate_workspace_server_config(host="127.0.0.1", port=port, public_base_url=origin,
                                              tls_cert=None, tls_key=None)
    server = stack.enter_context(create_workspace_http_server(config=config, application=app))
    add_fixture_signin(server, origin, {account["username"]: PASSWORD})
    thread = threading.Thread(target=server.serve_forever, args=(0.1,), daemon=True)
    thread.start()
    stack.callback(thread.join)
    stack.callback(server.shutdown)
    return origin + "/fixture-signin"


def _echo_only(app, prompts):
    """Limit the disposable, local sign-in pages to their two reviewed sends."""
    send = app.send_chat_stream
    lock = threading.Lock()

    def checked(account, *, message, **options):
        key = (account["account_id"], account["user_subject"])
        with lock:
            if (key not in prompts or prompts[key] != message or options.get("attachments")
                    or options.get("skill_trial") or options.get("continuation_task_id")):
                raise ValueError("Only the unused Workspace echo for this account is allowed")
            del prompts[key]
        return send(account, message=message, **options)

    return patch.object(app, "send_chat_stream", checked)


def observe(app, accounts, host, directory, timeout, *, progress=None):
    """Wait for captures from two distinct Chrome Workspace origins on loopback."""
    if (host not in {"openclaw", "nanobot"} or len(accounts) != 2
            or any(accounts[0][k] == accounts[1][k] for k in ("account_id", "user_subject", "username"))):
        raise ValueError("Two distinct Workspace accounts required")
    expected = {directory / "observation-progress.json"} if progress else set()
    if (directory.is_symlink() or directory.stat().st_mode & 0o077 or directory.stat().st_uid != os.getuid()
            or set(directory.iterdir()) != expected):
        raise ValueError("Expected a fresh private Workspace evidence directory")
    with ExitStack() as stack:
        ready = {"host": host}
        prompts = {(a["account_id"], a["user_subject"]): _PROMPT + "AB-" + secrets.token_hex(16)
                   for a in accounts}
        stack.enter_context(_echo_only(app, prompts.copy()))
        stack.enter_context(patch.object(app, "start_workbench", return_value=None))
        for slot, domain, account in zip(_SLOTS, ("127.0.0.1", "localhost"), accounts):
            ready[slot] = {"url": _serve(stack, app, domain, account),
                           "prompt": prompts[account["account_id"], account["user_subject"]]}
            if progress:
                progress.checked(slot)
        started = time.time_ns()
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False) as stream:
            json.dump(ready, stream, ensure_ascii=False)
        os.replace(stream.name, directory / "ready.json")
        if progress:
            progress.begin("page_echo")
        captures = {}
        deadline = time.monotonic() + timeout
        while len(captures) < len(_SLOTS):
            for slot in _SLOTS:
                path = directory / (slot + ".txt")
                if slot in captures or not os.path.lexists(path):
                    continue
                marker, capture = _capture(path, started)
                if ready[slot]["prompt"] != _PROMPT + marker:
                    raise ValueError("Workspace capture does not match this account's fresh challenge")
                captures[slot] = marker, capture
                if progress:
                    progress.checked(slot)
            if len(captures) == len(_SLOTS):
                break
            if time.monotonic() >= deadline:
                raise TimeoutError("Two Workspace captures required before the observation deadline")
            time.sleep(0.2)
        if progress:
            progress.begin("backend_match")
        rows = []
        with app.store._connect() as db:
            db.execute("BEGIN")
            for slot, account in zip(_SLOTS, accounts):
                marker, capture = captures[slot]
                rows.append(_correlate(db, app.store, account, host, marker, capture))
                if progress:
                    progress.checked(slot)
        verify_captures(directory, rows)
        return rows
