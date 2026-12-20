"""Fault-injection tests for the offline 6 x 6 evidence checker, no transports."""

import json
from itertools import product

import pytest

from tests.support import conversation_matrix_coverage as coverage


@pytest.fixture
def evidence():
    hosts = ("pi", "nanobot", "openclaw")
    routes = [f"{host}-{kind}" for host in hosts for kind in ("telegram", "web")]
    pairs = [list(pair) for pair in product(routes, repeat=2)]
    versions = {host: "1.0.1" for host in hosts}
    common = dict(transport="loopback only, synthetic model", endpoints=routes, adapters=versions, sdk=versions)
    writes = dict(**common, directedLogs=pairs.copy(), directedOriginals=pairs.copy(),
                  naturalReferencesAndCardRecovery=True, materialOpinionOnOriginalCard=True,
                  wrongAccountBlocked=True, wrongConversationBlocked=True, sharedModelCalls=0,
                  unconfirmedSubmissions=0, duplicateSubmissions=0)
    skills = dict(**common, writingQuotes=[], semantics=[], logContinuations=[], writeAuthorizations=0,
                  catalogAndVersionChecks=True, noPrivateReplay=True, grantRevoked=True,
                  assignmentRevoked=True, lateGatewayAnswerBlocked=True)
    layers = dict(environment="loopback", runtime="standard embedded plugin", routes=routes,
                  root=True, deleted=True, orderedPairs=[], memoryPairs=pairs.copy(),
                  settingLookup=routes, quotes=routes, summaries=routes, memory=routes)
    logs = {key: [] for key in ("writes", "skills", "media", "layers")}
    for i, origin in enumerate(routes):
        if origin.endswith("-telegram"):
            for other in routes[::2]:
                if other != origin:
                    logs["writes"].append(f"Rejected copied choice {origin} {other}")
            logs["writes"].append(f"Private choice and original task handoff {origin} {routes[(i+2)%6]}")
        for skip in (True, False):
            skills["writingQuotes"].append(dict(origin=routes[i-i%2], endpoint=origin, skip=skip, replySeq=2*i+skip+1))
        for j, dest in enumerate(routes):
            for text in ("Located original row", "Original card edited with sibling unchanged", "Canceled task did not resume",
                         "Retained log day and material", "Preserved changed material", "Inactive log change refused"):
                logs["writes"].append(f"{text} {origin} {dest}")
            chain = [origin, dest, routes[(2*j-i)%6], routes[(3*j-2*i)%6]]
            skills["logContinuations"].append(dict(routes=chain, rewriteQueries=0, changedDateQueries=1,
                                                    commentQueries=1, invalidDateBlocked=True, rangeConflictBlocked=True))
            skills["semantics"].append(dict(routes=[origin,dest],original=2,skill=4,corrected=6,
                                            parent=1,revision=3+j,current=[6],timeline=[2,6]))
            for text in ("Verified root switch branch isolation", "Verified skill correction current history scope",
                         "Blocked conflicting log ranges"):
                logs["skills"].append(f"{text} {origin} {dest}")
            logs["skills"].append("Verified log scope " + " ".join(chain[:3]))
            logs["layers"].append(f"Checked project memory before and after deletion {origin} {dest}")
            logs["media"].extend(f"File {dest} question reply chars {n}" for n in (128, 160, 20))
            logs["media"].append(f"Checked one literal page, exact digits and out-of-range rejection {origin} {dest}")
    for route, mode in product(routes, ("text", "image")):
        logs["media"].append(f"Verified exact single request, wrong endpoint and replay {route} {mode}")

    # Independently construct a complete Euler circuit of directed document edits.
    outgoing = {route: routes.copy() for route in routes}
    stack, circuit = [routes[0]], []
    while stack:
        if outgoing[stack[-1]]:
            stack.append(outgoing[stack[-1]].pop())
        else:
            circuit.append(stack.pop())
    for i, current in enumerate(circuit):
        if i:
            layers["orderedPairs"].append([circuit[i-1], current])
            logs["layers"].append(f"Rejected non-existent version {circuit[i-1]} {current}")
        logs["layers"].append(f"Document {i+1} {current}")
    for log in logs.values():
        log.append("OK")
    return {"writes": writes, "skills": skills, "layers": layers}, logs


