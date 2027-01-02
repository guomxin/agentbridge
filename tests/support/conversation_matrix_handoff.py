"""Run the isolated ordered-pair matrix without a browser, network or production accounts.

python -m tests.support.conversation_matrix_handoff --output /path/to/new-directory
Use --candidate <full-commit> for a clean, fixed checkout. Keep retries in new directories.
"""
import argparse
from collections import Counter
from datetime import datetime, timezone
import json
from pathlib import Path
import socket
import subprocess
import time

import pytest

from tests.support.conversation_matrix_coverage import PAIRS, ROUTES


ROOT = Path(__file__).resolve().parents[2]
SUITES = {
    "authority": ("authority", {"authority": 144}),
    "handoff": ("directions", {key: 36 for key in ("source", "task", "progress", "revoke",
                                                   "switch", "card", "log")} | {"pending": 22 * len(ROUTES)}),
}


EXPECTED = {
    "source": "read_original_without_fetch", "task": "settlement_once_at_target_inspect_at_source",
    "progress": "one_read_per_page", "revoke": "deny_revoked_handle",
    "switch": "isolate_then_restore_conversation", "card": "same_card_with_prepare_disabled",
    "log": "same_unsubmitted_work_log", "pending": "preview_exact_workflow_without_preparing",
    "authority": "deny_obsolete_and_foreign_handles_keep_independent_projections",
}


def complete_matrix(rows, expected):
    """Check actual directions. Repeated rows cannot stand in for missing endpoints."""
    if len(rows) != sum(expected.values()) or any(r["status"] != "passed" or not r.get("receipts") for r in rows):
        return False
    for name in expected:
        group = [r for r in rows if r["case"] == name]
        if name == "pending":
            from agentbridge.core.conversation_oa_selection import WORKFLOW_NAMES
            names = Counter((profile, route) for profile in WORKFLOW_NAMES for route in ROUTES)
            if any(r.get("business") != WORKFLOW_NAMES.get(r["profile"]) for r in group):
                return False
            if any(Counter((r["profile"], r[end]) for r in group) != names for end in ("source", "target")):
                return False
        elif name == "authority":
            needed = Counter((change, a, b) for change in ("session", "logs", "yuque", "restore") for a, b in PAIRS)
            if Counter((r["change"], r["source"], r["target"]) for r in group) != needed:
                return False
        elif Counter((r["source"], r["target"]) for r in group) != Counter(PAIRS):
            return False
    return True


def _git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()


def _now():
    return datetime.now(timezone.utc).isoformat()


class Report:
    def __init__(self, out):
        self.out = out
        self.cases = {}
        self.started = {}

    @pytest.fixture(autouse=True)
    def isolated(self, monkeypatch):
        def reject(*args, **kwargs):
            pytest.fail("outbound network in isolated matrix")

        monkeypatch.setattr(socket.socket, "connect", reject)
        monkeypatch.setattr(socket.socket, "connect_ex", reject)

    def pytest_collection_finish(self, session):
        for item in session.items:
            params = item.callspec.params
            name = item.originalname.removeprefix("test_")
            self.cases[item.nodeid] = dict(case=name, expected=EXPECTED[name], **params, status="unrun")
        self.save()

    def save(self):
        path = self.out / "rows.json"
        path.with_suffix(".tmp").write_text(json.dumps(list(self.cases.values()), ensure_ascii=False, indent=2))
        path.with_suffix(".tmp").replace(path)

    def pytest_runtest_logstart(self, nodeid):
        self.started[nodeid] = time.perf_counter()
        self.cases[nodeid]["started"] = _now()

    def pytest_runtest_logreport(self, report):
        row = self.cases[report.nodeid]
        row[report.when + "Ms"] = round(report.duration * 1000, 2)
        if report.failed or report.skipped:
            row.update(status=report.outcome, phase=report.when)
            crash = getattr(report.longrepr, "reprcrash", None)
            if crash:
                row["location"] = f"{Path(crash.path).name}:{crash.lineno}"
        if report.when in {"call", "teardown"}:
            for key, value in report.user_properties:
                if key in {"authority", "business", "receipts"}:
                    row[key] = value
            if report.when == "call" and report.passed:
                row["status"] = "passed"
        if report.when == "teardown":
            row["durationMs"] = round((time.perf_counter() - self.started[report.nodeid]) * 1000, 2)
            self.save()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--candidate")
    parser.add_argument("--suite", choices=[*SUITES, "all"], default="all")
    parser.add_argument("--attempt", choices=("first", "retry", "after-fix"), default="first")
    args = parser.parse_args()
    expected, files = {}, []
    for name, (module, counts) in SUITES.items():
        if args.suite in ("all", name):
            expected.update(counts)
            files.append(str(Path(__file__).with_name(f"conversation_matrix_{module}.py")))
    head, dirty = _git("rev-parse", "HEAD"), bool(_git("status", "--porcelain"))
    if args.candidate and (head != args.candidate or dirty):
        parser.error("candidate requires the exact clean checkout")
    args.output.mkdir(parents=True, mode=0o700)
    summary = dict(started=_now(), revision=head, dirty=dirty, attempt=args.attempt, expected=expected,
                   layer="isolated-central", acknowledgements="synthetic", externalDelivery=False,
                   liveModel=False, liveDownstream=False)
    path = args.output / "summary.json"
    path.write_text(json.dumps(summary, indent=2))
    report = Report(args.output)
    code = pytest.main(["-q", "--disable-warnings", "--tb=no", *files], plugins=[report])
    rows = list(report.cases.values())
    passed = Counter(row["case"] for row in rows if row["status"] == "passed")
    complete = code == 0 and passed == expected and complete_matrix(rows, expected)
    if args.candidate and (_git("rev-parse", "HEAD") != head or _git("status", "--porcelain")):
        complete = False
    summary.update(ended=_now(), passed=passed, complete=complete, pytestExit=int(code))
    path.write_text(json.dumps(summary, indent=2))
    return 0 if complete else 1


if __name__ == "__main__":
    raise SystemExit(main())
