"""Offline autonomy probes. Run from the root of E or C with this file's absolute path.

python tests/support/native_autonomy_experiment.py --group C --out /tmp/synthetic-C.jsonl
Runs the actual Central, OpenClaw native loop and the loop NanoBot and Pi share.
Channel events, provider decisions, business records and delivery peers are synthetic.
The model double is intentionally independent of the hidden variant and subject.
"""
import argparse
import asyncio
from collections import Counter
from hashlib import sha256
from itertools import product
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from native_autonomy_cases import INITIAL, PROMPTS, SyntheticReads, scripted_decision

ROOT = Path.cwd()
sys.path[:0] = [str(ROOT), str(ROOT / "integrations/nanobot-agentbridge")]
from nanobot_agentbridge.native_turn import native_turn
from agentbridge.core import conversation_context as context, conversation_memory as memory
from agentbridge.core import conversation_tool_catalog as catalog, conversations as conv
from agentbridge.core.store_transactions import store_transaction
from tests import test_native_cross_endpoint as cross, test_native_six_endpoints as six

ACCOUNTS = ("synthetic-a", "synthetic-b")
PRIMARY = ("X01", "X02", "X03")
CLOCK = 1798336800  # 2026-12-27 10:00 Asia/Shanghai
FEATURES = dict(oa=True, smartlight=True, taihua=True, yuque=True, links=True)
JS = Path(__file__).with_name("native_autonomy_openclaw.mjs")
GROUPS = ("E", "E-only-a", "C", "rollback")
ABLATIONS = ("routing", "domain", "routing+domain", "link", "period", "edit", "count")


def ablate(mp, name):
    """Restore one narrow rule or remove one input in an isolated C process."""
    from agentbridge.core import conversation_skills as skills, conversation_tool_links as links
    from agentbridge.core import conversation_tool_progress as progress, conversation_tool_scope as scope

    if "routing" in name:
        old = catalog.legacy_request
        mp.setattr(catalog, "legacy_request", lambda text, route: old(text, dict(route, autonomy=False)))
    if "domain" in name:
        mp.setattr(scope, "enabled", lambda state: False)
    if name == "link":
        intended = links._intended
        mp.setattr(links, "_intended", lambda p, s, t, **kw: intended(p, s, t, autonomous=False))
    if name == "period":
        select = memory.select
        mp.setattr(memory, "select", lambda db, row, fields, cache: select(db, row, fields - {"period"}, cache))
    if name == "edit":
        choice = skills.native_choice
        mp.setattr(skills, "native_choice",
                   lambda claim: claim.message not in PROMPTS["X03"] and choice(claim))
    if name == "count":
        original = progress.start

        def counted(db, service, row, state, audience):
            with mp.context() as patch:
                patch.setitem(state["route"], "autonomy", False)
                return original(db, service, row, state, audience)

        mp.setattr(progress, "start", counted)


def business_answers(prompt, system, history, names, results, events, initial):
    choice = "forced_tool" if "仅统计各页实际返回条数" in system else "model_choice"
    events.append(dict(kind=choice if names else "no_tools", tools=sorted(names),
                       results=[key for key, _ in results], hasPeriod="自然周" in str(history) + system,
                       hasDraft="合成项目" in str(history)))
    if initial:
        return initial
    output = scripted_decision(prompt, system, history, names, results)
    events[-1]["proposed"] = [c["key"] for c in output] if isinstance(output, list) else []
    if isinstance(output, str) and output.startswith("缺少"):
        events[-1]["missing"] = output
    return output


async def python_loop(op, opened, events, initial):
    class Session:
        async def call_tool(self, tool, params, meta):
            assert tool == "agentbridge_host_conversation"
            result = op(params["action"], **params["data"])
            return SimpleNamespace(isError=False, structuredContent=result)

    async def generate(system, history, check, native):
        await check()
        results = [(call["key"], json.loads(ret["content"])) for group in native["groups"]
                   for call, ret in zip(group["calls"], group["results"], strict=True)]
        return business_answers(native["prompt"], system, history, {t["name"] for t in native["tools"]},
                                results, events, initial)

    scope = {k: opened[k] for k in ("turnId", "snapshotId")}
    answer, proof = await native_turn(Session(), {}, scope, opened, opened["toolSession"]["prompt"], generate)
    return answer, {**scope, **proof}


