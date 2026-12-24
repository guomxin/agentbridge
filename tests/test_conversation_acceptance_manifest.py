"""Independent negative controls for the evidence index. No service or browser required."""
import json
import re

import pytest

from tests.support import conversation_acceptance_manifest as gate
from tests.support import conversation_performance as perf


def test_frozen_design_has_exact_function_anchors():
    spec = gate.read(gate.SPEC)
    gate.validate_spec(spec)
    for suffix, expected in [("", gate.IDS), ("补充", gate.SUPPLEMENT)]:
        doc = gate.ROOT / f"docs/架构设计/中央共享会话上下文与业务连续性整改{suffix}设计.md"
        if doc.exists():  # The test-only archive omits docs.
            rows = re.findall(r"^\| ([A-Z]\d\d) (P[012]) ", doc.read_text(), re.M)
            assert sorted(rows) == sorted((key, spec[key]["priority"]) for key in expected)
    for node in gate.selectors(spec):
        assert gate.test_anchor(node).startswith(node.split("::")[0] + "#L")


def test_fail_closed_on_wrong_scope_or_missing_parameter(tmp_path):
    xml = tmp_path / "pytest.xml"
    base = "tests/test_one.py::test_x"
    expected = {base: {base + "[a]", base + "[b]"}}

    def verify(*cases):
        xml.write_text("<testsuite>" + "".join(
            f'<testcase classname="tests.test_one" name="test_x[{key}]">{status}</testcase>'
            for key, status in cases) + "</testsuite>")
        gate.verify_reports(expected, {"python-full": xml})

    a, b = ("a", ""), ("b", "")
    verify(a, b)
    for cases in ((a,), (a, a), (a, b, b), (a, ("c", "")), (a, ("b", "<skipped/>")),
                  (a, ("b", "<failure/>")), (a, ("b", "<error/>"))):
        with pytest.raises(ValueError, match="test_x"):
            verify(*cases)
    for field, value in (("directions", ["document", "document"]), ("directions", ["unrelated"]),
                         ("webTelegram", "戊"), ("webTelegram", "乙"), ("supplement", [])):
        spec = gate.read(gate.SPEC)
        spec["T04"][field] = value
        with pytest.raises(ValueError):
            gate.validate_spec(spec)
    with pytest.raises(ValueError, match="duplicate JSON"):
        gate.unique([("T01", {}), ("T01", {})])


def test_performance_rejects_wrong_predecessor_or_edited_measurements(tmp_path):
    plan = dict(revisions=dict(design=perf.DESIGN, deployed="prior", candidate="now"), warmup=1, repeats=25)
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(plan))
    with pytest.raises(ValueError, match="wrong baseline"):
        perf.compare(tmp_path, "now", "prior-copy")
    raw = tmp_path / "candidate.json"
    raw.write_text("{}")
    meta = dict(label="candidate", commit="now", raw=gate.digest(raw), plan=gate.digest(path))
    (tmp_path / "candidate.meta.json").write_text(json.dumps(meta))
    raw.write_text('{"rounds": 25}')
    with pytest.raises(ValueError, match="digest mismatch"):
        perf.load(tmp_path, "candidate", "now")
    assert perf.stats(list(range(25))) == [12, 23]
    with pytest.raises(ValueError, match="invalid samples"):
        perf.stats(list(range(24)))


def test_stage_must_belong_to_single_candidate_run_and_match_digest(tmp_path):
    full = dict(inputs=dict(commit="now"), runId="run", status="succeeded", stageEvidence=[])
    for name in ("workspace-node", "python-full"):
        xml = tmp_path / f"{name}.xml"
        xml.write_text("<testsuite/>")
        stage = tmp_path / f"{name}.json"
        stage.write_text(json.dumps(dict(runId="run", stage=dict(id=name), status="succeeded", exitCode=0,
                                         report=dict(path=str(xml), sha256=gate.digest(xml)))))
        full["stageEvidence"].append(dict(id=name, path=str(stage), sha256=gate.digest(stage)))
    assert set(gate.bind_full(full, "now")) == {"workspace-node", "python-full"}
    with pytest.raises(ValueError, match="wrong Full"):
        gate.bind_full(full, "prior")
    with pytest.raises(ValueError, match="stage identity"):
        gate.bind_full(dict(full, runId="copied"), "now")
    xml.write_text("<testsuite tests='1'/>")
    with pytest.raises(ValueError, match="JUnit digest"):
        gate.bind_full(full, "now")


