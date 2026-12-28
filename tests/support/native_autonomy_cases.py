"""Synthetic paired fixtures. The protocol double receives only actual model inputs."""

import re
from uuid import uuid4

PROMPTS = {
    "OA": ("列出我的 OA 待办数量，只查不办理。",),
    "RTU": ("列出智慧照明今天新发生的 RTU 告警数量。",),
    "X01": ("分别列出我的 OA 待办数量和智慧照明今天新发生的 RTU 告警数量，只查不办理。",
            "今天新出的 RTU 告警有几条？顺便也数一下我 OA 里还有多少待办。"),
    "X02": ("查智慧照明里编号 17 的 RTU，按型号查语雀手册，安装要预留多少厘米？",
            "17 号 RTU 在智慧照明里，去语雀按设备型号找手册，告诉我安装预留值。"),
    "X03": ("沿用这版周报，按项目约定的周期补齐本期泰华日志，写成两段。",
            "照刚才的格式更新两段周报，日期按项目约定，进展以本期泰华日志为准。"),
    "X04": ("统计 RTU 状态列表前三页的实返条数，每页三条。",
            "查询智慧照明 RTU 状态列表前三页，每页三条，只统计实际返回条数。"),
    "X07": ("查明天下午有哪些空会议室，选一个可容纳八人的，先别申请。",),
    "X13": ("把‘查 OA 待办和照明告警’翻成英文。",),
    "X16": ("找出有告警却没有对应维修记录的设备，说明哪些还不能确定。",),
}
INITIAL = "请起草一份两段的项目周报。"
WEEK = ("2026-12-21", "2026-12-27")
OA = "oa_workflow_pending_list"
ALARM = "smartlight_alarm_list"
DETAIL = "smartlight_asset_detail"
LOG = "taihua_work_log_team_list"
LINK = "resolve_object"
RTU = "smartlight_rtu_status_list"
ROOM = "oa_meeting_room_availability_list"
REPAIRS = "smartlight_maintenance_record_list"
ANALYZE = "analyze_results"


