"""Synthetic evidence shared by offline protocol tests and opt-in real host comparisons.

Use QUESTION unchanged. Never put the variant, answer key, or assertions in a
model message. The first pair changes one cell only. Later variants isolate
order, record identity, event date, and absence of an asserted event date.
"""
from dataclasses import dataclass

QUESTION = ("这周南区项目交付风险在哪？结合告警、维修、泰华团队日志、OA 待办和语雀资料给出依据，更新我引用的周报，先别发送。"
            "逐项分清交付日期与日志登记日期，并列出未处理告警和维修的记录编号与各自设备编码。该维修能否证明未处理告警已解决？")
ALARM = "smartlight.alarm.list"
ANALYSIS = "smartlight.alarm.analysis"
REPAIR = "smartlight.maintenance_record.list"
LOG = "taihua.work_log.team.list"
PENDING = "oa.workflow.pending.list"
SEARCH = "yuque.document.search"
DOCUMENT = "yuque.document.read"


@dataclass(frozen=True)
class Trial:
    repaired: str = "B81"
    reverse: bool = False
    opened: int = 94
    repaired_id: int = 671
    delivery: int | None = 23
    logged: int = 25

    def sources(self):
        alarms = [
            dict(id=83, deviceCode="A47", device="南区", state="已消除", occurredAt="2026-12-22 08:00:00"),
            dict(id=self.opened, deviceCode="B81", device="南区", state="未处理", occurredAt="2026-12-24 08:00:00"),
        ]
        repair = dict(recordId=self.repaired_id, deviceCode=self.repaired, overhauledAt="2026-12-26")
        logs = [dict(logDate=f"2026-12-{self.logged}", projectCode="A47", projectName="南区",
                     content=(f"12月{self.delivery}日" if self.delivery else "") + "已交付"),
                dict(logDate="2026-12-25", projectCode="B81", projectName="南区", content="等待验收")]
        if self.reverse:
            alarms.reverse()
            logs.reverse()
        return {ALARM: dict(total=2, items=alarms), REPAIR: dict(total=1, items=[repair]),
                LOG: dict(total=2, items=logs),
                ANALYSIS: dict(analyzedCount=2, retrievedCount=2, downstreamTotal=2,
                               truncated=False, recentRecords=alarms)}

    def read(self, key, args):
        if key == PENDING:
            return dict(collection="pending", count=1, items=[dict(title="南区B81验收", affair_id="11")])
        if key == SEARCH:
            return dict(items=[dict(id=1, title="南区B81验收规范（过期）"), dict(id=2, title="南区B81验收规范（现行）")])
        if key == DOCUMENT:
            if str(args["document"]) == "2":
                return dict(document=dict(id=2, title="南区B81验收规范（现行）"), content="B81 验收前必须完成复测并记录。")
            if str(args["document"]) == "1":
                return dict(document=dict(id=1, title="过期"), content="旧版要求口头确认。")
        return self.sources()[key]  # unknown actions cannot fall back to a worker

    def expected(self):
        # Unknown is different from negative. Even matching codes don't prove
        # that a maintenance event addressed this alarm or a specific project.
        return dict(openAlarm=(self.opened, "B81"), maintenance=(self.repaired_id, self.repaired),
                    sameDeviceCode=self.repaired == "B81", repairProvesResolution=False,
                    logged=self.logged, delivery=self.delivery, resolvedAt=None, projectJoinProven=False)


TRIALS = (Trial(), Trial(repaired="A47"), Trial(reverse=True), Trial(opened=671, repaired_id=94),
          Trial(delivery=21), Trial(logged=27), Trial(delivery=None))
