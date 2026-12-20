"""Verify six isolated --cross paths using four suites' persisted evidence.

    python -B -m tests.support.conversation_matrix_coverage --log-dir RUN_DIRECTORY

Each completed run must have its own matrix-{writes,skills,layers,media}.log.
Use --writes-log to explicitly select a separate complete rerun, never concatenate
two partial runs. Only the synthetic runner's assertion markers are interpreted.
No prompts, file data, subject IDs, confirmation codes or raw log lines are copied.
"""

import argparse
from collections import Counter
from hashlib import sha256
from itertools import product
import json
from pathlib import Path
import re


HOSTS = ("openclaw", "nanobot", "pi")
CHANNELS = ("web", "telegram")
ROUTES = tuple(f"{host}-{channel}" for host, channel in product(HOSTS, CHANNELS))
PAIRS = tuple(product(ROUTES, repeat=2))
TELEGRAM = tuple(route for route in ROUTES if route.endswith("-telegram"))
SCHEMA = "agentbridge.conversation-matrix-coverage.v2"


class Incomplete(ValueError):
    """Only fixed evidence labels, never values from a failed observation."""


def require(ok, label):
    if not ok:
        raise Incomplete(label)


def unique(rows, expected, label):
    require(Counter(rows) == Counter(expected), label)


def markers(log, prefix):
    return [(n, tuple(line[len(prefix):].split())) for n, line in enumerate(log, 1)
            if line.startswith(prefix)]


def indexed(rows, label):
    rows = list(rows)
    unique((pair for _, pair in rows), PAIRS, label)
    return {pair: line for line, pair in rows}


def pair_index(data, key):
    return indexed(((i, tuple(pair)) for i, pair in enumerate(data.get(key, []))), key)


def direction(source, target):
    a, x = source.split("-")
    b, y = target.split("-")
    if source == target:
        return "sameEndpoint"
    if a == b:
        return "sameHost"
    return "sameChannel" if x == y else "bothChanged"


def path(suite, field, indices, positive, negative, success, refusal):
    """Positive and negative lines may coincide for a single joint assertion."""
    cells = []
    for source, target in PAIRS:
        pair = source, target
        cell = {"source": source, "target": target, "direction": direction(*pair),
                "positiveLine": positive[pair], "negativeLine": negative[pair]}
        if indices:
            cell["resultIndex"] = indices[pair]
        cells.append(cell)
    directions = Counter(cell["direction"] for cell in cells)
    require(directions == {"sameEndpoint": 6, "sameHost": 6, "sameChannel": 12, "bothChanged": 12},
            "direction partition")
    return {"suite": suite, "resultField": field, "positive": success, "negative": refusal,
            "sources": Counter(cell["source"] for cell in cells),
            "targets": Counter(cell["target"] for cell in cells), "directions": directions, "cells": cells}


def writes(result, log):
    for name in ("wrongAccountBlocked", "wrongConversationBlocked", "materialOpinionOnOriginalCard",
                 "naturalReferencesAndCardRecovery"):
        require(result.get(name) is True, name)
    for name in ("unconfirmedSubmissions", "duplicateSubmissions", "sharedModelCalls"):
        require(type(result.get(name)) is int and result[name] == 0, name)
    handoffs = [pair for _, pair in markers(log, "Private choice and original task handoff ")]
    require(len(handoffs) == 3 and all(len(p) == 2 and p[0] != p[1] for p in handoffs), "private handoffs")
    for column in zip(*handoffs):
        unique(column, TELEGRAM, "private handoff routes")
    checks = {}
    for name, key, positive, negative in [
        ("originalTask", "directedOriginals", "Original card edited with sibling unchanged",
         "Canceled task did not resume"),
        ("workLog", "directedLogs", "Retained log day and material", "Inactive log change refused"),
    ]:
        indices = pair_index(result, key)
        yes = indexed(markers(log, positive + " "), positive)
        no = indexed(markers(log, negative + " "), negative)
        require(all(yes[p] < no[p] for p in PAIRS), name + " ordering")
        checks[name] = path("writes", key, indices, yes, no, positive, negative)
    return checks