def openclaw_loop(op, opened, events, initial):
    with subprocess.Popen(["node", str(JS)], text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          env={"PATH": os.environ["PATH"]}) as proc:
        def send(data):
            print(json.dumps(data), file=proc.stdin, flush=True)

        try:
            scope = {k: opened[k] for k in ("turnId", "snapshotId")}
            send(dict(view=opened["toolSession"], scope=scope))
            for line in proc.stdout:
                data = json.loads(line)
                if "model" in data:
                    body = data["model"]
                    msgs = body["messages"]
                    names = {t["function"]["name"] for t in body.get("tools", [])}
                    keys = {c["id"]: c["function"]["name"] for m in msgs for c in m.get("tool_calls", [])}
                    results = [(keys[m["tool_call_id"]], json.loads(m["content"])) for m in msgs if m["role"] == "tool"]
                    idx = max(i for i, m in enumerate(msgs) if m["role"] == "user")
                    out = business_answers(msgs[idx]["content"], msgs[0]["content"], msgs[1:idx], names, results,
                                           events, initial)
                    send(dict(answer=out) if isinstance(out, str) else dict(calls=out))
                elif "action" in data:
                    send(op(data["action"], **data["data"]))
                else:
                    proc.stdin.close()
                    assert proc.wait(timeout=5) == 0
                    return data["answer"], {**data["scope"], **data["receipt"]}
        finally:
            if proc.poll() is None:
                proc.kill()
    raise RuntimeError("Native loop stopped")


def remember_project(service, subject):
    for action, data in (
        ("settings", dict(reading=True, writing=True)),
        ("createProject", dict(label="合成周报")),
        ("save", dict(scope="project", field="period", value="week", audience="both", days=30)),
    ):
        with store_transaction(service.workspace) as db:
            cursor = conv.cursor(db, subject)
            memory.manage(db, subject, conv.endpoints(db, subject), dict(
                action="memory", operation=action, expectedRevision=cursor["revision"],
                conversationId=cursor["active"], memoryRevision=memory.settings(db, subject)["revision"],
                requestId=uuid4().hex, data=data))


def turn(service, start, subject, endpoint, prompt, events, initial=None):
    # The shared cross-endpoint helper expects all history inside toolSession.
    # A legacy edit may carry it at the top level. Record that path before the
    # helper's native-only check, without altering the host response.
    class PlainHistory(Exception):
        pass

    original = cross.turns.host_call

    def capture(*args, **kwargs):
        response = original(*args, **kwargs)
        if (args[4] == "open" and response.get("mode") == "shared" and response.get("history")
                and "toolSession" not in response and "directReply" not in response and not initial):
            events.append(dict(kind="no_tools", proposals=bool(response.get("proposals")),
                               hasDraft="合成项目" in str(response["history"])))
            raise PlainHistory
        return response

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(cross.turns, "host_call", capture)
        try:
            send, opened = start(endpoint, prompt, capture_open=True)
        except PlainHistory:
            return None

    def op(action, **data):
        verdict = send(action, **data)
        if action == "toolStep" and verdict.get("mode") == "direct":
            events.append(dict(kind="central_direct"))
        return verdict

    proof = {k: opened[k] for k in ("turnId", "snapshotId")}
    if "toolSession" in opened:
        if endpoint.startswith("openclaw"):
            text, proof = openclaw_loop(op, opened, events, initial)
        else:
            text, proof = asyncio.run(python_loop(op, opened, events, initial))
    elif "directReply" in opened:
        events.append(dict(kind="central_direct"))
        text = opened["directReply"]
    else:
        events.append(dict(kind="no_tools", proposals=bool(opened.get("proposals"))))
        if not initial:
            return None
        system = opened.get("skillSystem")
        assert op("check", **proof, attempt=1, loadedHash=cross._hash(system) if system else None)["allowed"]
        text = initial
    assert op("finish", **proof, answer=text)["allowed"]
    assert op("deliver", answerHash=cross._hash(text))["allowed"]
    if endpoint.endswith("-telegram"):
        assert op("present", answerHash=cross._hash(text), messageIds=[start.next_message()],
                  complete=True, presentationVersion=2, partCount=1)["allowed"]
    else:
        with store_transaction(service.workspace) as db:
            cursor = conv.cursor(db, subject)
            view = cross.base._signed_web_view(db, service, subject, cursor["active"])
            context.presented(db, subject, conv.endpoints(db, subject),
                              dict(context=view, expectedRevision=cursor["revision"]))
    return text


