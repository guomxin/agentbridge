"""One opt-in presence check per owner and Shanghai date. No work-log content is stored."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from hashlib import sha256
from hmac import compare_digest
import json
import logging
from uuid import uuid4

from agentbridge.core import service_events, taihua_reminder_read
from agentbridge.core.business_content_identity import principal_binding
from agentbridge.core.business_watches import BusinessWatchError
from agentbridge.core.oa_daily_digest import (
    _scheduled_telegram, enqueue_scheduled_message,
)
from agentbridge.core.oa_digest_settings import (
    _SHANGHAI, _TIME_FORMAT, _next_run, _options_view, _owned_telegram_options, _workspace_account,
)
from agentbridge.core.store_transactions import store_transaction

_LOG = logging.getLogger(__name__)
_DEFAULT_TIME = "17:30"
_PERMISSIONS = {"taihua.work_log.my.read", "taihua.work_log.my.watch"}
_FIELDS = {"enabled", "backgroundAllowed", "time", "workspace", "telegramEndpointId", "expectedVersion"}
_STATUSES = {"recorded", "empty", "incomplete", "session_unavailable", "permission_unavailable", "failed"}
_MAX_AGE = timedelta(minutes=5)


def initialize_reminders(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS taihua_log_reminders (
            user_subject TEXT PRIMARY KEY,
            account_id TEXT NOT NULL,
            version INTEGER NOT NULL CHECK (version > 0),
            consent_at TEXT,
            grant_revision INTEGER,
            authority_hash TEXT,
            send_time TEXT NOT NULL,
            send_workspace INTEGER NOT NULL CHECK (send_workspace IN (0, 1)),
            telegram_endpoint_id TEXT,
            telegram_binding TEXT,
            next_run_at TEXT,
            lease_token TEXT,
            lease_until TEXT,
            CHECK ((telegram_endpoint_id IS NULL) = (telegram_binding IS NULL)),
            CHECK ((lease_token IS NULL) = (lease_until IS NULL)),
            CHECK ((consent_at IS NULL) = (next_run_at IS NULL)),
            CHECK (consent_at IS NULL OR (grant_revision IS NOT NULL AND authority_hash IS NOT NULL
                   AND (send_workspace = 1 OR telegram_endpoint_id IS NOT NULL)))
        );
        CREATE INDEX IF NOT EXISTS idx_taihua_log_reminders_due
            ON taihua_log_reminders(next_run_at, user_subject) WHERE next_run_at IS NOT NULL;
        CREATE TABLE IF NOT EXISTS taihua_log_checks (
            user_subject TEXT NOT NULL,
            local_date TEXT NOT NULL,
            account_id TEXT NOT NULL,
            settings_version INTEGER NOT NULL,
            run_at TEXT NOT NULL,
            checked_at TEXT,
            status TEXT NOT NULL,
            timeline_entry_id TEXT,
            telegram_delivery_id TEXT UNIQUE,
            PRIMARY KEY (user_subject, local_date)
        );
    """)


def _day(now):
    return now.astimezone(_SHANGHAI).date().isoformat()


def _revision(db, subject):
    grant = db.execute("SELECT revision,permissions_json FROM user_business_grants WHERE user_subject=?",
                       (subject,)).fetchone()
    if grant and _PERMISSIONS.issubset(json.loads(grant["permissions_json"])):
        return grant["revision"]
    return None


def _hash(*values):
    return sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()


def _choices(routes):
    # A change of owner, account, bot or pairing must invalidate even an unsaved form.
    return {_hash(endpoint_id, route["_binding_hash"]): route for endpoint_id, route in routes.items()}


def _authority(db, subject, workspace):
    row = db.execute("""SELECT session_id, system_id, authority_generation, expected_principal_ref,
                        downstream_principal_ref FROM sessions
                        WHERE user_subject=? AND system_id='taihua' AND state='active'""", (subject,)).fetchone()
    principal = principal_binding(dict(row)) if row else None
    if principal:
        return _hash(workspace, row["session_id"], row["authority_generation"], principal)
    return None


def _guard(db, setting):
    owner = setting["user_subject"]
    if not setting["consent_at"] or _revision(db, owner) != setting["grant_revision"]:
        return "permission_unavailable"
    try:
        workspace = service_events.publication_endpoint(db, owner, setting["account_id"])
    except PermissionError:
        return "endpoint_unavailable"
    # Pausing Telegram must not turn off an independently authorized web reminder.
    if setting["telegram_endpoint_id"] and not _scheduled_telegram(db, setting, check_pause=not setting["send_workspace"]):
        return "endpoint_unavailable"
    if _authority(db, owner, workspace) != setting["authority_hash"]:
        return "session_unavailable"
    return None


