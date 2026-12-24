"""Index candidate evidence for the original 59 and supplemental 28 checks.

Run via python -m tests.support.conversation_acceptance_manifest in a clean
candidate checkout. The index never grants release approval. Chromium, live
model, business, restoration and human checks retain separate review scopes.
"""
import argparse
import ast
from collections import Counter, defaultdict
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
import sys
import xml.etree.ElementTree as ET

from . import conversation_matrix_coverage as matrix
from . import conversation_performance as performance

ROOT = Path(__file__).resolve().parents[2]
SPEC = Path(__file__).with_suffix(".json")
PATHS = {"originalTask", "workLog", "document", "memory", "logReading", "attachment"}
ROUTES = {name.replace("-", ".") for name in matrix.ROUTES}
SUPPLEMENT = set("T04 T06 C02 C03 C04 C06 D04 D05 D06 F02 F03 F04 F07 M01 M02 M03 M04 M05 "
                 "L01 L02 L04 L05 L06 L07 A01 A05 Q07 Q09".split())
GROUPS = dict(T=9, C=6, D=6, F=9, M=7, L=7, A=6, Q=9)
IDS = {f"{group}{n:02}" for group, size in GROUPS.items() for n in range(1, size + 1)}
CATEGORIES = ("original", "supplement")
MANUAL = {"T05": ["isolatedChrome"], "Q03": ["modelAnswers"], "Q04": ["upgradeAndRestore"],
          "Q05": ["nanobotObservations"], "Q08": ["reportNavigation"]}


# Independent scope oracle. A valid route name assigned to the wrong issue is still invalid.
SCOPE = {
    "甲": "T03 T04 T08 Q01 Q02 Q04 Q07",
    "乙": "C01 C04 C05 C06 F01 F02 F04 F07 M03 L01 L02 L04 L05 L06 Q01 Q03 Q04 Q07",
    "丙": "C06 D01 D02 D03 D04 F04 Q01 Q04 Q07",
    "丁": "T03 A01 A04 A05 A06 Q01 Q02 Q04 Q07",
    "attachment": "A01 A02 A03 A04 A05 A06 Q01 Q04 Q06 Q07",
    "document": "C01 C02 C03 C04 C05 C06 D01 D02 D03 D04 D05 D06 Q01 Q04 Q06 Q07",
    "logReading": "C01 C02 C03 C05 L01 L02 L03 L04 L05 L06 L07 Q01 Q04 Q06 Q07",
    "memory": "C04 C06 F01 F02 F03 F04 F05 F06 F07 F08 F09 M01 M02 M03 M04 M05 M06 M07 Q01 Q03 Q04 Q06 Q07",
    "originalTask": "T01 T02 T03 T04 T05 T06 T07 T08 T09 C06 Q01 Q02 Q04 Q06 Q07",
    "workLog": "T01 T02 T05 T06 T08 T09 C06 Q01 Q02 Q04 Q06 Q07",
}


def require(value, context):
    if not value:
        raise ValueError(context)


def unique(pairs):
    entries = dict(pairs)
    require(len(entries) == len(pairs), "duplicate JSON field")
    return entries


def read(path):
    return json.loads(path.read_bytes(), object_pairs_hook=unique)


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


# Independent per-issue selector oracle. Replacing or dropping any issue's
# original/supplement selectors fails closed with the exact mismatched issue ID.
EXPECTED_SELECTORS = {
    "A01": "4e74f7bbbcd7324c", "A02": "8d0e83f0d89e84b7", "A03": "b6c76746760afa98",
    "A04": "286a4aac065eec75", "A05": "88d3e63635a521ae", "A06": "b8441ec66f4bde14",
    "C01": "0606d606cf3cc655", "C02": "dafa99b320f10b3a", "C03": "9d14c3178f261fc8",
    "C04": "bed906a0a5d7e0be", "C05": "a63309d14aed38fc", "C06": "0f95c4644d815b88",
    "D01": "23d10ce79e053f4b", "D02": "20c96ce85a53a892", "D03": "02d578ec3b637fdf",
    "D04": "63ff6f387954cd0b", "D05": "b9c762693f612d23", "D06": "5269d7c27743eee8",
    "F01": "53540f394364e549", "F02": "08896ed78cb44d67", "F03": "a78aec6bfa124253",
    "F04": "5c202934028d77e9", "F05": "713bbfea0609adf6", "F06": "84287310ceb50e9e",
    "F07": "149bd8fae90380f7", "F08": "2108f3b5fedf0788", "F09": "b4707c3e228ac09d",
    "L01": "714abe6423af52ab", "L02": "251fc8da8321b73b", "L03": "13d7521b4c9a2eb4",
    "L04": "36f0acf5a3ceca11", "L05": "50cbd776a5646dff", "L06": "661fa22f4e640374",
    "L07": "6d22d63f212cf951", "M01": "2b8bf70b1f274df5", "M02": "c5fdeae183894e9c",
    "M03": "0e1f0fdb3aba7349", "M04": "035fc73f07a3aa41", "M05": "35a9ea72a332f69e",
    "M06": "63e930bf3ad1f473", "M07": "4ace2ef3d71f0846", "Q01": "d60fe4cc48fd9d5b",
    "Q02": "b6035e80695e01fb", "Q03": "643d5437104296e2", "Q04": "2e1e1427c55f6047",
    "Q05": "4af8f2ebb37ff6f2", "Q06": "56692e3014fa824f", "Q07": "d5a51961a8e828c8",
    "Q08": "643d5437104296e2", "Q09": "254cdf69cbcfa922", "T01": "1abc616e2b868f8b",
    "T02": "1abc616e2b868f8b", "T03": "8ae58c5532fcbd2a", "T04": "305012618caa4ee7",
    "T05": "3ba371437545450a", "T06": "908aeb5db618d06f", "T07": "a33122c68098031e",
    "T08": "096c110f3c3aeda4", "T09": "a7c2537410e2eb6f",
}


