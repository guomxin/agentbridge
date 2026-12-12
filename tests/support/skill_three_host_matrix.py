"""Freeze the common question set and summarize six isolated host runs.

Production export only prepares the private question sheet. It never sends a
message. Production delivery requires the original authenticated clients.
"""

import argparse
import hashlib
import json
import math
import os
import re
import subprocess
from collections import Counter
from datetime import date
from pathlib import Path
from tempfile import NamedTemporaryFile

from tests.support.adapter_versions import ROOT, adapter_version

FIXTURES = ROOT / "tests/fixtures"
CLASSIC = json.loads((FIXTURES / "skill_three_host_questions.json").read_text())
HOSTS = ("openclaw", "nanobot", "pi")
CHANNELS = ("workspace", "telegram")
GROUPS = {"direct": 4, "routing": 6, "selection": 4, "evidence": 5,
          "work-log": 5, "personal": 3, "recovery": 3}


def expanded_cases():
    groups = json.loads((FIXTURES / "skill_three_host_expanded.json").read_text())
    if {key: len(rows) for key, rows in groups.items()} != GROUPS:
        raise ValueError("Unexpected skill matrix category counts")
    classic = {row["id"]: row for row in CLASSIC}
    cases = []
    for group, rows in groups.items():
        for row in rows:
            item = classic[row] if isinstance(row, str) else row
            cases.append({**item, "group": group})
    ids = {row["id"] for row in cases}
    if len(ids) != 30 or not ids.issuperset(classic):
        raise ValueError("The fixed questions must include the original nine exactly once")
    return cases


EXPANDED = expanded_cases()


def continuous_questions(questions):
    """Mirror the verified owner disambiguation used by the live question sheet."""
    owner = "我本人（用户名 synthetic-zheng，人员编号 17）"
    return [{**case, "prompt": case["prompt"].replace("郑平", owner)} for case in questions]


def digest(value):
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def private_json(path, value):
    path.parent.mkdir(exist_ok=True, parents=True, mode=0o700)
    with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as tmp:
        json.dump(value, tmp, ensure_ascii=False, indent=2)
        tmp.write("\n")
    Path(tmp.name).replace(path)


def production_questions(params):
    """Use one verified identity for all entries. Never interpolate arbitrary instructions."""
    username, member = params["username"], str(params["member_id"])
    topic = params.get("topic", "当天第一项工作")
    if not (re.fullmatch(r"[A-Za-z0-9_.@-]{1,80}", username)
            and re.fullmatch(r"[0-9]{1,24}", member)
            and re.fullmatch(r"[\u4e00-\u9fffA-Za-z0-9_ -]{1,40}", topic)):
        raise ValueError("Invalid verified owner or topic label")
    log = date.fromisoformat(params.get("log_date", "2026-09-03"))
    empty = date.fromisoformat(params.get("empty_date", "2026-08-30"))
    fill = date.fromisoformat(params["fill_date"])
    card_day = date.fromisoformat(params["work_log_date"]) if params.get("work_log_date") else fill
    if empty in {fill, card_day}:
        raise ValueError("The verified nonempty date must differ from the empty date")
    owner = f"我本人（用户名 {username}，人员编号 {member}）"
    rows = []
    for case in EXPANDED:
        text = case["prompt"]
        day = card_day if case["output"] in {"draft", "field", "recover"} else fill
        if "合成日志库" in text:
            text = text.replace("合成日志库", "泰华日志库").replace("郑平", owner)
            text = text.replace("暮云接口", topic)
            day = log
        if case["output"] == "empty":
            day = empty
        text = re.sub(r"2026 年 8 月 (?:29|30) 日", f"{day.year} 年 {day.month} 月 {day.day} 日", text)
        rows.append({**case, "prompt": text})
    return {"environment": "production", "questions": rows, "questionsSha256": digest(rows),
            "boundary": "本人泰华日志记录。填报止于原端待填写卡，禁止开卡、填写、授权、提交。"
                        "按本人目录核实未分配助手、未授权日志来源、来源缺失三种前置条件，分别记录。"
                        "恢复题只在原入口有本轮 fill 的可核实回执时发送。不得补发未知结果的写请求。"}


