"""The isolated handoff runner must reject missing directions even when totals still match."""
import pytest

from agentbridge.core.conversation_oa_selection import WORKFLOW_NAMES
from tests.support.conversation_matrix_coverage import PAIRS, ROUTES
from tests.support.conversation_matrix_handoff import SUITES, complete_matrix


@pytest.mark.parametrize("suite", ["authority", "handoff"])
def test_handoff_denominator_checks_each_direction(suite):
    _, expected = SUITES[suite]

    def row(case, source, target, **extra):
        return dict(case=case, source=source, target=target, status="passed", receipts={"turns": 2}, **extra)

    rows = []
    for case in expected:
        if case == "pending":
            for profile, business in WORKFLOW_NAMES.items():
                rows.extend(row(case, a, b, profile=profile, business=business)
                            for a, b in zip(ROUTES, ROUTES[1:] + ROUTES[:1]))
        elif case == "authority":
            for change in ("session", "logs", "yuque", "restore"):
                rows.extend(row(case, a, b, change=change) for a, b in PAIRS)
        else:
            rows.extend(row(case, a, b) for a, b in PAIRS)
    assert complete_matrix(rows, expected)
    assert not complete_matrix(rows[1:], expected)
    assert not complete_matrix([rows[1], *rows[1:]], expected)
    assert not complete_matrix([*rows[:-1], dict(rows[-1], status="skipped")], expected)
    assert not complete_matrix([*rows[:-1], dict(rows[-1], receipts={})], expected)
    if suite == "handoff":
        last = rows[-1]
        assert last["case"] == "pending"
        assert not complete_matrix([*rows[:-1], dict(last, target=rows[-2]["target"])], expected)
        assert not complete_matrix([*rows[:-1], dict(last, business="unknown")], expected)