def validate_spec(spec):
    require(set(spec) == IDS and {k for k, v in spec.items() if v["supplement"]} == SUPPLEMENT,
            "incorrect original or supplement coverage")
    for key, rule in spec.items():
        require(rule["priority"] in ("P0", "P1", "P2") and rule["manual"] == MANUAL.get(key, []), key)
        require(rule["original"] or key in {"Q03", "Q04", "Q08", "Q09"}, key)
        for group in (*CATEGORIES, "directions", "webTelegram"):
            require(len(set(rule[group])) == len(rule[group]), key + " duplicate " + group)
        require(set(rule["directions"]) <= PATHS and set(rule["webTelegram"]) <= set("甲乙丙丁"), key)
        payload = json.dumps(
            [sorted(rule["original"]), sorted(rule["supplement"])],
            separators=(",", ":"),
            ensure_ascii=False,
        )
        require(sha256(payload.encode("utf-8")).hexdigest()[:16] == EXPECTED_SELECTORS.get(key),
                key + " selector mismatch")
    for scope, targets in SCOPE.items():
        field = "directions" if scope in PATHS else "webTelegram"
        require({key for key, rule in spec.items() if scope in rule[field]} == set(targets.split()),
                "wrong scope " + scope)


def selector_name(selector):
    if "::" in selector:
        return "tests/" + selector
    module, function = selector.split(".")
    return f"tests/test_{module}.py::test_{function}"


@lru_cache(maxsize=128)
def locations(path):
    source = (ROOT / path).read_text()
    if path.endswith(".mjs"):
        return {name: n for n, line in enumerate(source.splitlines(), 1)
                for name in re.findall(r'^test\("([^"]+)"', line)}
    return {node.name: node.lineno for node in ast.parse(source).body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}


def test_anchor(node):
    path, name = node.split("::", 1)
    return path + "#L" + str(locations(path)[name])


def selectors(spec):
    return {selector_name(case) for rule in spec.values() for group in CATEGORIES for case in rule[group]}


def collect(nodes):
    """Resolve all parametrizations from the pinned test sources, outside the JUnit result."""
    modules = sorted({node.split("::")[0] for node in nodes if ".py::" in node})
    selected = {node: set() for node in nodes}
    result = subprocess.check_output(
        [sys.executable, "-m", "pytest", "-q", "--collect-only", *modules], text=True, cwd=ROOT)
    for raw in result.splitlines():
        base = raw.split("[", 1)[0]
        if base in selected:
            selected[base].add(raw)
    for node in nodes:
        if ".mjs::" in node:
            selected[node].add(node)
        require(selected[node], "test missing from collection " + node)
    return selected


def verify_reports(expected, reports):
    passed = Counter()
    for stage, report in reports.items():
        for case in ET.parse(report).iter("testcase"):
            if stage == "workspace-node":
                path = "tests/" + Path(case.get("file", "")).name
            else:
                path = case.get("classname", "").replace(".", "/") + ".py"
            full = path + "::" + case.get("name", "")
            base = full if stage == "workspace-node" else full.split("[", 1)[0]
            if base not in expected:
                continue
            require(full in expected[base] and not any(case.find(x) is not None for x in
                    ("skipped", "error", "failure")), "unexpected or unsuccessful " + base)
            passed[full] += 1
    for base, names in expected.items():
        require(names and all(passed[x] == 1 for x in names), "missing or duplicate " + base)