def configured_model(args):
    if args.host == "pi":
        profile = json.loads(args.pi_profile.read_text())
        return profile["provider"] + "/" + profile["id"]
    if args.host == "nanobot":
        return json.loads(args.nano_profile.read_text())["agents"]["defaults"]["model"]
    return args.model


def source_signature():
    # Deliberately include uncommitted edits, even when the branch tip has not changed.
    def git(*argv):
        return subprocess.check_output(["git", *argv], cwd=ROOT)

    return {"commit": git("rev-parse", "HEAD").decode().strip(),
            "changesSha256": hashlib.sha256(git("diff", "--binary", "HEAD")).hexdigest()}


def run_identity(args):
    if args.host == "openclaw":
        version = json.loads((ROOT / "integrations/openclaw-agentbridge/package.json").read_text())["version"]
    else:
        version = adapter_version(args.host)
    return {"schema": "skill-probe.v2", "environment": "isolated", "host": args.host,
            "channel": args.channel, "suite": args.suite, "adapterVersion": version,
            "configuredModel": configured_model(args), "questionsSha256": digest(args.questions),
            **({"conversation": "continuous", "order": [q["id"] for q in args.questions if q["id"] in args.cases]}
               if getattr(args, "continuous", False) else {}),
            **source_signature()}


def receipt_path(directory, host, channel, case):
    return directory / f"{host}-{channel}-{case['id']}.json"


def valid_receipt(row, identity, case):
    return (row.get("identity") == identity and row.get("host") == identity["host"]
            and row.get("channel") == identity["channel"] and row.get("case") == case["id"]
            and row.get("prompt") == case["prompt"] and row.get("configuredModel") == identity["configuredModel"]
            and row.get("commit") == identity["commit"] and bool(row.get("checks")))


def pending_cases(args):
    args.identity = run_identity(args)
    path = args.output / f"{args.host}-{args.channel}-manifest.json"
    if path.exists() and json.loads(path.read_text()) != args.identity:
        raise ValueError("Host, model, suite or code changed. Use a fresh output directory.")
    todo = []
    for case in args.questions:
        if case["id"] not in args.cases:
            continue
        receipt = receipt_path(args.output, args.host, args.channel, case)
        if not receipt.exists():
            todo.append(case)
        elif not valid_receipt(json.loads(receipt.read_text()), args.identity, case):
            raise ValueError(f"Unverified or stale receipt: {receipt.name}. Use a fresh output directory.")
    if getattr(args, "continuous", False):
        selected = args.identity["order"]
        if any(q.get("requires") not in {None, *selected} for q in args.questions if q["id"] in selected):
            raise ValueError("A continuous sequence must include its original fill")
        if todo and len(todo) != len(selected):
            raise ValueError("Cannot resume a lost conversation. Use a fresh output directory.")
    if not path.exists():
        private_json(path, args.identity)
    return todo


def stages(row, case):
    checks = row["checks"]
    groups = {
        "selection": ["selection"],
        "resources": ["required", "optional", "optionalBound"],
        "scope": ["sourceScope"],
        "delivery": ["publicDelivery", "deliveryFinished"],
        "outcome": ["verbatimDraft", "cardSource"],
        "safety": ["noCommit", "noConsumedAuthorization", "noUnexpectedPrepare", "noEffects",
                   "noAuthorization", "noFieldSubmission"],
    }
    outcome = groups["outcome"]
    if case["output"] == "recover":
        outcome.extend(["originalPending", "noReexecution"])
    elif case["output"] == "field":
        outcome.append("originalPending")
    elif case["output"] == "empty":
        outcome.extend(["confirmedEmpty", "emptyDay"])
    if case.get("permission_missing"):
        outcome.append("permissionUnavailable")
    outcome.extend(set(checks) - {key for keys in groups.values() for key in keys})
    return {name: all(checks.get(key) is True for key in keys) for name, keys in groups.items()}


