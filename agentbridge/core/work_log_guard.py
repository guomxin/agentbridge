"""Same-day Taihua reservations shared by the two OA work-log entry points.

Use the task owner's ledger, never a host, credential, current conversation or
session id as a uniqueness boundary. A relogin must not hide a lost response.
A matching row is a reason to stop, never authority to open the other task.
"""
from typing import NamedTuple


class Conflict(NamedTuple):
    task_id: str | None
    unknown: bool

    @property
    def message(self):
        if self.unknown:
            return "当天的日志提交结果尚未核实，未重复发起。请核对原任务，不要重复提交。"
        return "当天已有未结束的日志任务，未重复发起。请先在工作台核对原任务。"


def conflict(db, subject, day, *, endpoint=None, exclude=None, unknown_only=False):
    """Check before preflight and again in the transaction reserving a task/card.

    The two creation transactions reserve the day *before* building a plan:
    dailyWorkDate or a fill binding, respectively. Also check older durable
    plans. Only independent, already prepared cards on the same shared
    endpoint can coexist under their own signature checks. An uncertain
    dispatch always takes precedence over any match.
    """
    row = db.execute(
        """SELECT t.task_id,
                  (t.status='outcome_unknown' OR EXISTS (
                     SELECT 1 FROM conversation_resumptions r
                     WHERE r.task_id=t.task_id AND r.state='uncertain')) AS uncertain
           FROM agent_tasks t LEFT JOIN conversation_business_tasks b
                ON b.task_id=t.task_id AND b.subject=t.user_subject AND b.kind='fill'
           WHERE t.user_subject=:subject AND t.task_id IS NOT :exclude
             AND (t.status IN ('active','running','waiting_user','outcome_unknown') OR EXISTS (
                    SELECT 1 FROM conversation_resumptions r
                    WHERE r.task_id=t.task_id AND r.state!='observed'))
             AND (b.log_date=:day OR json_extract(t.summary_json,'$.dailyWorkDate')=:day OR EXISTS (
                    SELECT 1 FROM task_plans p JOIN task_plan_steps s USING(plan_id)
                    WHERE p.parent_task_id=t.task_id AND s.capability_name='taihua.work_log.create.prepare'
                      AND json_extract(s.arguments_json,'$.log_date')=:day))
             AND (uncertain OR (NOT :unknown_only AND
                (:endpoint IS NULL OR t.status!='waiting_user' OR b.endpoint IS NOT :endpoint
                 OR b.log_date IS NOT :day OR EXISTS (
                    SELECT 1 FROM conversation_resumptions r
                    WHERE r.task_id=t.task_id AND r.state!='observed'))))
           ORDER BY uncertain DESC, t.created_at DESC, t.task_id LIMIT 1""",
        dict(subject=subject, day=day, exclude=exclude, unknown_only=unknown_only, endpoint=endpoint),
    ).fetchone()
    if row and row[1]:
        return Conflict(row[0], True)
    # A user can edit the date in a trusted form. Protect the actual written
    # date as well, even before an unknown operation has reached the task.
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='operations'").fetchone():
        lost = db.execute(
            """SELECT 1 FROM write_authorizations a JOIN operations o
                 ON o.operation_id=a.commit_operation_id AND o.user_subject=a.user_subject
               WHERE a.user_subject=? AND a.system_id='taihua' AND a.capability_name='taihua.work_log.create'
                 AND o.status='unknown' AND json_extract(a.plan_json,'$.exact_input.log_date')=? LIMIT 1""",
            (subject, day),
        ).fetchone()
        if lost:
            return Conflict(None, True)
    return Conflict(row[0], False) if row else None


def unknown_day(db, subject, day):
    """A card may outlive another attempt's lost response. Standalone stores
    have no task ledger. Central stores must check inside the write transaction.
    """
    from .conversation_task_scope import _available

    return day and _available(db) and conflict(db, subject, day, unknown_only=True)
