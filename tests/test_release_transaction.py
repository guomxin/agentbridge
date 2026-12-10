"""Failure injection uses real files/SQLite; service and package commands are fakes."""
import base64
from contextlib import closing
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location("release_transaction", Path(__file__).resolve().parents[1] / "scripts/agentbridge_release.py")
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)


class FixtureRelease(release.Release):
    fail_install = False
    fail_health = False
    fail_backup = False
    change_schema = False
    fail_after_confirmation = False
    fail_backup_timer = False

    def run(self, *args, capture=False, timeout=180):
        args = tuple(str(a) for a in args)
        self.commands.append(args)
        if self.fail_install and "install" in args:
            raise RuntimeError("injected install failure")
        if self.fail_backup_timer and args[:3] == ("systemctl", "enable", "--now"):
            raise RuntimeError("injected backup timer failure")
        if self.fail_after_confirmation and args[:3] == ("systemctl", "start", "agentbridge-backup.service"):
            raise RuntimeError("injected ancillary backup failure")
        if "ActiveState" in args:
            return "active" if args[2].endswith(".timer") else "inactive"
        if "--format=json" in args:
            return "[]"
        return ""

    def user_python(self, previous, *args, **kwargs):
        if previous and args[0] == "-c" and "find_spec" in args[1]:
            return "bscli.cli.main"
        if "backup-create" in args:
            self.commands.append(("backup-cli", args[1]))
            if self.fail_backup:
                raise RuntimeError("injected recovery point failure")
            return json.dumps({"passed": True, "manifestPath": "fixture-backup.manifest.json"})
        if "import agentbridge; print(agentbridge.__file__)" in args:
            return str(self.directory / "venv/lib/site-packages/agentbridge/__init__.py")
        return ""

    def ready(self, previous=False):
        self.commands.append(("ready", previous))
        if not previous and self.change_schema:
            with closing(sqlite3.connect(self.root / "data/agentbridge.db")) as db:
                db.execute("CREATE TABLE incompatible(new_field TEXT)")
        if not previous and self.fail_health:
            raise RuntimeError("injected candidate health failure")