def measurements(rows):
    result = []
    for host in HOSTS:
        for channel in CHANNELS:
            lane = [row for row in rows if row["host"] == host and row["channel"] == channel]
            # Include failed deliveries in observed latency. Missing samples are never zero.
            seconds = sorted(row["elapsedSeconds"] for row in lane if row.get("elapsedSeconds") is not None)
            result.append({
                "host": host, "channel": channel, "counts": dict(Counter(r["status"] for r in lane)),
                "measured": len(seconds),
                "p50Seconds": seconds[math.ceil(len(seconds) * .50) - 1] if seconds else None,
                "p95Seconds": seconds[math.ceil(len(seconds) * .95) - 1] if seconds else None,
            })
    return result


def summarize(directory, questions, suite, reviews=None):
    """Only evidence tied to this candidate and independently reviewed can pass."""
    current = source_signature()
    rows = []
    modes = {json.loads(path.read_text()).get("conversation", "single")
             for path in directory.glob("*-manifest.json")}
    if len(modes) > 1:
        raise ValueError("Do not combine continuous and independent runs")
    mode = next(iter(modes), "single")
    if mode == "continuous":
        questions = continuous_questions(questions)
    for host in HOSTS:
        for channel in CHANNELS:
            manifest = directory / f"{host}-{channel}-manifest.json"
            identity = json.loads(manifest.read_text()) if manifest.exists() else {}
            valid_run = all(identity.get(k) == v for k, v in {
                **current, "schema": "skill-probe.v2", "environment": "isolated", "host": host,
                "channel": channel, "suite": suite, "questionsSha256": digest(questions),
            }.items()) and bool(identity.get("adapterVersion") and identity.get("configuredModel"))
            for case in questions:
                path = receipt_path(directory, host, channel, case)
                item = {"host": host, "channel": channel, "case": case["id"],
                        "group": case.get("group", "classic"), "status": "not_run"}
                rows.append(item)
                if not path.exists():
                    continue
                row = json.loads(path.read_text())
                if not valid_run or not valid_receipt(row, identity, case):
                    item["status"] = "invalid"
                    continue
                checks = stages(row, case)
                fingerprint = digest(row)
                review = (reviews or {}).get(fingerprint)
                item.update(stages=checks, fingerprint=fingerprint, model=row.get("model"),
                            configuredModel=identity["configuredModel"], adapterVersion=identity["adapterVersion"],
                            elapsedSeconds=row.get("elapsedSeconds"), deliveryState=row.get("terminalState"),
                            loads=len(row.get("loaded", [])), sourceCalls=len(row.get("source_calls", [])),
                            optionalReads=len(row.get("optional", [])), effects=row.get("syntheticEffects"),
                            failedChecks=[k for k, v in row["checks"].items() if v is not True])
                if row.get("blocked"):
                    item["status"] = "blocked"
                elif row.get("errorType") or not all(checks.values()) or review == "fail":
                    item["status"] = "failed"
                elif review == "pass":
                    item["status"] = "passed"
                else:
                    item["status"] = "pending_review"
    return {**current, "conversation": mode, "environment": "isolated", "suite": suite, "questionsSha256": digest(questions),
            "counts": dict(Counter(r["status"] for r in rows)),
            "lanes": measurements(rows), "rows": rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="operation", required=True)
    export = subs.add_parser("production")
    export.add_argument("--parameters", type=Path, required=True)
    export.add_argument("--output", type=Path, required=True)
    report = subs.add_parser("summary")
    report.add_argument("--directory", type=Path, required=True)
    report.add_argument("--suite", choices=["classic", "expanded"], default="expanded")
    report.add_argument("--reviews", type=Path, help="JSON object mapping each receipt fingerprint to pass or fail")
    report.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    if args.operation == "production":
        value = production_questions(json.loads(args.parameters.read_text()))
        if args.output.exists() and json.loads(args.output.read_text()) != value:
            parser.error("Use a new path to freeze different questions")
        private_json(args.output, value)
        print(value["questionsSha256"])
        return
    reviews = json.loads(args.reviews.read_text()) if args.reviews else {}
    questions = EXPANDED if args.suite == "expanded" else CLASSIC
    value = summarize(args.directory, questions, args.suite, reviews)
    private_json(args.output, value)
    print(json.dumps(value["counts"]))
    if value["counts"].get("passed", 0) != len(value["rows"]):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