def _binding(setting, day):
    return "taihua-log:" + _hash(setting["user_subject"], setting["account_id"], setting["authority_hash"],
                                 setting["grant_revision"], setting["version"], setting["telegram_binding"], day)


def _validate(body):
    if (not isinstance(body, dict) or set(body) != _FIELDS
            or any(type(body[k]) is not bool for k in ("enabled", "workspace", "backgroundAllowed"))
            or type(body["expectedVersion"]) is not int or body["expectedVersion"] < 0
            or not isinstance(body["time"], str) or not _TIME_FORMAT.fullmatch(body["time"])
            or (body["telegramEndpointId"] is not None and
                (not isinstance(body["telegramEndpointId"], str) or not 1 <= len(body["telegramEndpointId"]) <= 128))):
        raise BusinessWatchError("REMINDER_INVALID", "请提供完整的日志提醒设置和有效的北京时间。")
    if body["enabled"] != body["backgroundAllowed"]:
        raise BusinessWatchError("REMINDER_CONSENT", "开启提醒需单独同意后台核验，关闭将同时撤销授权。")
    if body["enabled"] and not (body["workspace"] or body["telegramEndpointId"]):
        raise BusinessWatchError("REMINDER_CHANNEL", "请至少选择一个收件渠道。")


def _delivery_status(db, run, setting, paused, now):
    if not run or not run["telegram_delivery_id"]:
        return None
    row = db.execute("""SELECT state, attempt_count FROM notification_outbox
                        WHERE user_subject=? AND delivery_id=?""",
                     (run["user_subject"], run["telegram_delivery_id"])).fetchone()
    if not row:
        return "unknown"
    if row["state"] == "acknowledged":
        return "sent"
    stale = (paused or run["settings_version"] != setting["version"] or run["local_date"] != _day(now)
             or now - datetime.fromisoformat(run["checked_at"]) > _MAX_AGE)
    if row["attempt_count"] > 1:
        return "unknown"
    if stale:
        return "unknown" if row["attempt_count"] else "canceled"
    if row["state"] == "failed":
        return "failed"
    return "unknown" if row["attempt_count"] and row["state"] != "delivering" else "pending"


