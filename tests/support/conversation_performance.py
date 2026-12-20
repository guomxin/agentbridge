"""Q09. Run one immutable comparison with a common candidate fixture, then replay the raw results.

Run from a clean checkout via python -m tests.support.conversation_performance.
Only synthetic data are used. An existing output directory is never overwritten.
"""
import argparse
from datetime import datetime, timezone
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import platform
import sqlite3
import statistics
import subprocess
import sys
import tempfile

from scripts.validation_plan import test_environment

DESIGN = "0066fa909326ebb64fc82eb0f7f0f47c685911a5"
BUDGETS = (8000, 24000, 88000)
FIXTURE = "tests/support/conversation_compaction_benchmark.py"


def require(test, detail):
    if not test:
        raise ValueError(detail)


def revision(ref):
    return subprocess.check_output(["git", "rev-parse", "--verify", ref + "^{commit}"], text=True).strip()


def archive(commit, dest, *paths):
    with subprocess.Popen(["git", "archive", commit, *paths], stdout=subprocess.PIPE) as proc:
        subprocess.run(["tar", "-xf", "-", "-C", dest], stdin=proc.stdout, check=True)
        require(proc.wait() == 0, "archive")


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def write(path, data):
    with path.open("x") as stream:
        json.dump(data, stream, sort_keys=True, ensure_ascii=False, indent=2)


def measure(directory, candidate, predecessor, site, cache, previous):
    require(candidate == revision("HEAD") and not subprocess.check_output(
        ["git", "status", "--porcelain"]), "requires clean candidate")
    directory.mkdir(mode=0o700)
    pins = {"design": DESIGN, "deployed": predecessor, "candidate": candidate}
    plan = dict(revisions=pins, fixture=digest(Path(FIXTURE)), runner=digest(Path(__file__)),
                python=platform.python_version(), sqlite=sqlite3.sqlite_version, cpu=platform.machine(),
                encoder=digest(next(cache.glob("fb37*"))), warmup=1, repeats=25,
                previous=previous, started=datetime.now(timezone.utc).isoformat())
    write(directory / "plan.json", plan)
    for label, commit in pins.items():
        with tempfile.TemporaryDirectory() as temp, test_environment() as env:
            dest = Path(temp)
            archive(candidate, dest, "tests", "schemas", "integrations", "pyproject.toml")
            archive(commit, dest, "agentbridge")
            require(digest(dest / FIXTURE) == plan["fixture"], "fixture drift")
            env.update(HOME=env["TMPDIR"], PYTHONDONTWRITEBYTECODE="1", PYTHONHASHSEED="0",
                       TIKTOKEN_CACHE_DIR=str(cache), PYTHONPATH=os.pathsep.join([temp, str(site)]))
            start = datetime.now(timezone.utc).isoformat()
            load = os.getloadavg()
            raw = directory / (label + ".json")
            cmd = [sys.executable, "-B", FIXTURE, "--baseline" if label == "design" else "--storage"]
            print(label, commit[:12], start, flush=True)
            with raw.open("xb") as result:
                subprocess.run(cmd, cwd=dest, env=env, stdout=result, check=True)
            write(directory / (label + ".meta.json"), dict(label=label, commit=commit,
                  raw=digest(raw), plan=digest(directory / "plan.json"), load=[load, os.getloadavg()],
                  started=start, ended=datetime.now(timezone.utc).isoformat()))


def stats(samples):
    require(len(samples) == 25 and all(math.isfinite(x) and x >= 0 for x in samples), "invalid samples")
    return [round(statistics.median(samples), 3), round(sorted(samples)[23], 3)]