def layers(result, log):
    require(result.get("environment") == "loopback" and result.get("runtime") == "standard embedded plugin",
            "layer isolation")
    for key in ("routes", "quotes", "summaries", "memory", "settingLookup"):
        unique(result.get(key, []), ROUTES, key)
    require(result.get("root") is True and result.get("deleted") is True, "original and deletion")
    docs = markers(log, "Document ")
    require(len(docs) == 37 and all(len(tokens) == 2 and tokens[0] == str(i)
                                  for i, (_, tokens) in enumerate(docs, 1)), "document sequence")
    chain = [(docs[i][0], (docs[i - 1][1][1], docs[i][1][1])) for i in range(1, len(docs))]
    yes = indexed(chain, "document versions")
    indices = pair_index(result, "orderedPairs")
    require(all(indices[pair] == i for i, (_, pair) in enumerate(chain)), "document origin")
    no = indexed(markers(log, "Rejected non-existent version "), "document refusals")
    require(all(docs[i][0] < no[p] < yes[p] for i, (_, p) in enumerate(chain)), "document refusal order")
    memory = indexed(markers(log, "Checked project memory before and after deletion "), "memory checks")
    return {
        "document": path("layers", "orderedPairs", indices, yes, no,
                         "Only previous version in input and new revision", "Missing revision rejected without model"),
        "memory": path("layers", "memoryPairs", pair_index(result, "memoryPairs"), memory, memory,
                       "Approved project value present", "Deleted value and prior replies absent"),
    }


def skills(result, log):
    for key in ("catalogAndVersionChecks", "noPrivateReplay", "grantRevoked",
                "assignmentRevoked", "lateGatewayAnswerBlocked"):
        require(result.get(key) is True, key)
    require(type(result.get("writeAuthorizations")) is int and result["writeAuthorizations"] == 0,
            "read-only skill")
    quotes = result.get("writingQuotes", [])
    unique(((q["endpoint"], q["skip"]) for q in quotes), product(ROUTES, (False, True)), "writing quotes")
    require(len({q["replySeq"] for q in quotes}) == 12 and all(
        type(q["skip"]) is bool and q["origin"] in TELEGRAM
        and (q["endpoint"] not in TELEGRAM or q["origin"] == q["endpoint"]) for q in quotes
    ), "private reply origins")
    records = result.get("logContinuations", [])
    checks = markers(log, "Verified log scope ")
    require(len(records) == len(checks) == 36, "log case count")
    routes = []
    endpoints = result["endpoints"]
    for row, (_, observed) in zip(records, checks, strict=True):
        chain = tuple(row["routes"])
        require(len(chain) == 4 and chain[:3] == observed, "log origins")
        require(all(route in endpoints for route in chain), "log endpoints")
        origin, rewrite, day, comment = (endpoints.index(route) for route in chain)
        require(day == (2 * rewrite - origin) % 6 and comment == (2 * day - rewrite) % 6,
                "date and comment route rotation")
        require(row.get("invalidDateBlocked") is True, "invalid date refusal")
        for key, count in (("rewriteQueries", 0), ("changedDateQueries", 1), ("commentQueries", 1)):
            require(type(row.get(key)) is int and row[key] == count, key)
        routes.append(chain)
    # Each of the three *adjacent* transitions covers the complete Cartesian
    # product independently. The invalid-date control runs on the rewrite route.
    for step in range(3):
        unique((r[step:step + 2] for r in routes), PAIRS, "log transition " + str(step))
    indices = {chain[:2]: i for i, chain in enumerate(routes)}
    lines = {chain[:2]: n for chain, (n, _) in zip(routes, checks, strict=True)}
    data = path("skills", "logContinuations", indices, lines, lines,
                "Original to rewrite, then date and comments with 0/1/1 new reads",
                "Invalid date blocked on the rewrite route in the same case")
    for cell in data["cells"]:
        row = routes[cell["resultIndex"]]
        cell.update(dateRoute=row[2], commentRoute=row[3])
    return {"logReading": data}


def media(log):
    prefix = "Checked one literal page, exact digits and out-of-range rejection "
    checks = indexed(markers(log, prefix), "literal, digits and bounds")
    # The marker follows three actual replies. A generic out-of-range refusal
    # for *all* requests must not satisfy the two positive controls.
    minimum = len("仅 PDF 文字层，未识别插图") + len("CORRECT PAGE 0 AMT -1,230.50")
    for (_, target), line in checks.items():
        replies = log[line - 4:line - 1]
        require(len(replies) == 3, "missing page replies")
        for i, reply in enumerate(replies):
            fields = reply.split()
            require(len(fields) == 6 and fields[:5] == ["File", target, "question", "reply", "chars"]
                    and fields[5].isdigit() and int(fields[5]) >= (minimum if i < 2 else 1),
                    "missing or mismatched page reply")
    sends = markers(log, "Verified exact single request, wrong endpoint and replay ")
    unique((pair for _, pair in sends), product(ROUTES, ("image", "text")), "confirmed media checks")
    require(min(n for n, _ in sends) > max(checks.values()), "local before model")
    return {"attachment": path("media", None, None, checks, checks,
                               "Selected page and exact digits", "Out-of-range page rejected")}