def run_case(group, subject, endpoint, case, prompt_index, variant, swap=False, debug=False, ablation=None):
    assert group in GROUPS
    started = time.monotonic()
    row = dict(group=group, endpoint=endpoint, case=case, variant=variant, wording=prompt_index,
               subject=subject, swap=swap, events=[], outcome="failed", ablation=ablation)
    data_owner = ACCOUNTS.index(subject) ^ int(swap)
    reads = SyntheticReads(subject, endpoint, variant, ("A47", "B81")[data_owner], case)
    with tempfile.TemporaryDirectory() as directory, pytest.MonkeyPatch.context() as mp:
        # Only the business clock is fixed. Keep a real monotonic timer and SQLite's own clock.
        mp.setattr(time, "time", lambda: CLOCK + time.monotonic() - started)
        mp.setattr(socket.socket, "connect", lambda *_: pytest.fail("Unexpected network connection"))
        mp.setattr(cross, "OWNER", subject)
        mp.setattr(six, "OWNER", subject)
        service, start, visible = cross.conversation.__wrapped__(Path(directory), mp)
        mp.setattr(service, "invoke", reads)
        rules = [{**r, **FEATURES} for r in json.loads(os.environ[catalog.ROUTES])]
        if group == "C":
            settings = dict(version=2, subjects=list(ACCOUNTS),
                            routes=[{k: v for k, v in r.items() if k != "subject"} for r in rules])
        else:
            accounts = ACCOUNTS[:1] if group == "E-only-a" else ACCOUNTS
            settings = [dict(r, subject=account) for r in rules for account in accounts]
        mp.setenv(catalog.ROUTES, json.dumps(settings))
        if case == "X03":
            remember_project(service, subject)
            old = f"合成项目{reads.label}上期周报\n\n上期共 8 条。"
            assert turn(service, start, subject, endpoint, INITIAL, [], old) == old
        prompt = PROMPTS[case][prompt_index]
        if ablation:
            ablate(mp, ablation)
        try:
            text = turn(service, start, subject, endpoint, prompt, row["events"])
            if text is not None and visible()[-1] == text and reads.passed(case, text):
                row["outcome"] = "passed"
            if debug:
                print(case, endpoint, row["outcome"], text, reads.calls, file=sys.stderr)
        except (AssertionError, PermissionError, KeyError, ValueError, RuntimeError) as exc:
            row["exception"] = type(exc).__name__
            if debug:
                raise
    row["calls"] = [name for name, _ in reads.calls]
    row["elapsedMs"] = round((time.monotonic() - started) * 1000)
    return row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--group", required=True, choices=GROUPS)
    parser.add_argument("--ablate", choices=ABLATIONS)
    parser.add_argument("--cases", nargs="+", choices=PROMPTS, default=PRIMARY)
    parser.add_argument("--endpoints", nargs="+", choices=cross.ENDS, default=cross.ENDS)
    parser.add_argument("--swap", action="store_true")
    parser.add_argument("--debug", action="store_true")
    parser.add_argument("--quick", action="store_true", help="first subject, first wording and V1 only")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if args.ablate and args.group != "C":
        parser.error("Ablations require C")
    if not __debug__:
        raise RuntimeError("Run with assertions enabled")
    summary = Counter()
    subjects = ACCOUNTS[:1] if args.quick else ACCOUNTS
    with args.out.open("x") as out:
        for case, endpoint, subject in product(args.cases, args.endpoints, subjects):
            for prompt, variant in product(range(1 if args.quick else len(PROMPTS[case])), range(1 if args.quick else 2)):
                row = run_case(args.group, subject, endpoint, case, prompt, variant, args.swap, args.debug, args.ablate)
                print(json.dumps(row, ensure_ascii=False, sort_keys=True), file=out, flush=True)
                summary[case, row["outcome"]] += 1
    print(args.group, sorted(summary.items()), sha256(args.out.read_bytes()).hexdigest())


if __name__ == "__main__":
    main()
