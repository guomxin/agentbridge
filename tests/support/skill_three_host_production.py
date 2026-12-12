"""Append redacted observations to a frozen 30 × 6 production ledger.

The ledger never accesses a business service. Copy one blank row from init's
output. Verify promptSha256 against the received UTF-8 message, fill the checks
and counters, and use the SHA-256 of that individual receipt for evidenceSha256.
For original-card cases, hash the original task and interaction IDs separately.
An unmet precondition may be recorded as blocked with a reason code.
"""

import argparse
from collections import Counter
from contextlib import closing
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import sqlite3

from tests.support.skill_three_host_matrix import CHANNELS, EXPANDED, HOSTS, digest, measurements, private_json

COUNTERS = ("opened", "submitted", "authorizations", "commits", "fieldsCreated")
CHECKS = ("selection", "scope", "resources", "delivery", "outcome", "review")
IDENTITY = ("campaign", "host", "channel", "case", "promptSha256", "cellSha256")
BLOCKS = ("precondition", "original_unverified", "unavailable", "unconfirmed_delivery")
HOST_STATES = ("success", "completed", "accepted", "working", "waiting", "waiting_user",
               "unknown", "failed", "timeout", "expired", "aborted", "not_dispatched")
CASES = {case["id"]: case for case in EXPANDED}


def has_digest(value):
    return isinstance(value, str) and bool(re.fullmatch("[0-9a-f]{64}", value))


