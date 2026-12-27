"""Shared Full validation plan and per-run evidence for both maintenance entrypoints.

Only this runner executes the formal plan. Browser acceptance remains opt-in;
unclassified Node tests fail closed instead of silently disappearing from Full.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager, redirect_stdout
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET

WORKSPACE_NODE = (
    "tests/test_workspace_gateway_events.mjs",
    "tests/test_workspace_gateway_run_guard.mjs",
    "tests/test_pi_workspace_transition.mjs",
    "tests/test_workspace_gateway_client.mjs",
    "tests/test_workspace_gateway_history.mjs",
    "tests/test_workspace_history.mjs",
    "tests/test_workspace_history_autoload.mjs",
    "tests/test_workspace_history_integration.mjs",
    "tests/test_workspace_card_messages.mjs",
    "tests/test_workspace_business_cards.mjs",
    "tests/test_workspace_conversations.mjs",
    "tests/test_workspace_directory.mjs",
    "tests/test_workspace_telegram.mjs",
    "tests/test_workspace_memory.mjs",
    "tests/test_conversation_payloads.mjs",
    "tests/test_workspace_progress.mjs",
    "tests/test_workspace_query_groups.mjs",
    "tests/test_workspace_request.mjs",
    "tests/test_workspace_xlsx.mjs",
    "tests/test_workspace_lifecycle.mjs",
    "tests/test_workspace_forms.mjs",
    "tests/test_workspace_skill_report.mjs",
    "tests/test_workspace_skill_editor.mjs",
    "tests/test_workspace_quick_query.mjs",
    "tests/test_workspace_recovery.mjs",
    "tests/test_workspace_oa_history.mjs",
    "tests/test_workspace_performance.mjs",
    "tests/test_workspace_projection.mjs",
    "tests/test_workspace_actionable.mjs",
    "tests/test_workspace_navigation.mjs",
    "tests/test_workspace_task_search.mjs",
    "tests/test_workspace_today.mjs",
    "tests/test_workspace_notifications.mjs",
    "tests/test_workspace_log_reminder.mjs",
    "tests/test_workspace_watches.mjs",
    "tests/test_workspace_daily_digest.mjs",
    "tests/test_admin_modules.mjs",
    "tests/test_business_draft_ui.mjs",
    "tests/test_material_focus_ui.mjs",
    "tests/test_trusted_flow_ui.mjs",
    "tests/test_batch_view_ui.mjs",
    "tests/test_result_view_ui.mjs",
    "tests/test_telegram_bridge_ui.mjs",
    "tests/test_material_preview_ui.mjs",
    "tests/test_pdf_preview_ui.mjs",
)
BROWSER_FIXTURES = ("tests/test_workspace_markdown.browser.js",)
CHECKS = ["public-content", "current-facts", "python-full", "compileall",
          "pip-check", "workspace-node", "openclaw", "openclaw-pack", "installed-wheel"]
REQUIRED_PYTHON_MODULES = ("tests.test_runtime_governance", "tests.test_runtime_backup")
REQUIRED_PYTHON_TEST_FILES = ("tests/test_runtime_governance.py", "tests/test_runtime_backup.py")
EVIDENCE_VERSION = 2
CI_OUTPUT = "output/ci-validation"
CI_PYTEST_SCOPE = ("--strict-markers", "-m", "not browser")


def stamp():
    return datetime.now(timezone.utc).isoformat()


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def save(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def plan(root, *, mcp_app=False, for_ci=False, ci_output=CI_OUTPUT, browser_tests=None):
    root = Path(root).resolve()
    patterns = ("test_*.mjs", "test_*.js", "*.test.mjs", "*.test.js")
    discovered = {p.relative_to(root).as_posix() for pattern in patterns
                  for p in (root / "tests").rglob(pattern)}
    registered = set(WORKSPACE_NODE) | set(BROWSER_FIXTURES)
    if discovered != registered:
        raise ValueError("Validation test classification mismatch; unclassified="
                         + repr(sorted(discovered - registered)) + "; missing="
                         + repr(sorted(registered - discovered)))
    python_tests = sorted(p.relative_to(root).as_posix() for p in (root / "tests").rglob("test_*.py"))
    plugin_tests = sorted(p.relative_to(root).as_posix() for p in
                          (root / "integrations/openclaw-agentbridge/test").glob("*.test.js"))
    plugin_discovered = {p.relative_to(root).as_posix() for pattern in patterns
                         for p in (root / "integrations/openclaw-agentbridge/test").rglob(pattern)}
    if plugin_discovered != set(plugin_tests):
        raise ValueError("OpenClaw tests outside npm test inventory; classify them in the shared plan")
    if not python_tests or not plugin_tests:
        raise ValueError("Full validation requires Python and OpenClaw test inventories")
    # Resolving a venv's python symlink would silently leave that environment.
    python = str(Path(sys.executable).absolute())
    node = shutil.which("node") or "node"
    npm = shutil.which("npm") or "npm"
    stages = []

    def add(name, command, *, cwd=".", files=(), report=None, report_kind="junit", timeout=900):
        stages.append({"id": name, "command": command, "cwd": cwd, "testFiles": list(files),
                       "report": report, "reportKind": report_kind, "timeoutSeconds": timeout})

    browser_enabled = (
        False
        if for_ci
        else (os.environ.get("AGENTBRIDGE_BROWSER_TESTS") == "1" if browser_tests is None else bool(browser_tests))
    )
    output = str(ci_output) if for_ci else "output/release-validation"
    if browser_enabled:
        add("browser-runtime", [python, "-m", "playwright", "install", "chromium"])
    add("public-content", [python, "scripts/check_public_content.py"])
    add("current-facts", [python, "scripts/current_facts.py", "--check"])
    pytest_scope = CI_PYTEST_SCOPE if for_ci else ()
    add("python-non-browser" if for_ci else "python-full",
        [python, "-m", "pytest", "-q", "-n", "4", "--dist", "loadscope",
         *pytest_scope, f"--junitxml={output}/pytest.xml"],
        files=python_tests, report=f"{output}/pytest.xml", timeout=3600)
    add("compileall", [python, "-m", "compileall", "-q", "agentbridge", "bscli"])
    add("pip-check", [python, "-m", "pip", "check"])
    add("workspace-node", [node, "--test", "--test-reporter=junit",
                           f"--test-reporter-destination={output}/workspace-node.xml", *WORKSPACE_NODE],
        files=WORKSPACE_NODE, report=f"{output}/workspace-node.xml")
    # Run the same files as npm test with a machine-readable test report.
    add("openclaw", [node, "--test", "--test-reporter=junit",
                     f"--test-reporter-destination=../../{output}/openclaw.xml",
                     *[str(Path(p).relative_to("integrations/openclaw-agentbridge")) for p in plugin_tests]],
        cwd="integrations/openclaw-agentbridge", files=plugin_tests,
        report=f"{output}/openclaw.xml", timeout=1800)
    # The runner's explicit Node invocation must retain npm test's exact meaning.
    package = read(root / "integrations/openclaw-agentbridge/package.json")
    if package.get("scripts", {}).get("test") != "node --test test/*.test.js":
        raise ValueError("OpenClaw npm test changed; update the shared validation plan")
    add("openclaw-pack", [npm, "run", "pack:check"], cwd="integrations/openclaw-agentbridge")
    if mcp_app or for_ci:
        app = read(root / "integrations/mcp-app/package.json")
        if app.get("scripts", {}).get("test") != "node --test tests/*.test.mjs":
            raise ValueError("MCP App npm test changed; update the shared validation plan")
        add("mcp-app-test", [npm, "test"], cwd="integrations/mcp-app",
            files=sorted(p.relative_to(root).as_posix() for p in
                         (root / "integrations/mcp-app/tests").glob("*.test.mjs")))
    if mcp_app:
        add("mcp-app-check", [npm, "run", "check"], cwd="integrations/mcp-app")
        add("mcp-app-build", [npm, "run", "build"], cwd="integrations/mcp-app")
    add("installed-wheel", [python, "scripts/agentbridge_artifact.py", "build", "--root", str(root),
                            "--output", str(root / output / "runs/{runId}/artifact")],
        report=f"{output}/runs/{{runId}}/artifact/artifact.json", report_kind="artifact")
    browser_group = ({"mode": "excluded", "pytestExpression": "not browser", "manualFixtures": list(BROWSER_FIXTURES)}
                     if for_ci else
                     {"mode": "opt-in", "files": [*BROWSER_FIXTURES, "tests/test_admin_frontend_browser.py"],
                      "pythonEnabled": browser_enabled,
                      "manualFixtures": list(BROWSER_FIXTURES)})
    return {"schema": "agentbridge.ci-plan.v1" if for_ci else "agentbridge.validation-plan.v1",
            "options": {"mcpApp": bool(mcp_app), "browserTests": browser_enabled}, "stages": stages,
            "groups": {"workspaceNode": list(WORKSPACE_NODE), "python": python_tests,
                       "openclaw": plugin_tests, "browserAcceptance": browser_group}}


def verify_required_junit_modules(path, modules=REQUIRED_PYTHON_MODULES):
    cases = list(ET.parse(path).getroot().iter("testcase"))
    for module in modules:
        prefix = module + "."
        matched = [
            c for c in cases
            if (c.get("classname") or "") == module or (c.get("classname") or "").startswith(prefix)
        ]
        if not matched or any(
            c.find("failure") is not None or c.find("error") is not None or c.find("skipped") is not None
            for c in matched
        ):
            raise ValueError(f"Required test module missing or incomplete in JUnit report: {module}")


def test_report(path):
    cases = list(ET.parse(path).getroot().iter("testcase"))
    if not cases:
        raise ValueError("Test report contains no test cases")
    failed = [c for c in cases if c.find("failure") is not None or c.find("error") is not None]
    skipped = [{"test": c.get("classname", "") + "." + c.get("name", ""),
                "reason": c.find("skipped").get("message", "")} for c in cases if c.find("skipped") is not None]
    return {"cases": len(cases), "passed": len(cases) - len(failed) - len(skipped),
            "failed": len(failed), "skipped": skipped}


def evidence_path(receipt, run_id, stage_id):
    # IDs originate only from the shared plan and a fresh UUID in begin().
    return Path(receipt).parent / "runs" / run_id / (stage_id + ".json")


def resolve(value, run_id):
    return value.replace("{runId}", run_id)


def execute_stage(root, receipt, stage, *, env=None, run_id=None):
    """Execute one registered stage; nonzero/timeout/invalid reports remain failed evidence."""
    root, receipt = Path(root).resolve(), Path(receipt)
    current = read(receipt)
    if run_id is not None and current.get("runId") != run_id:
        raise ValueError("Another Full validation replaced this run; restart Full validation")
    if current.get("status") != "running" or stage not in current.get("plan", {}).get("stages", []):
        raise ValueError("Stage requires this run's formal validation plan")
    path = evidence_path(receipt, current["runId"], stage["id"])
    if path.exists():
        raise ValueError("Stage already attempted; restart Full validation")
    # A stale report is removed before launching its producer, never after.
    report_name = resolve(stage["report"], current["runId"]) if stage["report"] else None
    report = root / report_name if report_name else None
    if report:
        report.unlink(missing_ok=True)
        if stage["reportKind"] != "artifact":
            report.parent.mkdir(parents=True, exist_ok=True)
    command = [resolve(value, current["runId"]) for value in stage["command"]]
    record = {"schema": "agentbridge.validation-stage.v1", "runId": current["runId"],
              "stage": stage, "command": command,
              "status": "running", "startedAt": stamp(), "exitCode": None}
    save(path, record)
    start = time.monotonic()
    output = b""
    try:
        process = subprocess.run(command, cwd=root / stage["cwd"], env=env,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 timeout=stage["timeoutSeconds"], check=False)
        output = process.stdout
        record["exitCode"] = process.returncode
        if report and report.is_file():
            summary = test_report(report) if stage["reportKind"] == "junit" else {"schema": read(report)["schema"]}
            record["report"] = {"path": report_name, "sha256": digest(report), "summary": summary}
        if process.returncode:
            raise RuntimeError(f"Validation stage {stage['id']} failed (exit {process.returncode})")
        if report:
            if not report.is_file():
                raise FileNotFoundError("Validation stage did not produce its report: " + stage["id"])
            summary = record["report"]["summary"]
            if stage["reportKind"] == "junit" and (summary["failed"] or summary["passed"] == 0):
                raise ValueError("Test report has failures or no passing tests")
            if (stage["id"] == "python-full"
                    and set(REQUIRED_PYTHON_TEST_FILES) <= set(stage.get("testFiles", ()))):
                verify_required_junit_modules(report)
        record["status"] = "succeeded"
    except BaseException as exc:
        record["status"] = "failed"
        record["failureType"] = type(exc).__name__
        if isinstance(exc, subprocess.TimeoutExpired):
            output = exc.stdout or b""
        raise
    finally:
        # Reports contain synthetic fixtures. Child stdout may contain sensitive
        # diagnostics, so retain a hash/size rather than copying it into CI artifacts.
        record["output"] = {"sha256": hashlib.sha256(output).hexdigest(), "bytes": len(output)}
        if record["status"] == "failed" and output:
            # Keep useful failure diagnostics outside the directory uploaded by
            # CI. mkdtemp is private; never expose child output in exceptions.
            directory = Path(tempfile.mkdtemp(prefix="agentbridge-validation-failure-"))
            diagnostic = directory / (stage["id"] + ".log")
            with diagnostic.open("xb") as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(output)
            record["diagnosticLog"] = str(diagnostic)
        record["elapsedSeconds"] = round(time.monotonic() - start, 3)
        record["finishedAt"] = stamp()
        save(path, record)
        print(json.dumps({"stage": stage["id"], "status": record["status"],
                          "exitCode": record["exitCode"], "elapsedSeconds": record["elapsedSeconds"],
                          "tests": record.get("report", {}).get("summary"),
                          "diagnosticLog": record.get("diagnosticLog")}, ensure_ascii=True), flush=True)


def verify_stages(root, receipt, data):
    """Verify actual reports and immutable stage records, not merely their names."""
    if data.get("evidenceVersion") != EVIDENCE_VERSION or not data.get("runId"):
        raise ValueError("Legacy/incomplete validation receipt; rerun Full validation")
    options = data.get("plan", {}).get("options", {})
    if data.get("plan") != plan(root, mcp_app=options.get("mcpApp", False), browser_tests=options.get("browserTests", False)):
        raise ValueError("Validation plan changed; rerun Full validation")
    records = []
    for stage in data["plan"]["stages"]:
        path = evidence_path(receipt, data["runId"], stage["id"])
        try:
            record = read(path)
        except (OSError, ValueError) as exc:
            raise ValueError("Missing stage evidence: " + stage["id"] + "; rerun Full validation") from exc
        if (record.get("runId") != data["runId"] or record.get("stage") != stage
                or record.get("command") != [resolve(value, data["runId"]) for value in stage["command"]]
                or record.get("status") != "succeeded" or record.get("exitCode") != 0):
            raise ValueError("Failed or stale stage evidence: " + stage["id"])
        if stage["report"]:
            report_name = resolve(stage["report"], data["runId"])
            report = Path(root) / report_name
            evidence = record.get("report", {})
            if (not report.is_file() or evidence.get("path") != report_name
                    or evidence.get("sha256") != digest(report)
                    or evidence.get("summary") != (test_report(report) if stage["reportKind"] == "junit"
                                                     else {"schema": read(report)["schema"]})):
                raise ValueError("Test report changed or incomplete: " + stage["id"])
            if stage["reportKind"] == "junit" and (evidence["summary"]["failed"] or evidence["summary"]["passed"] == 0):
                raise ValueError("Test report has no passing tests: " + stage["id"])
            if (stage["id"] == "python-full"
                    and set(REQUIRED_PYTHON_TEST_FILES) <= set(stage.get("testFiles", ()))):
                verify_required_junit_modules(report)
        records.append({"id": stage["id"], "path": str(path), "sha256": digest(path)})
    if data.get("status") == "succeeded" and data.get("stageEvidence") != records:
        raise ValueError("Validation stage evidence changed; rerun Full validation")
    return records


@contextmanager
def test_environment():
    # Never pass a production session key into tests, including local and CI runs.
    with tempfile.TemporaryDirectory(prefix="agentbridge-validation-") as folder:
        directory = Path(folder).resolve()
        key = directory / "session.key"
        key.write_bytes(os.urandom(32))
        key.chmod(0o600)
        yield {**os.environ, "AGENTBRIDGE_SESSION_KEY_FILE": str(key), "TMPDIR": str(directory)}


@contextmanager
def full_lock(root, *, wait):
    import fcntl
    receipt = Path(root).resolve() / "output/release-validation/full.json"
    receipt.parent.mkdir(parents=True, exist_ok=True)
    with receipt.with_suffix(".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("Another Full validation is in progress in this checkout") from None
        yield receipt


def prune_old_runs(runs_dir, *, keep_run_id, keep=5):
    runs_dir = Path(runs_dir)
    if not runs_dir.is_dir():
        return
    try:
        candidates = [p for p in runs_dir.iterdir() if p.is_dir() and not p.is_symlink() and p.name != keep_run_id]
        candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        for stale in candidates[max(int(keep) - 1, 0):]:
            shutil.rmtree(stale, ignore_errors=True)
    except OSError:
        pass


def _run_full(root, receipt, artifact, *, mcp_app):
    artifact.begin(root, receipt, mcp_app=mcp_app)
    current = read(receipt)
    stages = current["plan"]["stages"]
    with test_environment() as env:
        for stage in stages:
            execute_stage(root, receipt, stage, env=env, run_id=current["runId"])
    artifact.finish(root, receipt, run_id=current["runId"])
    prune_old_runs(receipt.parent / "runs", keep_run_id=current["runId"])


def artifact_module():
    try:
        import agentbridge_artifact as artifact
    except ModuleNotFoundError:
        from scripts import agentbridge_artifact as artifact
    return artifact


def run_full(root, *, mcp_app=False):
    root = Path(root).resolve()
    with full_lock(root, wait=False) as receipt:
        _run_full(root, receipt, artifact_module(), mcp_app=mcp_app)


def prepare_candidate(root, *, reuse_only=False, mcp_app=False):
    root = Path(root).resolve()
    artifact = artifact_module()
    with full_lock(root, wait=not reuse_only) as receipt:
        if receipt.is_file():
            try:
                previous = read(receipt)
            except (ValueError, OSError):
                previous = {}
            if isinstance(previous, dict) and previous.get("status") == "running":
                raise ValueError("Interrupted Full validation; inspect the failed run and restart with validate --full")
            try:
                verified = artifact.verify(root, receipt)
                if mcp_app and not previous["plan"]["options"]["mcpApp"]:
                    raise ValueError("MCP App stages are missing")
                if os.environ.get("AGENTBRIDGE_BROWSER_TESTS") == "1" and not previous["plan"]["options"].get("browserTests", False):
                    raise ValueError("Browser validation stages are missing")
            except (ValueError, OSError, AttributeError, KeyError, TypeError, ET.ParseError, subprocess.CalledProcessError):
                if reuse_only:
                    raise ValueError("No verified receipt for the requested candidate and environment") from None
            else:
                return prepared_release(receipt, verified, "reused")
        elif reuse_only:
            raise ValueError("Missing formal validation receipt")
        _run_full(root, receipt, artifact, mcp_app=mcp_app)
        return prepared_release(receipt, artifact.verify(root, receipt), "full")


def prepared_release(receipt, artifact, mode):
    # Full replaces full.json atomically. Keep this run's verified inode alongside
    # its unique manifest so a later rebuild cannot change the transaction payload.
    snapshot = Path(artifact['manifest']).parent / 'validation.json'
    try:
        os.link(receipt, snapshot)
    except FileExistsError:
        if snapshot.is_symlink() or digest(snapshot) != digest(receipt):
            raise ValueError("Stored release validation differs from its verified receipt") from None
    return {"validation": mode, "artifact": artifact, "receiptPath": str(snapshot), "receiptSha256": digest(receipt)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["full", "show", "prepare"])
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--mcp-app", action="store_true")
    parser.add_argument("--reuse-only", action="store_true")
    args = parser.parse_args()
    if args.reuse_only and args.action != "prepare":
        parser.error("--reuse-only requires prepare")
    if args.action == "prepare":
        with redirect_stdout(sys.stderr):
            result = prepare_candidate(args.root, reuse_only=args.reuse_only, mcp_app=args.mcp_app)
        print(json.dumps(result))
    elif args.action == "full":
        run_full(args.root, mcp_app=args.mcp_app)
    else:
        print(json.dumps(plan(args.root, mcp_app=args.mcp_app), ensure_ascii=True, indent=2))


if __name__ == "__main__":
    main()