class TaihuaLogReminder:
    def __init__(self, service, clock=None):
        self.service = service
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        with service.tasks._connect() as db:
            initialize_reminders(db)

    def _now(self):
        now = self.clock()
        if now.utcoffset() is None:
            raise ValueError("reminder clock requires a timezone")
        return now.astimezone(timezone.utc)

    def _view(self, db, account):
        subject, aid = account["user_subject"], account["account_id"]
        routes = _choices(_owned_telegram_options(db, subject))
        row = db.execute("SELECT * FROM taihua_log_reminders WHERE user_subject=? AND account_id=?",
                         (subject, aid)).fetchone()
        enabled = bool(row and row["consent_at"])
        paused = _guard(db, row) if enabled else None
        tid = (_hash(row["telegram_endpoint_id"], row["telegram_binding"])
               if row and row["telegram_endpoint_id"] else None)
        run = db.execute("""SELECT * FROM taihua_log_checks WHERE user_subject=? AND account_id=?
                            ORDER BY local_date DESC LIMIT 1""", (subject, aid)).fetchone() if row else None
        checked = db.execute("""SELECT checked_at FROM taihua_log_checks WHERE user_subject=? AND account_id=?
                                AND checked_at IS NOT NULL ORDER BY local_date DESC LIMIT 1""",
                             (subject, aid)).fetchone()
        return {
            "enabled": enabled, "backgroundAllowed": enabled and not paused,
            "time": row["send_time"] if row else _DEFAULT_TIME,
            "workspace": bool(row["send_workspace"]) if row else True,
            "telegramEndpointId": tid,
            "telegramAvailable": tid in routes and routes[tid]["_binding_hash"] == row["telegram_binding"],
            "telegramOptions": _options_view(routes), "version": row["version"] if row else 0,
            "canConfigure": _revision(db, subject) is not None,
            "nextRunAt": row["next_run_at"] if enabled and not paused else None,
            "lastRunAt": run["run_at"] if run else None, "lastCheckedAt": checked[0] if checked else None,
            "lastStatus": paused or (run["status"] if run else None),
            "telegramStatus": _delivery_status(db, run, row, paused, self._now()),
        }

    def get(self, account):
        with self.service.tasks._connect() as db:
            db.execute("BEGIN")
            return self._view(db, _workspace_account(db, account))

    def update(self, account, body):
        _validate(body)
        with store_transaction(self.service.tasks) as db:
            current = _workspace_account(db, account)
            subject, aid = current["user_subject"], current["account_id"]
            row = db.execute("SELECT * FROM taihua_log_reminders WHERE user_subject=?", (subject,)).fetchone()
            if body["expectedVersion"] != (row["version"] if row and row["account_id"] == aid else 0):
                raise BusinessWatchError("REMINDER_VERSION", "日志提醒设置已更新，请刷新后重试。", status=409)
            now = self._now()
            consent = revision = authority = tid = binding = due = None
            send_time, workspace = _DEFAULT_TIME, True
            if body["enabled"]:
                revision = _revision(db, subject)
                if revision is None:
                    raise BusinessWatchError("REMINDER_PERMISSION", "需本人日志查询和后台核验权限。", status=403)
                endpoint = service_events.publication_endpoint(db, subject, aid)
                authority = _authority(db, subject, endpoint)
                if not authority or taihua_reminder_read.check_access(self.service, user_subject=subject) != "ok":
                    raise BusinessWatchError("REMINDER_SESSION", "请先在工作台确认泰华本人会话有效。", status=409)
                tid = body["telegramEndpointId"]
                if tid:
                    route = _choices(_owned_telegram_options(db, subject)).get(tid)
                    if not route:
                        raise BusinessWatchError("REMINDER_TELEGRAM", "请重新选择本人可用的 Telegram 私聊。", status=409)
                    tid, binding = route["endpoint_id"], route["_binding_hash"]
                consent = now.isoformat()
                send_time, workspace = body["time"], body["workspace"]
                done = db.execute("SELECT 1 FROM taihua_log_checks WHERE user_subject=? AND local_date=?",
                                  (subject, _day(now))).fetchone()
                due = _next_run(send_time, now, skip_today=bool(done))
            db.execute("""INSERT INTO taihua_log_reminders
                (user_subject,account_id,version,consent_at,grant_revision,authority_hash,send_time,
                 send_workspace,telegram_endpoint_id,telegram_binding,next_run_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(user_subject) DO UPDATE SET account_id=excluded.account_id,version=excluded.version,
                consent_at=excluded.consent_at,grant_revision=excluded.grant_revision,authority_hash=excluded.authority_hash,
                send_time=excluded.send_time,send_workspace=excluded.send_workspace,
                telegram_endpoint_id=excluded.telegram_endpoint_id,telegram_binding=excluded.telegram_binding,
                next_run_at=excluded.next_run_at,lease_token=NULL,lease_until=NULL""",
                (subject, aid, row["version"]+1 if row else 1, consent, revision, authority,
                 send_time, workspace, tid, binding, due))
            return self._view(db, current)

    def _claim(self):
        now = self._now()
        stamp = now.isoformat()
        with store_transaction(self.service.tasks) as db:
            rows = db.execute("""SELECT * FROM taihua_log_reminders WHERE next_run_at<=?
                                 AND (lease_until IS NULL OR lease_until<=?)
                                 ORDER BY next_run_at,user_subject LIMIT 100""", (stamp, stamp)).fetchall()
            for row in rows:
                subject = row["user_subject"]
                done = db.execute("SELECT 1 FROM taihua_log_checks WHERE user_subject=? AND local_date=?",
                                  (subject, _day(now))).fetchone()
                if done or _day(datetime.fromisoformat(row["next_run_at"])) != _day(now):
                    # Never catch up a missed date, and never run twice on the same day.
                    db.execute("""UPDATE taihua_log_reminders SET next_run_at=?,lease_token=NULL,lease_until=NULL
                                  WHERE user_subject=?""",
                               (_next_run(row["send_time"], now, skip_today=bool(done)), subject))
                    continue
                token = str(uuid4())
                db.execute("UPDATE taihua_log_reminders SET lease_token=?,lease_until=? WHERE user_subject=?",
                           (token, (now + timedelta(seconds=90)).isoformat(), subject))
                return dict(row, lease_token=token), now
        return None

    @staticmethod
    def _current(db, job, now):
        return db.execute("""SELECT * FROM taihua_log_reminders WHERE user_subject=? AND account_id=?
                             AND version=? AND lease_token=? AND lease_until>? AND next_run_at=?""",
                          (job["user_subject"], job["account_id"], job["version"], job["lease_token"],
                           now.isoformat(), job["next_run_at"])).fetchone()

    def _allowed(self, job, start):
        with self.service.tasks._connect() as db:
            db.execute("BEGIN")
            now = self._now()
            return (_day(now) == _day(start) and self._current(db, job, now) is not None
                    and _guard(db, job) is None)

    def _finish(self, job, start, status):
        owner = job["user_subject"]
        with store_transaction(self.service.tasks) as db:
            now = self._now()
            if not self._current(db, job, now):
                return "discarded"
            same_day = _day(now) == _day(start)
            db.execute("""UPDATE taihua_log_reminders SET next_run_at=?,lease_token=NULL,lease_until=NULL
                          WHERE user_subject=?""", (_next_run(job["send_time"], now, skip_today=same_day), owner))
            if not same_day:
                return "discarded"
            status = _guard(db, job) or status
            if status == "empty" and _write_since(db, owner, start):
                status = "incomplete"
            checked = now.isoformat() if status in ("empty", "recorded") else None
            timeline_id = delivery_id = None
            if status == "empty":
                workspace = service_events.publication_endpoint(db, owner, job["account_id"])
                telegram = _scheduled_telegram(db, job)
                when = now.astimezone(_SHANGHAI).strftime("%m 月 %d 日 %H:%M")
                text = (f"泰华本人日志 · 截至北京时间 {when}，未查到今天的日志记录。"
                        "如今天需要填报，可到工作台「任务 → 今日清单」核对。已处理或无需填报可忽略。")
                timeline_id, delivery_id = enqueue_scheduled_message(
                    self.service, db, owner=owner, workspace=workspace, send_workspace=job["send_workspace"],
                    telegram=telegram, binding=_binding(job, _day(now)) if telegram else None,
                    message_key=f"taihua-log:{_day(now)}", text=text, published_at=checked,
                    payload={"taihuaLogReminder": {"localDate": _day(now), "checkedAt": checked}},
                )
                service_events.record(db, self.service, job, kind="log", day=_day(now), published=checked,
                                      text=text, entry=timeline_id, delivery=delivery_id)
                status = "published"
            db.execute("""INSERT INTO taihua_log_checks
                          (user_subject,local_date,account_id,settings_version,run_at,checked_at,status,
                           timeline_entry_id,telegram_delivery_id) VALUES (?,?,?,?,?,?,?,?,?)""",
                       (owner, _day(start), job["account_id"], job["version"], start.isoformat(),
                        checked, status, timeline_id, delivery_id))
            return status

    def _run(self, job, start):
        with self.service.tasks._connect() as db:
            db.execute("BEGIN")
            status = _guard(db, job)
        if not status:
            status = taihua_reminder_read.check_log_today(
                self.service, user_subject=job["user_subject"], now=start,
                still_allowed=lambda: self._allowed(job, start),
            )
            if status not in _STATUSES:
                status = "failed"
        return self._finish(job, start, status)

    def run_due(self, limit=4, should_stop=None):
        if type(limit) is not int or not 1 <= limit <= 20:
            raise ValueError("reminder cycle limit must be 1 through 20")
        stats = {"claimed": 0}
        for _ in range(limit):
            if should_stop and should_stop():
                break
            claim = self._claim()
            if not claim:
                break
            stats["claimed"] += 1
            try:
                status = self._run(*claim)
            except Exception as exc:
                _LOG.warning("Log reminder failed: %s", type(exc).__name__)
                status = self._finish(*claim, "failed")
            stats[status] = stats.get(status, 0) + 1
        return stats

    def can_deliver(self, delivery):
        """Revalidate the exact day's receipt at claim and immediately before dispatch."""
        owner = delivery["user_subject"]
        if delivery["attempt_count"] > 1 or taihua_reminder_read.check_access(self.service, user_subject=owner) != "ok":
            return False
        with self.service.tasks._connect() as db:
            db.execute("BEGIN")
            now = self._now()
            row = db.execute("""SELECT s.*, c.run_at, c.checked_at FROM taihua_log_reminders s
                                JOIN taihua_log_checks c ON c.user_subject=s.user_subject AND c.account_id=s.account_id
                                 AND c.settings_version=s.version AND c.status='published'
                                WHERE s.user_subject=? AND s.telegram_endpoint_id=?
                                 AND c.local_date=? AND c.telegram_delivery_id=?""",
                             (owner, delivery["endpoint_id"], _day(now), delivery["delivery_id"])).fetchone()
            if not row or _guard(db, row) or not _scheduled_telegram(db, row):
                return False
            age = now - datetime.fromisoformat(row["checked_at"])
            return (timedelta(0) <= age <= _MAX_AGE
                    and not _write_since(db, owner, datetime.fromisoformat(row["run_at"]))
                    and compare_digest(delivery["payload"]["targetEndpointBinding"], _binding(row, _day(now))))


def _write_since(db, owner, start):
    # A concurrent commit invalidates the empty snapshot. Do not infer that it succeeded.
    return db.execute("""SELECT 1 FROM operations WHERE user_subject=? AND capability_name='taihua.work_log.create'
                         AND updated_at>=? LIMIT 1""", (owner, start.isoformat())).fetchone() is not None