def test_offline_report_reads_all_inputs_with_independent_totals_and_no_raw_log_data(evidence, tmp_path):
    data, logs = evidence
    for name, result in data.items():
        folder = tmp_path / ("conversation-matrix-" + name)
        folder.mkdir()
        (folder / "results.json").write_text(json.dumps(result))
    for name, log in logs.items():
        (tmp_path / ("matrix-" + name + ".log")).write_text("private-fixture\n" + "\n".join(log) + "\n")
    rerun = tmp_path / "matrix-writes2.log"
    (tmp_path / "matrix-writes.log").rename(rerun)
    result = coverage.read_evidence(tmp_path, tmp_path, rerun)
    assert result["passed"] and result["positiveChecks"] == result["negativeChecks"] == result["cells"] == 216
    assert len(result["inputSha256"]) == 7 and "private-fixture" not in json.dumps(result)
    assert set(result["paths"]) == {"originalTask", "document", "memory", "workLog", "logReading", "attachment"}
    pairs = set(product(data["layers"]["routes"], repeat=2))
    for path in result["paths"].values():
        assert len(path["cells"]) == 36
        assert {(r["source"], r["target"]) for r in path["cells"]} == pairs
        assert all(v == 6 for v in [*path["sources"].values(), *path["targets"].values()])
        assert path["directions"] == {"sameEndpoint": 6, "sameChannel": 12, "sameHost": 6, "bothChanged": 12}
        for row in path["cells"]:
            assert row["positiveLine"] > 1 and row["negativeLine"] > 1


@pytest.mark.parametrize("suite,prefix", [
    ("writes", "Canceled task did not resume"), ("writes", "Retained log day"),
    ("writes", "Original card edited"), ("writes", "Inactive log change refused"),
    ("layers", "Rejected non-existent version"), ("layers", "Checked project memory"),
    ("writes", "Located original row"), ("writes", "Rejected copied choice"),
    ("writes", "Preserved changed material"), ("skills", "Verified root switch branch"),
    ("skills", "Verified skill correction"), ("skills", "Blocked conflicting log ranges"),
    ("skills", "Verified log scope"), ("media", "Checked one literal page"),
    ("media", "Verified exact single request"),
])
@pytest.mark.parametrize("fault", ["missing", "duplicate"])
def test_missing_or_duplicate_direction_is_not_a_pass(evidence, suite, prefix, fault):
    _, logs = evidence
    lines = logs[suite]
    first, second, *_ = [i for i, text in enumerate(lines) if text.startswith(prefix)]
    if fault == "missing":
        del lines[first]
    else:
        lines[first] = lines[second]
    with pytest.raises(coverage.Incomplete):
        coverage.verify(*evidence)


@pytest.mark.parametrize("suite,field", [
    ("writes", "directedOriginals"), ("writes", "directedLogs"),
    ("layers", "orderedPairs"), ("layers", "memoryPairs"), ("skills", "logContinuations"),
])
def test_missing_result_cell_even_with_complete_log_fails(evidence, suite, field):
    evidence[0][suite][field].pop(17)
    with pytest.raises(coverage.Incomplete):
        coverage.verify(*evidence)


@pytest.mark.parametrize("fault", [
    "all-denied", "extra-read", "missing-comment", "invalid-date", "switched-comment-target",
    "missing-version", "missing-authority", "truncated", "stitched", "unrelated-document", "all-pages-denied",
])
def test_deny_all_or_cross_linked_evidence_cannot_satisfy_positive_and_negative_cases(evidence, fault):
    data, logs = evidence
    row = data["skills"]["logContinuations"][0]
    if fault == "all-denied":
        logs["writes"] = [line for line in logs["writes"] if not line.startswith("Original card edited")]
    elif fault == "extra-read":
        row["rewriteQueries"] = 1
    elif fault == "missing-comment":
        row["commentQueries"] = 0
    elif fault == "invalid-date":
        row["invalidDateBlocked"] = False
    elif fault == "switched-comment-target":
        row["routes"][3] = "nanobot-telegram"
    elif fault == "missing-version":
        data["layers"]["root"] = False
    elif fault == "missing-authority":
        data["writes"]["wrongAccountBlocked"] = False
    elif fault == "truncated":
        logs["media"].pop()
    elif fault == "stitched":
        logs["skills"].append("OK")
    elif fault == "unrelated-document":
        data["layers"]["orderedPairs"].reverse()
    elif fault == "all-pages-denied":
        logs["media"] = [line.replace("chars 128", "chars 20").replace("chars 160", "chars 20")
                         for line in logs["media"]]
    with pytest.raises(coverage.Incomplete):
        coverage.verify(*evidence)

@pytest.mark.parametrize("damage", [
    {"timeline":[6,2]}, {"current":[2]}, {"skill":8}, {"parent":2}, {"revision":1}
])
def test_incorrect_correction_or_branch_cannot_pass_with_complete_direction_log(evidence, damage):
    evidence[0]["skills"]["semantics"][17].update(damage)
    with pytest.raises(coverage.Incomplete):
        coverage.verify(*evidence)