def load(directory, label, commit):
    meta = json.loads((directory / (label + ".meta.json")).read_text())
    raw = directory / (label + ".json")
    require(meta["label"] == label and meta["commit"] == commit and digest(raw) == meta["raw"]
            and meta["plan"] == digest(directory / "plan.json"), "run identity or digest mismatch")
    data = json.loads(raw.read_text())
    require(data["rounds"] == 25 and data["encoder"] == "o200k_base" and data["tiktoken"] == "0.14.0"
            and data["reader"] == "exact-reader/3", "environment mismatch")
    result = {}
    for item in data["records"] + data["local_protocol"]:
        key = item["case"], item["budget"], item.get("mode", "protocol")
        require(key not in result, "duplicate measurement")
        require([stats(r) for r in item["samples_ms"]] == [item["first_ms"], item["total_ms"]], "timing mismatch")
        if key[2] != "protocol":
            require(max(item["bytes"], item["serialized_bytes"]) <= key[1] and item["tokens"] > 0
                    and item["sql_selects"] and not item["model_calls"] and not item["business_queries"], "budget")
        result[key] = item
    cases = {k[0] for k in result}
    require(len(cases) == 8 and set(result) == {(c, b, m) for c in cases for b in BUDGETS
            for m in ("protocol", "summary", "full", "recent")}, "missing measurement")
    storage = data["storage"]
    if label != "design":
        require(storage["indexed"] == 60 and set(storage["samples"]) == {"0", "200", "1200", "2400"}, "storage")
        a, b, c = (storage["samples"][x]["payload_bytes"] for x in ("0", "1200", "2400"))
        require(storage["ratio"] == (c-b)/(b-a) <= 1.25 and storage["after_clear"], "growth")
    return result, storage


def correct(row):
    if "correct" in row:
        return row["correct"] is True
    return row["hits"] == row["targets"] and not row["stale"]


def compare(directory, candidate, predecessor):
    plan = json.loads((directory / "plan.json").read_text())
    require(plan["revisions"] == dict(design=DESIGN, deployed=predecessor, candidate=candidate)
            and plan["warmup"] == 1 and plan["repeats"] == 25, "wrong baseline, candidate or settings")
    require(plan["fixture"] == digest(Path(FIXTURE)) and plan["runner"] == digest(Path(__file__)), "script drift")
    rows, storage = load(directory, "candidate", candidate)
    for (case, budget, mode), row in rows.items():
        if mode in ("summary", "protocol"):
            require(correct(row) and not row.get("other_projects"), "incorrect evidence")
        if mode == "full" and budget == 88000:
            compressed = rows[case, budget, "summary"]
            require(row["pairs"] == 199 and correct(row) and all(
                compressed[k] < row[k] for k in ("bytes", "serialized_bytes", "tokens")), "no savings")
    comparisons, failures = [], []
    for label in ("design", "deployed"):
        baseline, _ = load(directory, label, plan["revisions"][label])
        require(rows.keys() == baseline.keys(), "unpaired measurements")
        for key, prior in baseline.items():
            current = rows[key]
            comparable = correct(prior) and correct(current)
            for metric in ("first_ms", "total_ms"):
                old, new = prior[metric][1], current[metric][1]
                limit = old + max(5.0, 0.2 * old)
                item = dict(baseline=label, key=list(key), metric=metric, comparable=comparable,
                            before=old, after=new, limit=limit)
                comparisons.append(item)
                if comparable and new > limit:
                    failures.append(item)
    return dict(plan=plan, files={f.name: digest(f) for f in directory.glob("*.json") if f.name != "report.json"},
                storage=storage, comparisons=comparisons, failures=failures)


def report(result):
    lines = ["| 对照提交 | 同等正确的指标 | 不可比 | 超限 |", "| --- | ---: | ---: | ---: |"]
    for label in ("design", "deployed"):
        entries = [r for r in result["comparisons"] if r["baseline"] == label]
        yes = sum(r["comparable"] for r in entries)
        failed = sum(r["baseline"] == label for r in result["failures"])
        lines.append(f'| `{result["plan"]["revisions"][label]}` | {yes} | {len(entries)-yes} | {failed} |')
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--candidate", required=True)
    parser.add_argument("--predecessor", required=True)
    parser.add_argument("--site", type=Path, default=Path.cwd())
    parser.add_argument("--encoder-cache", type=Path)
    parser.add_argument("--previous", help="Previous run ID and reason for a complete remeasurement")
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    if not __debug__:
        parser.error("Assertions must be enabled in the fixture")
    candidate, predecessor = map(revision, (args.candidate, args.predecessor))
    dest = args.directory.resolve()
    if not args.verify:
        measure(dest, candidate, predecessor, args.site.resolve(), args.encoder_cache.resolve(), args.previous)
    result = compare(dest, candidate, predecessor)
    table = report(result)
    if args.verify:
        require(json.loads((dest / "report.json").read_text()) == result
                and (dest / "table.md").read_text() == table, "report changed")
    else:
        write(dest / "report.json", result)
        (dest / "table.md").write_text(table)
    print(table)
    require(not result["failures"], "P95 limit exceeded")


if __name__ == "__main__":
    main()