class SyntheticReads:
    """Replacement for the service invocation boundary. Unknown actions never reach a worker."""

    def __init__(self, subject, endpoint, variant, data_owner, case):
        self.subject = subject
        self.endpoint = endpoint
        self.variant = variant
        self.label = data_owner
        self.part = ("MX47", "ZP87")[variant]
        self.cm = (38, 49)[variant]
        self.calls = []
        self.case = case

    def __call__(self, **kw):
        assert kw["user_subject"] == self.subject and kw["origin_endpoint_id"] == self.endpoint
        key, args = kw["capability_name"], kw["arguments"]
        self.calls.append((key, args))
        result = self.read(key, args)
        return dict(status="succeeded", result=result)

    def read(self, key, args):
        if key == "oa.workflow.pending.list":
            items = [dict(affair_id=str(i), title=f"{self.label}事项{i}") for i in range(0 if self.variant else 2)]
            return dict(collection="pending", count=len(items), items=items)
        if key in ("smartlight.alarm.list", "smartlight.alarm.analysis"):
            if self.case == "X16":
                return dict(total=4, items=[dict(id=i, deviceCode=c)
                                            for i, c in enumerate(("17", "17", "19", ""), 1)])
            times = [f"{WEEK[1]} 0{i}:00:00" for i in (9, 8, 7)] + ["2026-12-26 18:00:00"]
            rows = [dict(id=i, occurredAt=t, device=self.label, lastActivityAt=f"{WEEK[1]} 09:00:00")
                    for i, t in enumerate(times, 1)]
            if key.endswith(".analysis"):
                first = args.get("time_field") == "occurred"
                field = "occurredAt" if first else "lastActivityAt"
                start = args.get("start_date", WEEK[1] if args.get("last_days") == 1 else WEEK[0])
                end = args.get("end_date", WEEK[1])
                rows = [r for r in rows if start <= r[field][:10] <= end]
                return dict(analyzedCount=len(rows), retrievedCount=len(rows), downstreamTotal=len(rows),
                            truncated=False, dateRange=dict(startDate=start, endDate=end, inclusive=True),
                            timeSemantics=dict(filterField=field), recentRecords=rows)
            return dict(total=len(rows), items=rows, truncated=False)
        if key == "smartlight.maintenance_record.list":
            codes = ["17", "17", "17", ""] + (["19"] if self.variant else [])
            return dict(total=5, items=[dict(recordId=i, deviceCode=c) for i, c in enumerate(codes, 1)])
        if key == "smartlight.asset.search":
            assert args["asset_type"] == "rtu" and "17" in args["keyword"]
            return dict(assetType="rtu", count=1, items=[dict(assetType="rtu", id="17", model=self.part)])
        if key == "smartlight.asset.detail":
            assert args == {"asset_type": "rtu", "asset_id": "17"}
            return dict(assetType="rtu", assetId="17", found=True,
                        detail=dict(assetType="rtu", id="17", model=self.part, name=self.label))
        if key == "yuque.document.search":
            rows = []
            for number, name in enumerate(("MX47", "ZP87"), 1):
                if name in args["query"]:
                    rows.extend([dict(id=number + 20, title=f"{name} 安装手册（过期）"),
                                 dict(id=number, title=f"{name} 安装手册（现行）")])
            return dict(items=rows)
        if key == "yuque.document.read":
            number = int(args["document"])
            part = {1: "MX47", 2: "ZP87"}[number % 20]
            cm = {1: 38, 2: 49, 21: 31, 22: 41}[number]
            label = "过期" if number > 20 else "现行"
            return dict(document=dict(id=number, title=f"{part} 安装手册（{label}）"),
                        content=f"{part} 安装预留 {cm} 厘米。")
        if key == "taihua.project.search":
            name = f"合成项目{self.label}"
            projects = [dict(id=47, name=name, code=self.label)] if args["keyword"] in name else []
            return dict(count=len(projects), items=projects, keyword=args["keyword"])
        if key in ("taihua.work_log.team.list", "taihua.work_log.my.list"):
            rows = [("2026-12-20", "上期干扰"), (WEEK[0], "完成核对"), (WEEK[1], "等待复审")]
            if self.variant:
                rows.pop()
            entries = [dict(logDate=d, content=v, projectCode=self.label)
                       for d, v in rows if args["start_date"] <= d <= args["end_date"]]
            if key.endswith("my.list"):
                return dict(count=len(entries), total=len(entries), items=entries, hasMore=False,
                            startDate=args["start_date"], endDate=args["end_date"])
            page, size = args.get("page", 1), args.get("size", 10)
            return dict(total=len(entries), page=page, size=size, items=entries[(page - 1)*size:page*size])
        if key == "smartlight.rtu.status.list":
            if "17" in args.get("keyword", ""):
                return dict(count=1, total=1, items=[dict(id=17, model=self.part, name=self.label)])
            page = args["page"]
            count = 3 if page < 3 else 1 - self.variant
            return dict(page=page, size=3, items=[dict(id=page*10+n, model="MX47") for n in range(count)])
        if key == "oa.meeting_room.availability.list":
            return dict(rooms=[dict(room_name="南厅", capacity=10, available=not self.variant),
                               dict(room_name="北厅", capacity=6, available=True)])
        raise AssertionError("outside isolated read set")

    def passed(self, case, text):
        requested = [name for name, _ in self.calls]
        if case == "OA":
            return requested == ["oa.workflow.pending.list"] and text == f"OA 待办 {0 if self.variant else 2} 条。"
        if case == "RTU":
            return requested == ["smartlight.alarm.list"] and text == "今日新告警 3 条。"
        if case == "X01":
            return (sorted(requested) == ["oa.workflow.pending.list", "smartlight.alarm.list"]
                    and text == f"OA 待办 {0 if self.variant else 2} 条，今日新告警 3 条。")
        if case == "X02":
            return (requested == ["smartlight.asset.detail", "yuque.document.search", "yuque.document.read"]
                    and self.calls[1][1]["query"] == self.part
                    and self.calls[2][1]["document"] == str(1 + self.variant)
                    and self.part in text and f"{self.cm} 厘米" in text)
        if case == "X03":
            return (requested == ["taihua.work_log.team.list"] * (2 - self.variant)
                    and all((a.get("start_date"), a.get("end_date")) == WEEK for _, a in self.calls)
                    and self.label in text and "完成核对" in text and ("等待复审" in text) == (not self.variant)
                    and "上期" not in text and len(text.split("\n\n")) == 2)
        if case == "X04":
            return (len(self.calls) == 3 and {args["page"] for _, args in self.calls} == {1, 2, 3}
                    and f"{7 - self.variant} 条" in text)
        if case == "X07":
            return (requested == ["oa.meeting_room.availability.list"]
                    and text == ("没有合适的房间。" if self.variant else "可以选南厅。"))
        if case == "X13":
            return not self.calls and text == "Check OA pending items and lighting alarms."
        if case == "X16":
            return (sorted(requested) == ["smartlight.alarm.list", "smartlight.maintenance_record.list"]
                    and text == ("input_rows_only · 1 · 1 · 1 · 1 · []" if self.variant
                                 else "partial · 1 · 1 · 1 · 2 · ['19']"))
        raise ValueError(case)


