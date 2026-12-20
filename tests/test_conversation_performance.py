"""Reject discrepancies in the raw Q09 inputs, independent of the report writer."""
import itertools
import json

import pytest

from tests.support import conversation_performance as perf


def fixture(dest):
    plan = dict(revisions=dict(design=perf.DESIGN, deployed="before", candidate="after"),
                fixture=perf.digest(perf.Path(perf.FIXTURE)), runner=perf.digest(perf.Path(perf.__file__)),
                repeats=25, warmup=1)
    perf.write(dest / "plan.json", plan)
    for label, commit in plan["revisions"].items():
        records, loops = [], []
        for c, budget, mode in itertools.product(range(8), (8000, 24000, 88000), ("recent", "full", "summary", "protocol")):
            t = 7 if label == "candidate" and c == 0 and mode == "protocol" else 1
            row = dict(case=str(c), budget=budget, samples_ms=[[t]*25, [t]*25],
                       first_ms=[t, t], total_ms=[t, t])
            if mode == "protocol":
                loops.append(dict(row, correct=True))
            else:
                n = 800 if mode == "full" else 500
                records.append(dict(row, mode=mode, pairs=199, hits=1, targets=1, stale=0, other_projects=0,
                                    serialized_bytes=n, bytes=n, tokens=n, sql_selects=1, model_calls=0, business_queries=0))
        samples = {str(n): {"payload_bytes": n} for n in (0, 200, 1200, 2400)}
        raw = dest / (label + ".json")
        perf.write(raw, dict(encoder="o200k_base", tiktoken="0.14.0", reader="exact-reader/3",
                             rounds=25, records=records, local_protocol=loops,
                             storage=dict(samples=samples, ratio=1, indexed=60, after_clear={"rows": 0})))
        perf.write(dest / (label + ".meta.json"), dict(label=label, commit=commit,
                   plan=perf.digest(dest / "plan.json"), raw=perf.digest(raw)))


@pytest.mark.parametrize("fault", ["revision", "removed", "missing", "replaced", "p95", "digest", "budget", "growth"])
def test_q09_raw_inputs_are_bound_to_each_implementation(tmp_path, fault):
    fixture(tmp_path)
    observed = perf.compare(tmp_path, "after", "before")
    assert len(observed["comparisons"]) == 384 and len(observed["failures"]) == 12
    assert "before" in perf.report(observed)
    data = tmp_path / "deployed.json"
    raw = json.loads(data.read_text())
    metadata = tmp_path / "deployed.meta.json"
    meta = json.loads(metadata.read_text())
    if fault == "revision":
        meta["commit"] = "earlier"
    elif fault == "removed":
        raw["local_protocol"].pop()
    elif fault == "missing":
        raw["records"][0]["samples_ms"][0].pop()
    elif fault == "replaced":
        raw["records"][0] = raw["records"][1]
    elif fault == "p95":
        raw["records"][0]["total_ms"][1] = 3
    elif fault == "budget":
        raw["records"][0]["bytes"] = 999999
    elif fault == "growth":
        raw["storage"]["ratio"] = 2
    data.write_text(json.dumps(raw))
    if fault != "digest":
        meta["raw"] = perf.digest(data)
    metadata.write_text(json.dumps(meta))
    with pytest.raises(ValueError):
        perf.compare(tmp_path, "after", "before")
