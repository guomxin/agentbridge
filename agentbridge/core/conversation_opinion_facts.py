"""Evidence for the original trusted approval card only.

Persist no extra copies of the opinion or the source values. Recompute the
display from the card's immutable review and compare its source fingerprints
before exposing it. A manual edit detaches prior generation evidence.
"""

import json
import re
from decimal import Decimal

from . import conversation_opinion_text as text
from . import conversations as conv
from .business_draft_profiles import profile_for_source

_FIELDS = {
    "missed_punch": ("开始时间", "结束时间"),
    "leave": ("开始时间", "结束时间"),
    "business_trip": ("出差开始时间", "出差结束时间"),
    "overtime": ("申请开始时间",),
    "labor_contract_renewal": ("合同期限",),
    "resignation": ("申请离职时间",),
    "work_handover": ("交接日期",),
    "flight_application": ("申请日期",),
    "annual_leave_quota": ("剩余年假（天）",),
    "travel_expense": ("应付金额合计",),
    "business_settlement": ("应付金额合计",),
    "intellectual_property_declaration": ("知识产权类型",),
    "product_initiation": ("申请日期",),
    "research_project": ("填写日期",),
    "config_library": ("申请时间",),
    "efficiency_data": ("日期",),
    "standard_collaboration": ("日期",),
}
STYLES = {"short": "精简", "standard": "标准", "formal": "正式"}
TIMED = {"missed_punch", "leave", "business_trip", "overtime"}
_EXPENSE = {"travel_expense", "business_settlement"}
_CURRENCY = {"元", "人民币", "人民币元", "CNY", "RMB", "¥", "￥"}
_DETAIL = re.compile(r"(?:费用|差旅费)?明细 *([1-9][0-9]{0,2}) *[·、.] *(?:应付)?金额(?:[（(](.+?)[）)])?")
_NUMBER = re.compile(r"[0-9]{1,12}(?:\.[0-9]{1,2})?元?")