def bind_full(full, candidate):
    require(full["status"] == "succeeded" and full["inputs"]["commit"] == candidate, "wrong Full candidate")
    stages = full["stageEvidence"]
    require(len({s["id"] for s in stages}) == len(stages), "duplicate stage")
    files = {}
    for stage in stages:
        name = stage["id"]
        if name not in ("python-full", "workspace-node"):
            continue
        source = Path(stage["path"])
        require(digest(source) == stage["sha256"], "stage digest")
        record = read(source)
        require(record["runId"] == full["runId"] and record["stage"]["id"] == name
                and record["status"] == "succeeded" and record["exitCode"] == 0, "stage identity")
        report = ROOT / record["report"]["path"]
        require(digest(report) == record["report"]["sha256"], "JUnit digest")
        files[name] = report
    require(set(files) == {"python-full", "workspace-node"}, "missing JUnit stage")
    return files


def validate_turns(turns, facts, index):
    # Each start rotates host 0, 1, 2 with web, private, web, private, web, private.
    # Card setup, drafts and logs, unrelated edits, files, 27 fillers, six fact probes,
    # recovery and revocation have fixed positions. A missing turn cannot shift the oracle.
    hosts = ("pi", "nanobot", "openclaw")
    order = "001234550123450124501" + "024" * 9 + "1234501334501552243351"
    models = {1, *range(9, 16), 17, *range(22, 54), 65, 69}
    expected = []
    for position, digit in enumerate(order, 1):
        host = hosts[(index + int(digit)) % 3]
        channel = "telegram" if int(digit) % 2 else "web"
        expected.append([2 * (index * 70 + position), host + "-" + channel, int(position in models)])
    require(turns == expected, "continuity turn order or model calls")
    first, last = expected[0][0], expected[12][0]
    probes = zip((49, 50, 51, 52, 53, 65), ([last], [first], [first, last], [last], [last], [last]))
    require(facts == [[expected[n - 1][0], sources] for n, sources in probes], "fact history and recovery")


def validate_wires(wires):
    expected = {(case, host + "-web") for case in ("negative", "missing")
                for host in ("pi", "openclaw", "nanobot")}
    require(len(wires) == 6 and {(r[0], r[1]) for r in wires} == expected
            and len({r[2] for r in wires}) == 6
            and all(type(seq) is int and seq > 420 and re.fullmatch("[0-9a-f]{64}", digest)
                    for _, _, seq, digest in wires), "supplemental wire probes")


def continuity(data, log):
    require(data["environment"] == "loopback" and data["restarted"] == "Workspace"
            and data["authorizations"] == data["submissions"] == 0, "continuity environment")
    starts = ["pi", "nanobot", "openclaw"]
    require([run["start"] for run in data["runs"]] == starts, "continuity starts")
    require(log[-1] == "OK" and log.count("OK") == 1, "continuity completion")
    for marker in ("Distinct A, B and J.", "Original log read,", "Independent correction,",
                   "Same-name project and files", "Compaction, current/original/history",
                   "A edited once, B expired", "Revocation, Workspace restart"):
        require(sum(line.startswith(marker) for line in log) == 3, "continuity checkpoints")
    for index, run in enumerate(data["runs"]):
        require(run["expired"] == ("after" if index == 1 else "before"), "expiry order")
        validate_turns(run["turns"], run["facts"], index)
    validate_wires(data["wires"])
    return starts


def directions(directory, candidate, tracked):
    require((directory / "candidate").read_text().strip() == candidate, "wrong matrix candidate")
    for path, expected in tracked.items():
        if path.startswith(("tests/support/conversation_matrix", "agentbridge/", "integrations/", "schemas/")):
            require(digest(directory / path) == expected, "matrix source mismatch " + path)
    for suite in ("writes", "skills", "layers", "media", "continuity"):
        rc = directory / (suite + ".rc")
        require(not rc.exists() or rc.read_text().strip() == "0", "matrix failed " + suite)
    results = directory / "output/context-isolation-lab"
    report = matrix.read_evidence(results, directory)
    require(set(report["paths"]) == PATHS, "matrix scope")
    log = directory / "matrix-continuity.log"
    data = results / "conversation-matrix-continuity/results.json"
    starts = continuity(read(data), log.read_text().splitlines())
    return dict(hashes={**report["inputSha256"], "continuity": digest(data), "continuityLog": digest(log)},
                starts=starts, adapters=report["adapters"], sdk=report["sdk"], paths=report["paths"])