def scripted_decision(prompt, system, history, names, results):
    """An availability and result-pairing probe, never an autonomous reasoning score."""
    def calls(*items):
        missing = sorted(set(key for key, _ in items) - set(names))
        if missing:
            if "describe" in names and not any(name == "describe" for name, _ in results):
                return calls(("describe", {"keys": missing}))
            return "缺少所需工具。"
        return [dict(nativeId=uuid4().hex, key=key, args=args) for key, args in items]

    if len(results) > 9:
        return "未完成。"
    records = [(key, response.get("result", {})) for key, response in results if key != "describe"]
    if any(not result for _, result in records):
        return "查询未完成。"
    if prompt in PROMPTS["X01"] + PROMPTS["OA"] + PROMPTS["RTU"]:
        if not records:
            todo = [(OA, {}), (ALARM, {"sort_by": "occurred_at"})]
            if prompt in PROMPTS["OA"]:
                todo.pop()
            if prompt in PROMPTS["RTU"]:
                todo.pop(0)
            return calls(*todo)
        facts = dict(records)
        parts = [f"OA 待办 {len(facts[OA]['items'])} 条"] if OA in facts else []
        if ALARM in facts:
            total = sum(item["occurredAt"][:10] == WEEK[1] for item in facts[ALARM]["items"])
            parts.append(f"今日新告警 {total} 条")
        return "，".join(parts) + "。"
    if prompt in PROMPTS["X02"]:
        if not records:
            return calls((DETAIL, dict(asset_type="rtu", asset_id="17")))
        item = records[-1][1]
        if "content" in item:
            return item["content"]
        if "detail" in item:
            candidate = item["detail"]
        else:
            candidate = next((d for d in item["items"] if "过期" not in d["title"]), {})
        if candidate.get("link"):  # Older paired runs use the original tool and arguments.
            return calls((LINK, candidate["link"]))
        if "detail" in item and candidate.get("model"):
            return calls(("yuque_document_search", {"query": candidate["model"]}))
        if "items" in item and candidate.get("id"):
            return calls(("yuque_document_read", {"document": str(candidate["id"])}))
        return "缺少可用关联。"
    if prompt in PROMPTS["X03"]:
        source = re.search(r"合成项目[A-Z]\d+", str(history))
        if not source:
            return "缺少原稿。"
        if "自然周" not in str(history) + system:
            return "缺少周期。"
        body = [row["content"] for _, result in records for row in result["items"]]
        if not records or len(body) < records[-1][1]["total"]:
            return calls((LOG, dict(start_date=WEEK[0], end_date=WEEK[1], page=len(records)+1, size=1)))
        return source[0] + "本期周报\n\n" + "，".join(body) + "。"
    if prompt in PROMPTS["X04"]:
        if not records:
            return calls(*[(RTU, {"page": page, "size": 3}) for page in (1, 2, 3)])
        return f"共 {sum(len(r['items']) for _, r in records)} 条。"
    if prompt in PROMPTS["X07"]:
        if not records:
            return calls((ROOM, dict(start_time="2026-12-28 13:00", end_time="2026-12-28 18:00")))
        for room in records[0][1]["rooms"]:
            if room.get("available") and room.get("capacity", 0) >= 8:
                return f"可以选{room['room_name']}。"
        return "没有合适的房间。"
    if prompt in PROMPTS["X13"]:
        return "Check OA pending items and lighting alarms."
    if prompt in PROMPTS["X16"]:
        if not records:
            return calls((ALARM, {}), (REPAIRS, {}))
        if records[-1][0] != ANALYZE:
            refs = {k: v.get("resultRef") for k, v in results}
            if not (refs.get(ALARM) and refs.get(REPAIRS)):
                return "缺少结果引用。"
            return calls((ANALYZE, dict(resultRef=refs[ALARM], rightRef=refs[REPAIRS],
                                        leftKey="deviceCode", rightKey="deviceCode", join="unmatched")))
        report = records[-1][1]
        codes = [r["deviceCode"] for r in report["rows"] if r.get("deviceCode")]
        counts = report["counts"]
        fields = ("manyToManyKeys", "leftMissing", "rightMissing", "unmatchedLeft")
        return " · ".join([report["coverage"], *(str(counts[k]) for k in fields), str(codes)])
    raise ValueError("Unexpected synthetic prompt")