class Conflict(ValueError):
    """Only fixed, non-sensitive labels may leave the trusted card."""


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS conversation_opinion_evidence(
          turn TEXT PRIMARY KEY, draft TEXT NOT NULL, previous INTEGER NOT NULL, revision INTEGER NOT NULL,
          draft_hash TEXT NOT NULL, review_id TEXT NOT NULL, fingerprint TEXT NOT NULL,
          options TEXT NOT NULL, sources TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS conversation_opinion_revision ON conversation_opinion_evidence(draft,revision);
    """)


def erase(db, cid):
    db.execute(
        """DELETE FROM conversation_opinion_evidence WHERE turn IN
                  (SELECT id FROM conversation_turns WHERE conversation=?)""",
        (cid,),
    )


def _amount(value):
    if not _NUMBER.fullmatch(value):
        raise Conflict("金额或单位不明确")
    return Decimal(value.removesuffix("元"))


def verify_totals(review, value, *, observation=None):
    total = _amount(value)
    unit = value.endswith("元")
    details = {}
    # Some form versions expose currency only in the original table.
    fields = list(review["fields"])
    for source in review["sections"]:
        if source.get("id") == "original-fields":
            fields.extend(item for item in source.get("fields", []) if item not in fields)
    for field in fields:
        label, raw = field["label"], field["value"]
        if not isinstance(label, str) or not isinstance(raw, str):
            raise Conflict("金额字段缺失")
        raw = raw.strip()
        if label in {"币种", "结算币种", "货币", "单位（金额）", "金额单位", "币种单位"} and raw:
            if raw.upper() not in _CURRENCY:
                raise Conflict("币种或金额单位不一致")
            unit = True
        if match := _DETAIL.fullmatch(label):
            if match[2] and match[2] not in _CURRENCY:
                raise Conflict("费用明细的单位不一致")
            index = int(match[1])
            if index in details:
                raise Conflict("明细行重复")
            unit = unit or bool(match[2]) or raw.endswith("元")
            details[index] = _amount(raw)
        if "稽核差额" in label and raw and _amount(raw) != 0:
            raise Conflict("明细含需核对的稽核差额")
    for section in review["sections"]:
        if section.get("id") not in {"settlement-expenses", "expenses", "expense-details"}:
            continue
        if any(
            re.match(r"^(?:应付)?金额[（(]", column["label"])
            and column["label"] not in ("金额（元）", "应付金额（元）", "金额(元)", "应付金额(元)")
            for column in section.get("columns", [])
        ):
            raise Conflict("费用明细的单位不一致")
        columns = [
            c
            for c in section.get("columns", [])
            if c.get("label")
            in ("金额（元）", "应付金额（元）", "金额(元)", "应付金额(元)", "金额", "应付金额")
        ]
        if not columns:
            continue
        if len(columns) != 1 or not section.get("rows"):
            raise Conflict("缺少完整费用明细")
        column = columns[0]
        unit = unit or "元" in column["label"]
        key = column.get("key", column.get("id"))
        structured = {
            i: _amount(str(row.get("cells", {}).get(key, "")).strip())
            for i, row in enumerate(section["rows"], 1)
        }
        if details and structured != details:
            raise Conflict("费用明细与原表不一致")
        details = structured
    if observation is not None:
        observation.update(unit="元" if unit else "未注明", total=str(total))
        if details and set(details) == set(range(1, len(details) + 1)):
            subtotal = sum(details.values())
            observation.update(amounts=[str(details[n]) for n in sorted(details)],
                               subtotal=str(subtotal), totalMinusSubtotal=str(total - subtotal))
    if details and (set(details) != set(range(1, len(details) + 1)) or sum(details.values()) != total):
        raise Conflict("应付合计与明细不一致")
    return unit, len(details)


def projection(profile, review):
    """Only typed facts from the original review. No editor fields or free text."""
    kind = text._validate(profile, review)
    result = dict(summary=text.summary(profile, review), basis="原核对卡材料快照，未读取附件正文或刷新原单。",
                  scope="只在本次回复中分析或拟建议，未回填、授权或提交。")
    try:
        if kind in _EXPENSE:
            result["expense"] = {}
            verify_totals(review, text._anchor(kind, review), observation=result["expense"])
        basis = evidence(profile, review, dict(style="short", reminder="normal",
                                              keepTime=False, layout="paragraph"))
        result["facts"] = [{k: f[k] for k in ("label", "value", "unit", "rule")}
                           for f in basis["facts"]]
        result["missing"] = basis["missing"]
    except Conflict as exc:
        result["conflict"] = str(exc)
    return result


def _refs(review, labels):
    refs = []
    for label in labels:
        found = []
        for i, section in enumerate(review["sections"]):
            if section.get("id") != "original-fields" and not (
                review["kind"] in {"product_initiation", "research_project", "config_library"}
                and section.get("id") == review["kind"].replace("_", "-") + "-information"
            ):
                continue
            for j, item in enumerate(section.get("fields", [])):
                if item.get("label", "").strip() == label and str(item["value"]).strip():
                    found.append((f"review-section-{i}-field-{j}", item["value"]))
        overview = [
            (f"review-field-{i}", field["value"])
            for i, field in enumerate(review["fields"])
            if field["label"] == label and str(field["value"]).strip()
        ]
        if len({" ".join(value.split()) for _, value in (found + overview)}) > 1:
            # On the leave and trip forms the overview splits a compound row.
            # Accept only the paired, anchored times, never dates found in prose.
            fields = _FIELDS[review["kind"]]
            if (
                review["kind"] not in ("leave", "business_trip")
                or label != fields[0]
                or len(found) != 1
                or len(overview) != 1
            ):
                raise Conflict("原始字段与材料概览不一致")
            start, end = (text._field(review["fields"], name) for name in fields)
            raw = " ".join(found[0][1].split())
            pair = f"{start} {fields[1]} {end}"
            suffix = raw.removeprefix(pair)
            if (
                not raw.startswith(pair)
                or (suffix and not suffix.startswith(" "))
                or re.search(text._TIME, suffix)
            ):
                raise Conflict("原始时段与材料概览不一致")
        if not (found or overview):
            if label == "结束时间" and review["kind"] == "missed_punch":
                continue
            raise Conflict("缺少必要原始字段")
        target, value = (found or overview)[0]
        refs.append({"field": label, "anchor": target, "checksum": conv.digest(label, target, value)})
    return refs


def evidence(profile, review, options):
    kind = text._validate(profile, review)
    try:
        anchor = text._anchor(kind, review)
    except Conflict:
        raise
    except (KeyError, ValueError, TypeError) as exc:
        if kind in TIMED or kind == "labor_contract_renewal":
            raise Conflict("起止时间缺失、顺序有误或原始字段不一致") from exc
        if kind in _EXPENSE:
            raise Conflict("金额或单位缺失、格式不明确") from exc
        raise Conflict("缺少可核实的必要字段") from exc
    if (options["reminder"] == "time" or options["keepTime"]) and kind not in TIMED:
        raise Conflict("当前类型缺少可核实的起止时间")
    label, checks, _ = text._FOCUS[kind]
    unit = "时间" if kind in TIMED else "日期"
    rule = "核对日期和起止顺序"
    missing = []
    labels = list(_FIELDS[kind])
    if kind in _EXPENSE:
        known, count = verify_totals(review, anchor)
        rule = "十进制金额与明细求和" if count else "原单金额"
        unit = "元" if known else "原单未注明"
        if not count:
            missing.append("缺少可逐项相加的费用明细，请另行核对合计。")
        if not known:
            missing.append("原单未注明金额单位，请确认币种及单位。")
        labels.extend(f["label"] for f in review["fields"] if _DETAIL.fullmatch(f["label"]))
    if kind == "annual_leave_quota":
        unit, rule = "天", "保留原单位"
    if kind == "intellectual_property_declaration":
        unit, rule = "类别", "核定类别"
    facts = [{"label": label, "value": anchor, "unit": unit, "rule": rule, "sources": _refs(review, labels)}]
    if kind == "missed_punch" and options["style"] != "short":
        reason = text.reason(review)
        if reason:
            facts.append(
                {
                    "label": "补签原因",
                    "value": reason,
                    "unit": "类别",
                    "rule": "核定类别",
                    "sources": _refs(review, ["补签原因"]),
                }
            )
    if review["attachments"]:
        missing.append("未读取附件正文，附件中的事实与凭证需要本人核对。")
    return {
        "facts": facts,
        "verify": [checks] + (["起止时间、日期和原始记录"] if options["reminder"] == "time" else []),
        "missing": missing,
        "style": STYLES[options["style"]],
        "layout": "分点" if options["layout"] == "points" else "段落",
        "personalized": bool(options.get("usesPreferences")),
    }


def references(basis):
    return [
        {
            "unit": fact["unit"],
            "rule": fact["rule"],
            "sources": fact["sources"],
            "digest": conv.digest(fact["value"]),
        }
        for fact in basis["facts"]
    ]


def save(db, turn, before, draft, draft_hash, review, options, refs):
    db.execute(
        """INSERT INTO conversation_opinion_evidence VALUES (?,?,?,?,?,?,?,?,?)""",
        (
            turn,
            draft["draft_id"],
            before,
            draft["revision"],
            draft_hash,
            review["review_id"],
            review["fingerprint"],
            json.dumps(options),
            json.dumps(refs),
        ),
    )


def project(db, source, draft, review, result):
    from .conversation_opinions import _revision

    if draft["state"] != "editing" or result.get("preview") or not result.get("confirmation"):
        return
    row = db.execute(
        """SELECT * FROM conversation_opinion_evidence WHERE draft=? AND revision=?
                 ORDER BY rowid DESC LIMIT 1""",
        (draft["draft_id"], draft["revision"]),
    ).fetchone()
    if (
        not row
        or row["draft_hash"] != _revision(draft)
        or row["review_id"] != review["review_id"]
        or row["fingerprint"] != review["fingerprint"]
    ):
        return
    try:
        options = json.loads(row["options"])
        basis = evidence(profile_for_source(source), result["ui"]["review"], options)
        if references(basis) != json.loads(row["sources"]):
            return
    except (KeyError, ValueError, TypeError):
        return
    for fact in basis["facts"]:
        for ref in fact["sources"]:
            ref.pop("checksum")
    result["ui"]["opinionBasis"] = {**basis, "fromRevision": row["previous"], "revision": row["revision"]}