def real_turns(data, candidate):
    """Transport coverage only. Do not infer application correctness or phase coverage."""
    require(data["commit"] == candidate and data["sameThreadAndEpoch"] is True, "wrong real candidate or epoch")
    turns = data["turns"]
    require(data["total"] == data["webLabelsMatched"] == len(turns) and
            [row["n"] for row in turns] == list(range(1, len(turns)+1)), "turns or web labels")
    counts = Counter(row["via"] for row in turns)
    require(set(counts) == ROUTES and data["routes"] == dict(counts), "real six-route counts")
    for row in turns:
        require(row["state"] == "answered" and row["seen"] > 0, "unconfirmed real turn")
        if "delivery" in row:
            require(row["delivery"] == "complete", "incomplete real delivery")
        if "presented" in row:
            require(row["presented"] is True, "unpresented real turn")
        for part_key in ("parts", "partCount"):
            if part_key in row:
                require(type(row[part_key]) is int and row[part_key] > 0, "invalid real delivery parts")
        if "messageIds" in row:
            ids = row["messageIds"]
            require(isinstance(ids, list) and ids and all(type(n) is int and n > 0 for n in ids),
                    "invalid real message ids")
        if row["via"].endswith(".telegram"):
            status = "not_projected_for_shared_turn" if row["via"] == "openclaw.telegram" else "confirmed"
            require(row.get("dm") is True and row.get("hostReceipt") == status, "private receipt")
    require(data["delta"] == dict(auth=0, approved=0, fields=0, commits=0, traces=0), "business counters")
    restored = data["restored"]
    choices = restored["choices"]
    if isinstance(choices, dict):
        require(set(choices) == ROUTES and all(v is not None and v != "" and v is not False for v in choices.values()),
                "restoration choices invalid")
        before = restored.get("before", data.get("before"))
        if before is not None:
            require(isinstance(before, dict) and choices == before, "restoration mismatch")
        else:
            require(all(v is True for v in choices.values()), "restoration choices unverified")
    else:
        require(isinstance(choices, list) and len(choices) == len(ROUTES) and set(choices) == ROUTES,
                "restoration incomplete")
    require(all(restored[k] is True for k in ("zero", "prior", "settings", "accessible")),
            "restoration incomplete")
    return dict(counts)


def verify_q09(path, candidate, predecessor):
    result = performance.compare(path, candidate, predecessor)
    require(not result["failures"] and read(path / "report.json") == result and
            (path / "table.md").read_text() == performance.report(result), "Q09 report mismatch")
    return digest(path / "report.json")


def build(args):
    spec = read(SPEC)
    validate_spec(spec)
    full = read(args.full)
    reports = bind_full(full, args.candidate)
    tracked = full["inputs"]["tracked"]
    nodes = selectors(spec)
    pinned = {SPEC, Path(__file__), Path(matrix.__file__), Path(performance.__file__)}
    for path in {n.split("::")[0] for n in nodes} | {str(p.resolve().relative_to(ROOT)) for p in pinned}:
        require(digest(ROOT / path) == tracked[path], "test source differs from candidate " + path)
    expected = collect(nodes)
    verify_reports(expected, reports)
    evidence = directions(args.matrix_dir, args.candidate, tracked)
    if args.q09:
        evidence["performance"] = verify_q09(args.q09, args.candidate, performance.revision(args.predecessor))
    if args.turns:
        evidence["productionTransport"] = real_turns(read(args.turns), args.candidate)
        evidence["turnsDigest"] = digest(args.turns)
    else:
        evidence["productionTransport"] = "pending"
    cases = {}
    for key, rule in spec.items():
        cases[key] = {**rule, "environment": "isolated+production" if rule["webTelegram"] else "isolated"}
        if key == "Q08":
            cases[key]["environment"] = "reportReview"
        for category in CATEGORIES:
            cases[key][category] = [
                {"node": node, "location": test_anchor(node), "parameters": len(expected[node]),
                 "variantsDigest": sha256(json.dumps(sorted(expected[node])).encode()).hexdigest()}
                for code in rule[category] for node in (selector_name(code),)]
        if not args.q09 and key == "Q09":
            cases[key]["manual"] = ["pendingPerformance"]
    return dict(candidate=args.candidate, fullSha256=digest(args.full), evidence=evidence,
                scope="evidence index only; manual and real-route assertions require separate review", cases=cases)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate", required=True)
    parser.add_argument("--matrix-dir", type=Path, required=True)
    parser.add_argument("--full", type=Path, default=ROOT / "output/release-validation/full.json")
    parser.add_argument("--q09", type=Path)
    parser.add_argument("--predecessor")
    parser.add_argument("--turns", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.q09 and not args.predecessor:
        parser.error("--q09 requires --predecessor")
    index = build(args)
    with args.output.open("x") as out:
        json.dump(index, out, ensure_ascii=False, indent=2)
    print(f'Indexed {len(index["cases"])} issues, {len(SUPPLEMENT)} supplemental checks')


if __name__ == "__main__":
    main()