def test_continuity_rejects_swapped_turns_or_wrong_fact_ancestry():
    route = dict(P="pi-web", p="pi-telegram", N="nanobot-web", n="nanobot-telegram",
                 O="openclaw-web", o="openclaw-telegram")
    chain = "PPnOpNooPnOpNoPnONoPn" + "PON"*9 + "nOpNoPnppNoPnooOONppon"
    turns = [[n * 2, route[letter], int(n in (1, 17, 65, 69) or 9 <= n <= 15 or 22 <= n <= 53)]
             for n, letter in enumerate(chain, 1)]
    facts = [[98, [26]], [100, [2]], [102, [2, 26]], [104, [26]], [106, [26]], [130, [26]]]
    gate.validate_turns(turns, facts, 0)
    with pytest.raises(ValueError, match="fact history"):
        gate.validate_turns(turns, facts[:2] + [[102, [26]]] + facts[3:], 0)
    turns[5][1], turns[6][1] = turns[6][1], turns[5][1]
    with pytest.raises(ValueError, match="turn order"):
        gate.validate_turns(turns, facts, 0)


def test_production_receipts_require_real_private_routes_and_restoration():
    turns = [dict(n=n, via=route, state="answered", seen=1, dm=True,
                  hostReceipt="not_projected_for_shared_turn" if route == "openclaw.telegram" else "confirmed")
             for n, route in enumerate(sorted(gate.ROUTES), 1)]
    data = dict(commit="now", turns=turns, sameThreadAndEpoch=True, total=6, webLabelsMatched=6,
                routes=dict.fromkeys(gate.ROUTES, 1), delta=dict(auth=0, approved=0, fields=0, commits=0, traces=0),
                restored=dict(zero=True, prior=True, choices=list(gate.ROUTES), settings=True, accessible=True))
    assert gate.real_turns(data, "now") == data["routes"]
    with pytest.raises(ValueError, match="real candidate"):
        gate.real_turns(data, "old")
    for target, name, replacement in ((data["restored"], "zero", False), (data["delta"], "auth", 1),
                                       (turns[0], "dm", False), (turns[0], "hostReceipt", "unknown"),
                                       (turns[-1], "via", turns[0]["via"])):
        old = target[name]
        target[name] = replacement
        with pytest.raises(ValueError):
            gate.real_turns(data, "now")
        target[name] = old


def test_three_host_wire_checks_reject_a_substitution():
    rows = [[key, host, 470 + 2 * n + offset, "a" * 64]
            for key, offset in (("negative", 0), ("missing", 60))
            for n, host in enumerate(("nanobot-web", "pi-web", "openclaw-web"))]
    gate.validate_wires(rows)
    for damaged in [rows[:5], rows[:5] + rows[:1], rows[:5] + [[*rows[-1][:2], 470, "b" * 64]]]:
        with pytest.raises(ValueError, match="wire probes"):
            gate.validate_wires(damaged)


def test_spec_selector_swap_is_rejected_and_real_turns_validates_delivery_and_choices():
    spec = gate.read(gate.SPEC)
    spec["Q07"]["supplement"], spec["T04"]["supplement"] = spec["T04"]["supplement"], spec["Q07"]["supplement"]
    with pytest.raises(ValueError, match="selector mismatch"):
        gate.validate_spec(spec)

    base_turns = [
        dict(
            n=n,
            via=route,
            state="answered",
            seen=1,
            dm=True,
            delivery="complete",
            presented=True,
            parts=1,
            messageIds=[100 + n],
            hostReceipt="not_projected_for_shared_turn" if route == "openclaw.telegram" else "confirmed",
        )
        for n, route in enumerate(sorted(gate.ROUTES), 1)
    ]
    data = dict(
        commit="now",
        turns=base_turns,
        sameThreadAndEpoch=True,
        total=6,
        webLabelsMatched=6,
        routes=dict.fromkeys(gate.ROUTES, 1),
        delta=dict(auth=0, approved=0, fields=0, commits=0, traces=0),
        restored=dict(
            zero=True,
            prior=True,
            choices={route: True for route in gate.ROUTES},
            settings=True,
            accessible=True,
        ),
    )
    assert gate.real_turns(data, "now") == data["routes"]
    for mutation in (
        lambda d: d["turns"][0].__setitem__("delivery", "partial"),
        lambda d: d["turns"][0].__setitem__("delivery", "unknown"),
        lambda d: d["turns"][0].__setitem__("presented", False),
        lambda d: d["turns"][0].__setitem__("parts", 0),
        lambda d: d["turns"][0].__setitem__("messageIds", []),
        lambda d: d["restored"]["choices"].__setitem__(next(iter(gate.ROUTES)), False),
    ):
        sample = json.loads(json.dumps(data))
        mutation(sample)
        with pytest.raises(ValueError):
            gate.real_turns(sample, "now")