def semantics(paths, result, logs):
    """Cross-check ordered logs with original receipts, never infer a missing direction."""
    copied = markers(logs["writes"], "Rejected copied choice ")
    unique((pair for _, pair in copied), ((a, b) for a, b in product(TELEGRAM, repeat=2) if a != b),
           "cross-bot selection")
    rows = result.get("semantics", [])
    positions = indexed(((n, tuple(row["routes"])) for n, row in enumerate(rows)), "skill continuity")
    for row in rows:
        a, b, c = (row[k] for k in ("original", "skill", "corrected"))
        require(all(type(n) is int and n > 0 and n % 2 == 0 for n in (a, b, c))
                and a < b < c and row["current"] == [c] and row["timeline"] == [a,c],
                "post-skill correction sources")
        require(row["parent"] == 1 and row["revision"] == 3 + result["endpoints"].index(row["routes"][1]),
                "root branch")
    for name, suite, marker, meaning in [
        ("originalTask", "writes", "Located original row ", "Original list row resolves to same card"),
        ("workLog", "writes", "Preserved changed material ", "Manual edit prevented card replacement"),
        ("document", "skills", "Verified root switch branch isolation ",
         "Hidden version rejected, root selected, writing branch and independent draft isolated"),
        ("memory", "skills", "Verified skill correction current history scope ",
         "Skill then correction, compacted current and history, other project excluded"),
        ("logReading", "skills", "Blocked conflicting log ranges ", "Conflicting dates triggered zero reads"),
    ]:
        evidence = indexed(markers(logs[suite], marker), name + " additional checks")
        path_data = paths[name]
        path_data["additional"] = {"suite": suite, "assertion": meaning}
        for cell in path_data["cells"]:
            pair = (cell["source"], cell["target"])
            cell["additionalLine"] = evidence[pair]
            if name in {"document","memory"}:
                cell["semanticIndex"] = positions[pair]
            elif name == "originalTask":
                require(evidence[pair] < cell["positiveLine"], "row before edit")
            elif name == "workLog":
                require(cell["positiveLine"] < evidence[pair] < cell["negativeLine"], "changed draft order")
            else:
                require(evidence[pair] < cell["positiveLine"], "range conflict order")
                require(result["logContinuations"][cell["resultIndex"]].get("rangeConflictBlocked") is True,
                        "no query on conflict")


def verify(results, logs):
    for suite in ("writes", "skills", "layers", "media"):
        lines = logs[suite]
        require(lines and lines[-1] == "OK" and lines.count("OK") == 1, suite + " incomplete or combined")
    for suite in ("writes", "skills"):
        current = results[suite]
        require(current["transport"].startswith("loopback only, synthetic model"), suite + " isolation")
        unique(current["endpoints"], ROUTES, suite + " endpoints")
        for field in ("sdk", "adapters"):
            versions = current[field]
            require(set(versions) == set(HOSTS) and versions == results["writes"][field]
                    and all(re.fullmatch(r"\d{1,6}(?:\.\d{1,6}){2}", v) for v in versions.values()),
                    field + " versions")
    paths = {
        **writes(results["writes"], logs["writes"]), **layers(results["layers"], logs["layers"]),
        **skills(results["skills"], logs["skills"]), **media(logs["media"]),
    }
    semantics(paths, results["skills"], logs)
    total = sum(len(p["cells"]) for p in paths.values())
    require(total == 216, "six paths")
    return {"schema": SCHEMA, "environment": "isolated synthetic loopback", "passed": True,
            "cells": total, "positiveChecks": total, "negativeChecks": total, "routes": ROUTES,
            "sdk": results["writes"]["sdk"], "adapters": results["writes"]["adapters"], "paths": paths,
            "supplementary": {"writingQuoteCases": 12, "logAdjacentTransitions": [36, 36, 36],
                              "imageAndTextConsentCases": 12, "privateTaskHandoffs": 3}}


def read_evidence(root, directory, writes_log=None):
    results, logs, digests = {}, {}, {}
    for suite in ("writes", "skills", "layers", "media"):
        source = directory / f"matrix-{suite}.log"
        if suite == "writes" and writes_log is not None:
            source = writes_log
        raw = source.read_bytes()
        digests[suite + ".log"] = sha256(raw).hexdigest()
        logs[suite] = raw.decode().splitlines()
        if suite != "media":
            raw = (root / ("conversation-matrix-" + suite) / "results.json").read_bytes()
            digests[suite + ".json"] = sha256(raw).hexdigest()
            results[suite] = json.loads(raw)
    return {**verify(results, logs), "inputSha256": digests}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--log-dir", type=Path, required=True)
    parser.add_argument("--writes-log", type=Path)
    parser.add_argument("--results-root", type=Path, default=Path("output/context-isolation-lab"))
    args = parser.parse_args()
    try:
        report = read_evidence(args.results_root, args.log_dir, args.writes_log)
    except Incomplete as exc:
        parser.error("Missing or inconsistent evidence for " + str(exc))
    except (OSError, KeyError, ValueError, TypeError, IndexError, AttributeError):
        parser.error("Unreadable or malformed isolated matrix evidence")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