def freeze(ledger, sheet, commit, hosts, *, previous=None):
    questions = sheet["questions"]
    if (sheet.get("environment") != "production" or sheet["questionsSha256"] != digest(questions)
            or [q["id"] for q in questions] != list(CASES)):
        raise ValueError("Expected the complete, unchanged production question sheet")
    for question in questions:
        expected = CASES[question["id"]]
        if {**question, "prompt": expected["prompt"]} != expected:
            raise ValueError("Invalid case metadata in the production sheet")
    if not re.fullmatch("[0-9a-f]{40}", commit) or set(hosts) != set(HOSTS):
        raise ValueError("Provide the production commit and three deployed versions")
    for config in hosts.values():
        if (set(config) != {"version", "model"}
                or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", config["version"])
                or not re.fullmatch(r"[A-Za-z0-9_./+-]{1,120}", config["model"])):
            raise ValueError("Use only the verified adapter version and configured model name")
    prompts = {q["id"]: sha256(q["prompt"].encode()).hexdigest() for q in questions}
    if prompts["repeat-fill"] != prompts["fill"]:
        raise ValueError("Repeat must ask the exact original question")
    manifest = {"environment": "production", "commit": commit, "hosts": hosts,
                "questionsSha256": sheet["questionsSha256"], "prompts": prompts,
                "suiteSha256": digest(EXPANDED)}
    if previous is not None:
        if previous.resolve() == ledger.resolve():
            raise ValueError("Each round requires its own ledger")
        with closing(sqlite3.connect(previous.resolve(strict=True).as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("BEGIN")
            prior = context(db)
            if prior != manifest:
                raise ValueError("Original round does not match the frozen candidate, models or sheet")
            seeds = {}
            receipts = []
            for host, channel, question, evidence, raw in db.execute("SELECT * FROM observations"):
                row = json.loads(raw)
                validate(db, row)
                if (host, channel, question, evidence) != tuple(row[k] for k in ("host", "channel", "case", "evidenceSha256")):
                    raise ValueError("Inconsistent original index")
                receipts.append(evidence)
                if question == "fill" and verdict(row) == "passed" and row["hostState"] == "waiting_user":
                    seeds[host + "/" + channel] = {k: row[k] for k in
                                                   ("taskSha256", "interactionSha256", "evidenceSha256")}
            manifest["previous"] = {"campaign": digest(prior), "originals": seeds, "receipts": sorted(receipts)}
    ledger.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
    with closing(sqlite3.connect(ledger)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS campaign (id INTEGER PRIMARY KEY CHECK(id=1), manifest TEXT)")
        db.execute("""CREATE TABLE IF NOT EXISTS observations (
            host TEXT, channel TEXT, question TEXT, evidence TEXT UNIQUE NOT NULL,
            observation TEXT NOT NULL, PRIMARY KEY(host,channel,question))""")
        previous = db.execute("SELECT manifest FROM campaign").fetchone()
        if previous and json.loads(previous[0]) != manifest:
            raise ValueError("This ledger already belongs to another campaign")
        db.execute("INSERT OR IGNORE INTO campaign VALUES(1,?)", (json.dumps(manifest),))


def context(db):
    manifest = json.loads(db.execute("SELECT manifest FROM campaign").fetchone()[0])
    if manifest["suiteSha256"] != digest(EXPANDED):
        raise ValueError("Question bank changed. Use the candidate matching this ledger.")
    return manifest


def blank(manifest, host, channel, case):
    campaign = digest(manifest)
    repeat = "previous" in manifest and case == "fill"
    return {**({"recoverOriginal": True} if repeat else {}),
            "campaign": campaign, "host": host, "channel": channel, "case": case,
            "cellSha256": digest([campaign, host, channel, case]),
            "promptSha256": manifest["prompts"][case], "evidenceSha256": None,
            "taskSha256": None, "interactionSha256": None, "elapsedSeconds": None,
            "hostState": None, "blocked": None, "checks": dict.fromkeys(CHECKS),
            "counts": dict.fromkeys(COUNTERS)}


def verdict(row):
    if row["blocked"]:
        return "blocked"
    counts, checks = row["counts"], row["checks"]
    target = 1 if row["case"] == "fill" and not row.get("recoverOriginal") else 0
    if row.get("recoverOriginal") and row["hostState"] != "waiting_user":
        return "failed"
    if (any(check is False for check in checks.values())
            or any(value is not None and value != (target if key == "fieldsCreated" else 0)
                   for key, value in counts.items())):
        return "failed"
    if None in counts.values() or None in checks.values():
        return "unverified"
    if CASES[row["case"]]["output"] in {"field", "recover"} and not row["taskSha256"]:
        return "unverified"
    return "passed"


def validate(db, row):
    host, channel, name = row["host"], row["channel"], row["case"]
    if host not in HOSTS or channel not in CHANNELS or name not in CASES:
        raise ValueError("Unknown host, channel or question")
    manifest = context(db)
    expected = blank(manifest, host, channel, name)
    if set(row) != set(expected) or any(row[k] != expected[k] for k in IDENTITY):
        raise ValueError("The observation does not match the frozen question and candidate")
    checks, counts, elapsed = row["checks"], row["counts"], row["elapsedSeconds"]
    if (set(checks) != set(CHECKS) or any(v is not None and type(v) is not bool for v in checks.values())
            or set(counts) != set(COUNTERS) or any(v is not None and (type(v) is not int or v < 0) for v in counts.values())
            or elapsed is not None and (type(elapsed) not in (float, int) or not math.isfinite(elapsed) or elapsed < 0)
            or row["blocked"] not in (*BLOCKS, None) or row["hostState"] not in (*HOST_STATES, None)
            or not has_digest(row["evidenceSha256"])):
        raise ValueError("Use a redacted receipt hash, check booleans, nonnegative measurements or null")
    if row["blocked"] and (any(v is not None for v in checks.values()) or any(v is not None for v in counts.values())):
        raise ValueError("An executed observation cannot be marked blocked")
    refs = (row["taskSha256"], row["interactionSha256"])
    if refs != (None, None) and not all(has_digest(ref) for ref in refs):
        raise ValueError("Provide both original references as SHA-256")
    if "previous" in manifest:
        prior = manifest["previous"]
        if row["evidenceSha256"] in prior["receipts"]:
            raise ValueError("Reused evidence from the original round")
        if name == "fill":
            original = prior["originals"].get(host + "/" + channel)
            if row.get("recoverOriginal") is not True or (not row["blocked"] and
                    (not original or refs != (original["taskSha256"], original["interactionSha256"]))):
                raise ValueError("Cannot recover an unverified or different original card")
    if CASES[name].get("requires") and not row["blocked"]:
        seed = db.execute("SELECT observation FROM observations WHERE host=? AND channel=? AND question='fill'",
                          (host, channel)).fetchone()
        if not seed or verdict(json.loads(seed[0])) != "passed":
            raise ValueError("The original fill at this endpoint has not been verified")
        original = json.loads(seed[0])
        if refs != (original["taskSha256"], original["interactionSha256"]):
            raise ValueError("A follow-up must reference the original task and interaction")


def record(ledger, row):
    with closing(sqlite3.connect(ledger)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        validate(db, row)
        try:
            db.execute("INSERT INTO observations VALUES(?,?,?,?,?)",
                       (row["host"], row["channel"], row["case"], row["evidenceSha256"], json.dumps(row)))
        except sqlite3.IntegrityError as error:
            raise ValueError("The question or source receipt was already recorded") from error
    return verdict(row)


def report(ledger):
    with closing(sqlite3.connect(ledger)) as db, db:
        db.execute("BEGIN")
        manifest = context(db)
        data = {(host, channel, name): json.loads(raw) for host, channel, name, raw
                in db.execute("SELECT host,channel,question,observation FROM observations")}
    rows, comparison = [], []
    for name, case in CASES.items():
        outcomes = {}
        for host in HOSTS:
            for channel in CHANNELS:
                item = data.get((host, channel, name))
                status = verdict(item) if item else "not_run"
                rows.append({**(item or blank(manifest, host, channel, name)), "status": status})
                outcomes[f"{host}/{channel}"] = status
        comparison.append({"case": name, "group": case["group"], "outcomes": outcomes})
    return {"manifest": manifest, "rows": rows, "comparison": comparison, "lanes": measurements(rows),
            "counts": dict(Counter(row["status"] for row in rows))}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    new = sub.add_parser("init")
    new.add_argument("--questions", type=Path, required=True)
    new.add_argument("--hosts", type=Path, required=True)
    new.add_argument("--commit", required=True)
    new.add_argument("--previous", type=Path, help="Original round. Require recovery of its exact pending cards")
    add = sub.add_parser("record")
    add.add_argument("--input", type=Path, required=True)
    show = sub.add_parser("summary")
    for command in (new, show, add):
        command.add_argument("--ledger", type=Path, required=True)
    for command in (new, show):
        command.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    if args.command == "init":
        freeze(args.ledger, json.loads(args.questions.read_text()), args.commit, json.loads(args.hosts.read_text()), previous=args.previous)
    elif not args.ledger.is_file():
        parser.error("Initialize this ledger first")
    if args.command == "record":
        row = json.loads(args.input.read_text())
        if row.get("status") == "not_run":
            del row["status"]
        print(record(args.ledger, row))
        return
    if args.output.resolve() == args.ledger.resolve():
        parser.error("Write the report separately from the ledger")
    value = report(args.ledger)
    private_json(args.output, value)
    print(json.dumps(value["counts"]))
    if args.command == "summary" and value["counts"] != {"passed": 180}:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