class ReleaseTransactionTests(unittest.TestCase):
    def test_renamed_candidate_backs_up_with_previous_cli(self):
        self.subject.execute()
        self.assertIn(("backup-cli", "bscli.cli.main"), self.subject.commands)

    def test_unknown_previous_cli_refuses_before_stopping(self):
        subject = self.subject
        with patch.object(subject, "previous_cli", side_effect=RuntimeError("Unknown previous CLI")):
            with self.assertRaisesRegex(RuntimeError, "Unknown previous CLI"):
                subject.execute()
        self.assertFalse(any(c[:2] == ("systemctl", "stop") for c in subject.commands))
    def test_reviewed_transition_requires_exact_before_and_after(self):
        before = {"agentbridge.db": {"schema": ["old"]}, "other.db": {"schema": []}}
        after = {"agentbridge.db": {"schema": ["new"]}, "other.db": {"schema": []}}
        policy = {"dataCompatibility": "reviewed-schema-transition", "schemaTransitions": {
            "agentbridge.db": {"beforeSha256": release.schema_digest(before["agentbridge.db"]),
                              "afterSha256": release.schema_digest(after["agentbridge.db"])}}}
        self.assertTrue(release.authorized_schema_transition(policy, before, after))
        self.assertFalse(release.authorized_schema_transition(policy, after, after))
        self.assertFalse(release.authorized_schema_transition(policy, before, before))
        self.assertFalse(release.authorized_schema_transition(policy, before, {**after, "other.db": {"schema": ["bad"]}}))

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        (root / "config").mkdir()
        (root / "config/release.env").write_text("AGENTBRIDGE_RELEASE_ID=old\n")
        units = root / "systemd"
        units.mkdir()
        names = ("agentbridge.service", "agentbridge-backup.service", "agentbridge-backup.timer")
        for name in names:
            (units / name).write_text("old " + name)
        for relative in release.DATABASES:
            path = root / "data" / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(path)) as db:
                db.execute("CREATE TABLE evidence(value TEXT)")
                db.execute("INSERT INTO evidence VALUES ('keep-business-data')")
                db.commit()
        wheel = root / "fixture.whl"
        wheel.write_bytes(b"candidate")
        config = {"root": str(root), "releaseId": "new", "service": "agentbridge", "host": "fixture",
                  "policy": {"compatibleFrom": ["old"], "dataCompatibility": "no-migration"},
                  "wheel": str(wheel), "wheelName": wheel.name,
                  "sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
                  "artifact": "e30=", "validation": "e30=",
                  "units": {n: base64.b64encode(("new " + n).encode()).decode() for n in names}}
        self.subject = FixtureRelease(config, unit_root=units)
        self.subject.commands = []

    def assert_old(self):
        s = self.subject
        self.assertEqual(s.active_release(), "old")
        self.assertFalse(s.current.is_symlink())
        self.assertEqual((s.unit_root / "agentbridge.service").read_text(), "old agentbridge.service")
        with closing(sqlite3.connect(s.root / "data/agentbridge.db")) as db:
            self.assertEqual(db.execute("SELECT value FROM evidence").fetchall(), [("keep-business-data",)])

    def test_install_failure_never_stops_or_mutates_live_release(self):
        s = self.subject
        s.fail_install = True
        with self.assertRaisesRegex(RuntimeError, "install failure"):
            s.execute()
        self.assert_old()
        self.assertEqual(s.state["status"], "preparation_failed")
        self.assertFalse(any(c[:2] == ("systemctl", "stop") for c in s.commands))

    def test_bad_hash_never_stops_live_release(self):
        s = self.subject
        s.config["sha256"] = "bad"
        with self.assertRaisesRegex(RuntimeError, "hash mismatch"):
            s.execute()
        self.assert_old()
        self.assertFalse(any(c[:2] == ("systemctl", "stop") for c in s.commands))

    def test_wrong_predecessor_is_refused(self):
        self.subject.config["policy"]["compatibleFrom"] = ["other"]
        with self.assertRaisesRegex(RuntimeError, "predecessor"):
            self.subject.execute()
        self.assert_old()

    def test_backup_failure_restores_old_service_without_switch(self):
        s = self.subject
        s.fail_backup = True
        with self.assertRaisesRegex(RuntimeError, "recovery point failure"):
            s.execute()
        self.assert_old()
        self.assertEqual(s.state["status"], "rolled_back")
        self.assertIn(("ready", True), s.commands)

    def test_health_failure_restores_units_pointer_and_identity_not_data(self):
        s = self.subject
        s.fail_health = True
        with self.assertRaisesRegex(RuntimeError, "health failure"):
            s.execute()
        self.assert_old()
        self.assertEqual(s.state["status"], "rolled_back")
        self.assertFalse(s.state["automaticDataRestore"])

    def test_forward_only_health_failure_forbids_semantically_unsafe_rollback(self):
        s = self.subject
        s.config['policy'].update(dataCompatibility='reviewed-forward-only', reason='Old program ignores new execution contracts')
        s.fail_health = True
        with self.assertRaisesRegex(RuntimeError, 'health failure'):
            s.execute()
        self.assertEqual(s.state['status'], 'manual_recovery_required')
        self.assertTrue(s.state['candidateStartAttempted'])
        self.assertEqual(s.active_release(), 'new')
        self.assertNotIn(('ready', True), s.commands)
        persisted = json.loads((s.directory / 'deployment.json').read_text())
        self.assertTrue(persisted['candidateStartAttempted'])

    def test_forward_only_failure_before_candidate_start_can_restore_previous(self):
        s = self.subject
        s.config['policy'].update(dataCompatibility='reviewed-forward-only', reason='Reviewed semantic change')
        s.fail_backup = True
        with self.assertRaisesRegex(RuntimeError, 'recovery point failure'):
            s.execute()
        self.assert_old()
        self.assertEqual(s.state['status'], 'rolled_back')

    def test_forward_only_still_requires_unchanged_sql_schema(self):
        s = self.subject
        s.config['policy'].update(dataCompatibility='reviewed-forward-only', reason='Reviewed semantic change')
        s.change_schema = True
        with self.assertRaisesRegex(RuntimeError, 'contract violated'):
            s.execute()
        self.assertEqual(s.state['status'], 'manual_recovery_required')

    def test_forward_only_success_keeps_backup_and_confirmation(self):
        s = self.subject
        s.config['policy'].update(dataCompatibility='reviewed-forward-only', reason='Reviewed semantic change')
        s.execute()
        self.assertEqual(s.state['status'], 'confirmed')
        self.assertIn('recoveryPoint', s.state)

    def test_forward_only_start_reply_loss_persists_marker_before_command(self):
        s = self.subject
        s.config['policy'].update(dataCompatibility='reviewed-forward-only', reason='Reviewed semantic change')
        run = s.run
        def lose_reply(*args, **kwargs):
            if args == ('systemctl', 'start', s.service):
                receipt = json.loads((s.directory / 'deployment.json').read_text())
                self.assertTrue(receipt['candidateStartAttempted'])
                run(*args, **kwargs)
                raise RuntimeError('start reply lost after command')
            return run(*args, **kwargs)
        with patch.object(s, 'run', side_effect=lose_reply):
            with self.assertRaisesRegex(RuntimeError, 'reply lost'):
                s.execute()
        self.assertEqual(s.state['status'], 'manual_recovery_required')
        self.assertNotIn(('ready', True), s.commands)

    def test_forward_only_disk_recovery_respects_start_marker(self):
        s = self.subject
        s.config['policy'].update(dataCompatibility='reviewed-forward-only', reason='Reviewed semantic change')
        s.prepare()
        s.stage('switching', candidateStartAttempted=True)
        recovered = FixtureRelease(s.config, unit_root=s.unit_root)
        recovered.state = json.loads((s.directory / 'deployment.json').read_text())
        recovered.commands = []
        recovered.recover()
        self.assertEqual(recovered.state['status'], 'manual_recovery_required')
        self.assertEqual(recovered.commands, [('systemctl', 'stop', s.service)])

    def test_schema_change_stops_service_and_forbids_automatic_rollback(self):
        s = self.subject
        s.change_schema = True
        with self.assertRaisesRegex(RuntimeError, "contract violated"):
            s.execute()
        self.assertEqual(s.state["status"], "manual_recovery_required")
        self.assertEqual(s.active_release(), "new")
        self.assertNotIn(("ready", True), s.commands)
        self.assertEqual(s.commands[-1], ("systemctl", "stop", "agentbridge"))

    def test_success_preserves_previous_and_recovery_point(self):
        s = self.subject
        s.execute()
        self.assertEqual(s.state["status"], "confirmed")
        self.assertEqual(s.current.resolve(), s.directory)
        self.assertEqual(s.active_release(), "new")
        self.assertIn("recoveryPoint", s.state)
        self.assertEqual((s.directory / "previous/release.env").read_text(), "AGENTBRIDGE_RELEASE_ID=old\n")
        stages = [stage["stage"] for stage in s.state["stages"]]
        self.assertLess(stages.index("recovery_point_created"), stages.index("switching"))

    def test_confirmed_retry_checks_health_without_install_or_restart(self):
        s = self.subject
        s.execute()
        s.commands.clear()
        s.execute()
        self.assertEqual(s.commands, [("chown", "root:agentbridge", str(s.directory)), ("ready", False)])

    def test_ancillary_failure_does_not_rollback_confirmed_release(self):
        # no-migration skips redundant synchronous post-release backup, and a timer failure
        # after confirmation never rolls back the confirmed service.
        s = self.subject
        s.fail_backup_timer = True
        with self.assertRaisesRegex(RuntimeError, "backup timer failure"):
            s.execute()
        self.assertEqual(s.state["status"], "confirmed")
        self.assertEqual(s.active_release(), "new")
        self.assertNotIn(("ready", True), s.commands)
        receipt = json.loads((s.directory / "deployment.json").read_text())
        self.assertEqual(receipt["completion"]["backup_timer"]["status"], "failed")
        self.assertEqual(receipt["completion"]["post_release_backup"]["status"], "skipped")
        recovered = FixtureRelease(s.config, unit_root=s.unit_root)
        recovered.state = receipt
        recovered.commands = []
        recovered.complete()
        self.assertEqual(recovered.commands, [("systemctl", "enable", "--now", "agentbridge-backup.timer")])
        recovered.commands.clear()
        recovered.complete()
        self.assertEqual(recovered.commands, [])

        # reviewed-forward-only still runs and resumes synchronous post-release backup.
        fwd_config = dict(
            s.config,
            releaseId="fwd",
            policy={"compatibleFrom": ["new"], "dataCompatibility": "reviewed-forward-only", "reason": "Forward semantic change"},
        )
        fwd = FixtureRelease(fwd_config, unit_root=s.unit_root)
        fwd.commands = []
        fwd.fail_after_confirmation = True
        with self.assertRaisesRegex(RuntimeError, "ancillary"):
            fwd.execute()
        self.assertEqual(fwd.state["status"], "confirmed")
        fwd_receipt = json.loads((fwd.directory / "deployment.json").read_text())
        self.assertEqual(fwd_receipt["completion"]["post_release_backup"]["status"], "failed")
        fwd_recovered = FixtureRelease(fwd_config, unit_root=s.unit_root)
        fwd_recovered.state = fwd_receipt
        fwd_recovered.commands = []
        fwd_recovered.complete()
        self.assertEqual(fwd_recovered.commands, [("systemctl", "start", "agentbridge-backup.service")])
        fwd_recovered.commands.clear()
        fwd_recovered.complete()
        self.assertEqual(fwd_recovered.commands, [])

    def test_prepare_scopes_compileall_and_uses_wheelhouse_cache(self):
        s = self.subject
        s.execute()
        compile_cmds = [c for c in s.commands if "compileall" in c]
        self.assertEqual(len(compile_cmds), 1)
        self.assertEqual(compile_cmds[0][-1], str(s.directory / "venv/lib/site-packages/agentbridge"))
        install_cmds = [c for c in s.commands if "install" in c]
        self.assertEqual(len(install_cmds), 1)
        self.assertIn("--cache-dir", install_cmds[0])

        # With a local wheelhouse, offline --no-index is tried first and falls back to online --cache-dir on CalledProcessError.
        wheelhouse = s.root / "wheelhouse"
        wheelhouse.mkdir()
        (wheelhouse / "dep-1.0.0-py3-none-any.whl").write_bytes(b"dep")
        cfg = dict(s.config, releaseId="wh", policy={"compatibleFrom": ["new"], "dataCompatibility": "no-migration"})
        wh = FixtureRelease(cfg, unit_root=s.unit_root)
        wh.commands = []
        base_run = wh.run

        def fallback_run(*args, **kwargs):
            str_args = tuple(str(a) for a in args)
            if "install" in str_args and "--no-index" in str_args:
                wh.commands.append(str_args)
                raise subprocess.CalledProcessError(1, str_args)
            return base_run(*args, **kwargs)

        with patch.object(wh, "run", side_effect=fallback_run):
            wh.prepare()
        wh_installs = [c for c in wh.commands if "install" in c]
        self.assertEqual(len(wh_installs), 2)
        self.assertIn("--no-index", wh_installs[0])
        self.assertIn("--find-links", wh_installs[0])
        self.assertIn("--cache-dir", wh_installs[1])
        self.assertIn("--find-links", wh_installs[1])

    def test_prune_old_releases_keeps_protected_and_recent_only(self):
        s = self.subject
        s.execute()
        releases = s.root / "releases"
        # Populate 7 older confirmed, 4 failed, 1 manual_recovery_required, 1 switching, and root/venv.
        (s.root / "venv").mkdir()
        (s.root / "venv/marker").write_text("keep")
        for idx in range(7):
            d = releases / f"conf{idx:02d}"
            d.mkdir()
            r = d / "deployment.json"
            r.write_text(json.dumps({"status": "confirmed"}))
            os.utime(r, (1000 + idx, 1000 + idx))
        for idx in range(4):
            d = releases / f"fail{idx:02d}"
            d.mkdir()
            r = d / "deployment.json"
            r.write_text(json.dumps({"status": "rolled_back" if idx % 2 else "preparation_failed"}))
            os.utime(r, (2000 + idx, 2000 + idx))
        for special, status in (("manual01", "manual_recovery_required"), ("inflight01", "switching")):
            d = releases / special
            d.mkdir()
            (d / "deployment.json").write_text(json.dumps({"status": status}))

        s.prune_old_releases(keep_confirmed=5, keep_failed=2)
        remaining = {p.name for p in releases.iterdir()}
        self.assertTrue({"new", "manual01", "inflight01", "conf02", "conf03", "conf04", "conf05", "conf06", "fail02", "fail03"} <= remaining)
        self.assertFalse(remaining & {"conf00", "conf01", "fail00", "fail01"})
        self.assertTrue((s.root / "venv/marker").is_file())

    def test_completion_rejects_unconfirmed_or_different_current_release(self):
        s = self.subject
        for state in ("checking", "confirmed"):
            s.state["status"] = state
            with self.assertRaisesRegex(RuntimeError, "exact confirmed"):
                s.complete()
        self.assertEqual(s.commands, [])

    def test_interrupted_transaction_is_not_silently_replayed(self):
        s = self.subject
        s.prepare()
        s.stage("switching")
        with self.assertRaisesRegex(RuntimeError, "Unfinished transaction"):
            s.prepare()

    def test_lost_stdout_does_not_change_durable_stage(self):
        s = self.subject
        s.prepare()
        with patch("builtins.print", side_effect=BrokenPipeError("SSH disconnected")):
            s.stage("checking")
        self.assertEqual(json.loads((s.directory / "deployment.json").read_text())["status"], "checking")

    def test_second_release_failure_restores_previous_version_pointer(self):
        first = self.subject
        first.execute()
        config = dict(first.config, releaseId="next", policy={"compatibleFrom": ["new"], "dataCompatibility": "no-migration"})
        second = FixtureRelease(config, unit_root=first.unit_root)
        second.commands = []
        second.fail_health = True
        with self.assertRaisesRegex(RuntimeError, "health failure"):
            second.execute()
        self.assertEqual(second.state["status"], "rolled_back")
        self.assertEqual(second.current.resolve(), first.directory)
        self.assertEqual(second.active_release(), "new")


if __name__ == "__main__":
    unittest.main()
