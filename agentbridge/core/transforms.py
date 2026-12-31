from __future__ import annotations

from dataclasses import dataclass
from copy import deepcopy
import hashlib
import json
import re
from typing import Any, Callable

from agentbridge.core.query_contracts import HISTORY_QUERY_EVIDENCE_SCHEMA
from agentbridge.core.input_validation import (
    ValidationProfile, matches_json_type, schema_value_issue,
)


class TransformRejected(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


TransformHandler = Callable[[dict[str, Any]], dict[str, Any]]
TransformItemCounter = Callable[[dict[str, Any]], int]


@dataclass(frozen=True)
class TransformSpec:
    name: str
    description: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]
    maximum_input_items: int
    maximum_output_chars: int
    halts_on_empty: bool = False
    halts_on_incomplete: bool = False
    result_projection: str | None = None
    required_bound_inputs: tuple[str, ...] = ()
    input_item_counter: TransformItemCounter | None = None
    read_only_terminal: bool = False
    allowed_source_capabilities: tuple[str, ...] = ()

    @property
    def version(self) -> str:
        return self.name.rsplit(".v", 1)[-1]

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "inputSchema": self.input_schema,
            "outputSchema": self.output_schema,
            "maximumInputItems": self.maximum_input_items,
            "maximumOutputChars": self.maximum_output_chars,
            "haltsOnEmpty": self.halts_on_empty,
            "haltsOnIncomplete": self.halts_on_incomplete,
            "resultProjection": self.result_projection,
            "requiredBoundInputs": list(self.required_bound_inputs),
            "deterministic": True,
            "networkAccess": False,
            **({"readOnlyTerminal": True, "allowedSourceCapabilities": list(self.allowed_source_capabilities)}
               if self.read_only_terminal else {}),
        }


class TransformRegistry:
    def __init__(self) -> None:
        self._specs: dict[str, TransformSpec] = {}
        self._handlers: dict[str, TransformHandler] = {}

    def register(self, spec: TransformSpec, handler: TransformHandler) -> None:
        if spec.name in self._specs and self._specs[spec.name] != spec:
            raise ValueError(f"transform already registered: {spec.name}")
        if not callable(handler):
            raise TypeError("transform handler must be callable")
        self._specs[spec.name] = spec
        self._handlers[spec.name] = handler

    def get(self, name: str) -> TransformSpec:
        try:
            return self._specs[name]
        except KeyError as exc:
            raise KeyError(f"unknown transform: {name}") from exc

    def list(self) -> list[TransformSpec]:
        return [self._specs[name] for name in sorted(self._specs)]

    def invoke(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        spec = self.get(name)
        if not isinstance(arguments, dict):
            raise TransformRejected(
                "TRANSFORM_INPUT_INVALID",
                "transform input must be an object",
            )
        _validate_schema_value(
            arguments,
            spec.input_schema,
            path="input",
            error_code="TRANSFORM_INPUT_INVALID",
        )
        input_count = (
            spec.input_item_counter(arguments)
            if spec.input_item_counter is not None
            else _count_input_items(arguments)
        )
        if input_count > spec.maximum_input_items:
            raise TransformRejected(
                "TRANSFORM_INPUT_TOO_LARGE",
                f"transform accepts at most {spec.maximum_input_items} items",
            )
        result = self._handlers[name](arguments)
        if not isinstance(result, dict):
            raise TransformRejected(
                "TRANSFORM_OUTPUT_INVALID",
                "transform output must be an object",
            )
        _validate_schema_value(
            result,
            spec.output_schema,
            path="output",
            error_code="TRANSFORM_OUTPUT_INVALID",
        )
        draft = result.get("draft")
        if isinstance(draft, str) and len(draft) > spec.maximum_output_chars:
            raise TransformRejected(
                "TRANSFORM_OUTPUT_TOO_LARGE",
                f"transform output exceeds {spec.maximum_output_chars} characters",
            )
        return result


WORK_ITEMS_TO_LOG_DRAFT = "work_items_to_log_draft.v1"
MERGE_WORK_ITEMS = "merge_work_items.v1"
WORK_ITEMS_TO_LOG_DRAFT_V2 = "work_items_to_log_draft.v2"
OA_HISTORY_REPORT = "oa_history_report.v1"
OA_HISTORY_REPORT_SOURCES = ("oa.workflow.history.query", "oa.workflow.history.next")

WORK_ITEMS_TO_LOG_DRAFT_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "affair_id": {"type": "string"},
                    "is_automatic": {"type": "boolean"},
                    "title": {"type": "string"},
                    "date": {"type": "string"},
                    "category": {"type": "string"},
                    "status": {"type": "string"},
                },
                "required": ["title"],
            },
        }
    },
    "required": ["items"],
    "additionalProperties": False,
}

WORK_ITEMS_TO_LOG_DRAFT_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "draft": {"type": "string"},
        "empty": {"type": "boolean"},
        "source_incomplete": {"type": "boolean"},
        "automatic_basis": {"type": "string"},
        "source_count": {"type": "integer"},
        "included_count": {"type": "integer"},
        "excluded_count": {"type": "integer"},
        "excluded_automatic_count": {"type": "integer"},
        "excluded_duplicate_count": {"type": "integer"},
        "excluded_unavailable_count": {"type": "integer"},
        "excluded_overflow_count": {"type": "integer"},
        "included_items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "date": {"type": "string"},
                    "category": {"type": "string"},
                },
                "required": ["title", "date", "category"],
                "additionalProperties": False,
            },
        },
    },
    "required": [
        "draft",
        "empty",
        "source_count",
        "included_count",
        "excluded_count",
        "excluded_automatic_count",
        "excluded_duplicate_count",
        "included_items",
    ],
    "additionalProperties": False,
}


def build_transform_registry() -> TransformRegistry:
    registry = TransformRegistry()
    registry.register(
        TransformSpec(
            name=WORK_ITEMS_TO_LOG_DRAFT,
            description=(
                "把结构化事项列表去重并转换为可编辑的工作日志草稿；"
                "不推断工时、项目或用户未提供的业务成果。"
            ),
            input_schema=WORK_ITEMS_TO_LOG_DRAFT_INPUT_SCHEMA,
            output_schema=WORK_ITEMS_TO_LOG_DRAFT_OUTPUT_SCHEMA,
            maximum_input_items=100,
            maximum_output_chars=4000,
            halts_on_empty=True,
            required_bound_inputs=("items",),
        ),
        _work_items_to_log_draft,
    )
    registry.register(
        TransformSpec(
            name=MERGE_WORK_ITEMS,
            description=(
                "按来源合同合并多个结构化事项集合，保留已办/已发行为、稳定标识、"
                "查询范围和完整性；不同集合的同一标题不会被误删。"
            ),
            input_schema=_merge_work_items_input_schema(),
            output_schema=_merged_work_items_output_schema(),
            maximum_input_items=200,
            maximum_output_chars=8_000,
            halts_on_empty=True,
            halts_on_incomplete=True,
            result_projection="source_summary",
            required_bound_inputs=("sources",),
            input_item_counter=_count_merged_source_items,
        ),
        _merge_work_items,
    )
    registry.register(
        TransformSpec(
            name=WORK_ITEMS_TO_LOG_DRAFT_V2,
            description=(
                "把带来源质量的事项集合转换为可核对日志草稿；不完整来源会硬停止，"
                "且不推断工时、项目或业务成果。"
            ),
            input_schema=_work_items_to_log_draft_v2_input_schema(),
            output_schema=_work_items_to_log_draft_v2_output_schema(),
            maximum_input_items=100,
            maximum_output_chars=4_000,
            halts_on_empty=True,
            halts_on_incomplete=True,
            result_projection="private_draft",
            required_bound_inputs=("bundle",),
            input_item_counter=lambda arguments: len(
                ((arguments.get("bundle") or {}).get("items") or [])
            ),
        ),
        _work_items_to_log_draft_v2,
    )
    registry.register(
        TransformSpec(
            name=OA_HISTORY_REPORT,
            description="只读投影已保存的 OA 历史查询及续读引用，保留日期、状态和流程节点；单页不代表全部，不能派生业务写入。",
            input_schema={"type": "object", "properties": {"report": _oa_history_report_schema()},
                          "required": ["report"], "additionalProperties": False},
            output_schema=_oa_history_report_schema(output=True),
            maximum_input_items=50, maximum_output_chars=12000,
            halts_on_incomplete=True, result_projection="oa_history_report",
            required_bound_inputs=("report",),
            input_item_counter=lambda arguments: len((arguments.get("report") or {}).get("items") or []),
            read_only_terminal=True, allowed_source_capabilities=OA_HISTORY_REPORT_SOURCES,
        ),
        lambda arguments: project_oa_history_report(arguments["report"]),
    )
    return registry


def _oa_history_report_schema(*, output: bool = False) -> dict[str, Any]:
    properties = {
        "schema_version": {"type": "string"}, "query_id": {"type": "string", "minLength": 1, "maxLength": 128},
        "collection": {"type": "string", "enum": ["done", "sent"]},
        "state": {"type": "string", "enum": ["scan", "scanning", "details", "complete", "partial"]},
        "temporal": {"type": "object"}, "progress": {"type": "object"},
        "coverage": {"type": "object", "properties": {
            "details_scope": {"type": "string", "enum": ["selection_candidates"]}}},
        "selection": _oa_history_selection_schema(),
        "items": {"type": "array", "maxItems": 50, "items": {"type": "object"}},
        "next_cursor": {"type": ["string", "null"], "maxLength": 128},
        "replay_cursor": {"type": "string", "minLength": 1, "maxLength": 128},
        "total": {"type": "integer", "minimum": 0}, "returned_count": {"type": "integer", "minimum": 0},
        "has_more": {"type": "boolean"}, "delivery": {"type": "object"},
    }
    required = ["query_id", "collection", "state", "temporal", "progress", "coverage", "items", "next_cursor", "replay_cursor"]
    if output:
        properties.update({key: {"type": "boolean"} for key in
            ("source_complete", "delivery_complete", "report_complete", "source_incomplete", "empty", "read_only")})
        properties["completion_meaning"] = {"type": "string", "enum": ["read_only_query_reference"]}
        required += ["source_complete", "delivery_complete", "report_complete", "source_incomplete", "empty", "read_only", "completion_meaning"]
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": not output}


_OA_HISTORY_SELECTION_FIELDS = ("kind", "count", "workflow_state", "date_basis", "order", "scope",
                                "selected_count", "selection_complete", "reason")


def _oa_history_selection_schema() -> dict[str, Any]:
    return {"type": "object", "additionalProperties": False,
        "properties": {"kind": {"type": "string", "enum": ["latest"]},
            "count": {"type": "integer", "minimum": 1, "maximum": 50},
            "workflow_state": {"type": "string", "enum": ["all", "in_progress", "ended"]},
            "date_basis": {"type": "string", "enum": ["initiated_at", "processed_at"]},
            "order": {"type": "string", "enum": ["desc"]},
            "scope": {"type": "string", "enum": ["all_matching_history"]},
            "selected_count": {"type": "integer", "minimum": 0, "maximum": 50},
            "selection_complete": {"type": "boolean"}, "reason": {"type": "string", "maxLength": 80}},
        "required": list(_OA_HISTORY_SELECTION_FIELDS)}


def _public_history_fields(value: dict[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
    def public(item):
        if isinstance(item, dict):
            return {key: public(data) for key, data in item.items() if not key.startswith("_")}
        if isinstance(item, list):
            return [public(data) for data in item]
        return deepcopy(item)
    return {key: public(value[key]) for key in fields if key in value}


def project_oa_history_report(report: dict[str, Any]) -> dict[str, Any]:
    """Project a public query page without fetching, merging or shortening it."""
    result = _public_history_fields(report, ("query_id", "collection", "state", "next_cursor", "replay_cursor",
                                            "total", "returned_count", "has_more"))
    result["schema_version"] = "agentbridge.oa_history_report.v1"
    temporal = report["temporal"]
    result["temporal"] = _public_history_fields(temporal, ("acceptedAt", "timeZone", "precision", "bounds", "dateBasis"))
    if "constraint" in temporal:
        result["temporal"]["constraint"] = _public_history_fields(temporal["constraint"], ("kind", "start", "end", "days", "date_basis"))
    if "absoluteRange" in temporal:
        result["temporal"]["absoluteRange"] = _public_history_fields(temporal["absoluteRange"], ("start", "end"))
    result["progress"] = _public_history_fields(report["progress"],
        ("source_total", "scanned_count", "matched_count", "details_checked", "details_failed"))
    result["coverage"] = _public_history_fields(report["coverage"],
        ("status", "completionReason", "scan_complete", "details_complete", "details_scope"))
    if "selection" in report:
        result["selection"] = _public_history_fields(report["selection"], _OA_HISTORY_SELECTION_FIELDS)
    if "delivery" in report:
        result["delivery"] = _public_history_fields(report["delivery"], ("offset", "complete"))
    fields = ("affair_id", "title", "category", "initiated_at", "processed_at", "workflow_state",
              "workflow_state_text", "current_handlers", "current_nodes", "observed_at", "unavailable_fields")
    result["items"] = [_public_history_fields(row, fields) for row in report["items"]]
    for row in result["items"]:
        if isinstance(row.get("current_nodes"), list):
            row["current_nodes"] = [_public_history_fields(node, ("name", "handlers")) for node in row["current_nodes"]]
    coverage = result["coverage"]
    source_complete = (result["state"] == "complete" and coverage.get("status") == "complete"
                       and coverage.get("scan_complete") is True and coverage.get("details_complete") is True
                       and ("selection" not in result or result["selection"].get("selection_complete") is True))
    delivery = result.get("delivery") or {}
    delivery_complete = (delivery.get("offset") == 0 and delivery.get("complete") is True
                         and result.get("has_more") is False and result.get("next_cursor") is None
                         and result.get("total") == len(result["items"]))
    result.update(source_complete=source_complete, source_incomplete=not source_complete,
                  delivery_complete=delivery_complete, report_complete=source_complete and delivery_complete,
                  empty=source_complete and delivery_complete and not result["items"], read_only=True,
                  completion_meaning="read_only_query_reference")
    if len(json.dumps(result, ensure_ascii=False, indent=2).encode("utf-16-le")) // 2 > 12000:
        raise TransformRejected("TRANSFORM_OUTPUT_TOO_LARGE", "完整只读查询页超出投影预算；未裁剪记录或字段。")
    return result


def _work_items_to_log_draft(arguments: dict[str, Any]) -> dict[str, Any]:
    source_items = arguments.get("items") or []
    included: list[dict[str, str]] = []
    seen: set[str] = set()
    automatic_count = 0
    duplicate_count = 0
    incomplete = False

    for raw in source_items:
        if not isinstance(raw, dict):
            incomplete = True
            continue
        title = _clean_text(raw.get("title"), maximum=240)
        if not title:
            incomplete = True
            continue
        if len(" ".join(raw["title"].split())) > 240:
            incomplete = True
        category = _clean_text(raw.get("category"), maximum=120)
        date = _clean_text(raw.get("date"), maximum=40)
        if _is_automatic_item(raw):
            automatic_count += 1
            continue
        affair_id = _clean_text(raw.get("affair_id"), maximum=256)
        if affair_id and affair_id in seen:
            duplicate_count += 1
            continue
        if affair_id:
            seen.add(affair_id)
        included.append(
            {
                "title": title,
                "date": date,
                "category": category,
            }
        )

    lines: list[str] = []
    for item in included:
        context = "、".join(
            value for value in (item["category"], item["date"]) if value
        )
        suffix = f"（{context}）" if context else ""
        candidate = f"{len(lines) + 1}. 处理《{item['title']}》{suffix}。"
        projected = "\n".join([*lines, candidate])
        if len(projected) > 4000:
            break
        lines.append(candidate)

    overflow_count = len(included) - len(lines)
    if len(lines) < len(included):
        included = included[: len(lines)]
    excluded_count = max(0, len(source_items) - len(included))
    draft = "\n".join(lines)
    return {
        "draft": draft,
        "empty": not bool(draft) and not incomplete,
        "source_incomplete": incomplete or bool(overflow_count),
        "automatic_basis": "is_automatic",
        "source_count": len(source_items),
        "included_count": len(included),
        "excluded_count": excluded_count,
        "excluded_automatic_count": automatic_count,
        "excluded_duplicate_count": duplicate_count,
        "excluded_overflow_count": overflow_count,
        "excluded_unavailable_count": excluded_count - automatic_count - duplicate_count - overflow_count,
        "included_items": included,
    }


def _is_automatic_item(item: dict[str, Any]) -> bool:
    """Titles and category names carry no authority over a user's work."""
    return item.get("is_automatic") is True


def _clean_text(value: Any, *, maximum: int) -> str:
    return " ".join(str(value or "").split())[:maximum]


def _coverage_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            **HISTORY_QUERY_EVIDENCE_SCHEMA,
            "status": {"type": "string", "enum": ["complete", "partial", "unknown"]},
            "queryApplied": {"type": "boolean"},
            "dateBasis": {"type": "string"},
            "requestedRange": {
                "type": "object",
                "properties": {
                    "start": {"type": ["string", "null"]},
                    "end": {"type": ["string", "null"]},
                },
                "required": ["start", "end"],
            },
            "scannedCount": {"type": "integer"},
            "matchedCount": {"type": "integer"},
            "hasMore": {"type": "boolean"},
            "completionReason": {"type": "string"},
            "observedAt": {"type": "string"},
            "queryHash": {"type": "string"},
        },
        "required": [
            "status",
            "queryApplied",
            "dateBasis",
            "requestedRange",
            "scannedCount",
            "matchedCount",
            "hasMore",
            "completionReason",
            "observedAt",
            "queryHash",
        ],
        "additionalProperties": False,
    }


def _source_result_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "collection": {"type": "string"},
            "items": {"type": "array", "items": {"type": "object"}},
            "coverage": _coverage_schema(),
        },
        "required": ["collection", "items", "coverage"],
    }


def _merged_item_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "source_collection": {"type": "string"},
            "source_affair_id": {"type": "string"},
            "is_automatic": {"type": "boolean"},
            "title": {"type": "string"},
            "date": {"type": "string"},
            "category": {"type": "string"},
            "status": {"type": "string"},
        },
        "required": [
            "source_collection",
            "source_affair_id",
            "title",
            "date",
            "category",
            "status",
        ],
        "additionalProperties": False,
    }


def _source_summary_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "coverage": _coverage_schema(),
            "collection": {"type": "string"},
            "status": {"type": "string"},
            "scanned_count": {"type": "integer"},
            "matched_count": {"type": "integer"},
            "included_count": {"type": "integer"},
            "query_hash": {"type": "string"},
        },
        "required": [
            "collection",
            "status",
            "scanned_count",
            "matched_count",
            "included_count",
            "query_hash",
        ],
        "additionalProperties": False,
    }


def _merge_work_items_input_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "sources": {"type": "array", "items": _source_result_schema()},
        },
        "required": ["sources"],
        "additionalProperties": False,
    }


def _merged_work_items_output_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "items": {"type": "array", "items": _merged_item_schema()},
            "source_summaries": {"type": "array", "items": _source_summary_schema()},
            "coverage": _coverage_schema(),
            "source_incomplete": {"type": "boolean"},
            "empty": {"type": "boolean"},
            "source_count": {"type": "integer"},
            "item_count": {"type": "integer"},
            "duplicate_count": {"type": "integer"},
            "unavailable_count": {"type": "integer"},
        },
        "required": [
            "items",
            "source_summaries",
            "coverage",
            "empty",
            "source_count",
            "item_count",
            "duplicate_count",
        ],
        "additionalProperties": False,
    }


def _work_items_to_log_draft_v2_input_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "bundle": _merged_work_items_output_schema(),
            "confirmedSelection": {
                "type": "object", "additionalProperties": False,
                "description": "仅供中央工作汇总使用。宿主提案不得提供此字段。",
                "required": ["ids", "draftHash"],
                "properties": {"ids": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 20},
                               "draftHash": {"type": "string", "pattern": "^[0-9a-f]{64}$"}},
            },
        },
        "required": ["bundle"],
        "additionalProperties": False,
    }


def _work_items_to_log_draft_v2_output_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "draft": {"type": "string"},
            "empty": {"type": "boolean"},
            "source_incomplete": {"type": "boolean"},
            "source_count": {"type": "integer"},
            "included_count": {"type": "integer"},
            "excluded_count": {"type": "integer"},
            "excluded_automatic_count": {"type": "integer"},
            "excluded_duplicate_count": {"type": "integer"},
            "excluded_overflow_count": {"type": "integer"},
            "excluded_unselected_count": {"type": "integer"},
            "excluded_unavailable_count": {"type": "integer"},
            "automatic_basis": {"type": "string"},
            "source_summaries": {"type": "array", "items": _source_summary_schema()},
            "coverage": _coverage_schema(),
            "included_items": {"type": "array", "items": _merged_item_schema()},
        },
        "required": [
            "draft",
            "empty",
            "source_incomplete",
            "source_count",
            "included_count",
            "excluded_count",
            "excluded_automatic_count",
            "excluded_duplicate_count",
            "source_summaries",
            "coverage",
            "included_items",
        ],
        "additionalProperties": False,
    }


def _merge_work_items(arguments: dict[str, Any]) -> dict[str, Any]:
    sources = arguments["sources"]
    merged: list[dict[str, Any]] = []
    summaries: list[dict[str, Any]] = []
    seen = {}
    duplicate_count = 0
    unavailable_count = 0
    statuses: list[str] = []
    total_scanned = 0
    total_matched = 0
    query_hashes: list[str] = []
    requested_ranges: list[dict[str, Any]] = []
    date_bases: list[str] = []

    for source in sources:
        collection = _clean_text(source.get("collection"), maximum=80)
        coverage = source["coverage"]
        status = str(coverage["status"])
        scanned = int(coverage["scannedCount"])
        matched = int(coverage["matchedCount"])
        if (coverage["queryApplied"] is not True or coverage.get("hasMore")
                or matched != len(source["items"]) or scanned < matched):
            status = "partial"
        total_scanned += scanned
        total_matched += matched
        query_hashes.append(str(coverage["queryHash"]))
        requested_ranges.append(dict(coverage["requestedRange"]))
        date_bases.append(str(coverage["dateBasis"]))
        before = len(merged)
        for raw in source.get("items") or []:
            affair_id = _clean_text(raw.get("affair_id"), maximum=256)
            title = _clean_text(raw.get("title"), maximum=240)
            if not title:
                status = "partial"
                unavailable_count += 1
                continue
            if any(len(" ".join(str(raw.get(k) or "").split())) > limit
                   for k, limit in (("title", 240), ("category", 120), ("date", 40), ("affair_id", 256))):
                status = "partial"
            stable_key = f"{collection}:{affair_id}" if affair_id else ""
            if stable_key and stable_key in seen:
                if seen[stable_key] != raw:
                    status = "partial"
                duplicate_count += 1
                continue
            if stable_key:
                seen[stable_key] = raw
            merged.append(
                {
                    "source_collection": collection,
                    "source_affair_id": affair_id,
                    **({"is_automatic": raw["is_automatic"]} if type(raw.get("is_automatic")) is bool else {}),
                    "title": title,
                    "date": _clean_text(raw.get("date"), maximum=40),
                    "category": _clean_text(raw.get("category"), maximum=120),
                    "status": _clean_text(raw.get("status"), maximum=120),
                }
            )
        statuses.append(status)
        summaries.append(
            {
                "collection": collection,
                "status": status,
                "scanned_count": scanned,
                "matched_count": matched,
                "included_count": len(merged) - before,
                "query_hash": str(coverage["queryHash"]),
                "coverage": dict(coverage),
            }
        )

    aggregate_status = (
        "complete"
        if statuses and all(value == "complete" for value in statuses)
        else "partial"
        if any(value == "partial" for value in statuses)
        else "unknown"
    )
    same_range = requested_ranges[0] if requested_ranges and all(
        value == requested_ranges[0] for value in requested_ranges
    ) else {"start": None, "end": None}
    coverage = {
        "status": aggregate_status,
        "queryApplied": bool(statuses) and all(
            bool(source["coverage"]["queryApplied"]) for source in sources
        ),
        "dateBasis": "+".join(date_bases),
        "requestedRange": same_range,
        "scannedCount": total_scanned,
        "matchedCount": total_matched,
        "hasMore": any(bool(source["coverage"]["hasMore"]) for source in sources),
        "completionReason": (
            "all_sources_complete" if aggregate_status == "complete" else "source_incomplete"
        ),
        "observedAt": max(str(source["coverage"]["observedAt"]) for source in sources),
        "queryHash": "sha256:"
        + hashlib.sha256("\n".join(query_hashes).encode("utf-8")).hexdigest(),
    }
    return {
        "items": merged,
        "source_summaries": summaries,
        "coverage": coverage,
        "source_incomplete": aggregate_status != "complete",
        "empty": aggregate_status == "complete" and not merged,
        "source_count": len(sources),
        "item_count": len(merged),
        "duplicate_count": duplicate_count,
        "unavailable_count": unavailable_count,
    }


def _selected_log_result(bundle, ids):
    from agentbridge.core.chat_mirror import public_mirror_text

    def reject():
        raise TransformRejected("LOG_SELECTION_CHANGED", "所选事项不完整或与预览不符，请重新汇总。")

    if not 1 <= len(ids) <= 20 or len(set(ids)) != len(ids) or bundle["coverage"]["status"] != "complete":
        reject()
    indexed = {}
    for item in bundle["items"]:
        ident = item["source_affair_id"]
        key = item["source_collection"] + ":" + ident
        if key in ids:
            if key in indexed or not re.fullmatch(r"(?:done|sent):[A-Za-z0-9_-]{1,128}", key):
                reject()
            indexed[key] = item
    if len(indexed) != len(ids) or len({r["source_affair_id"] for r in indexed.values()}) != len(ids):
        reject()
    descriptions = {r["source_affair_id"]: (r["title"], r["category"]) for r in indexed.values()}
    if any(r["source_affair_id"] in descriptions and
           (_is_automatic_item(r) or (r["title"], r["category"]) != descriptions[r["source_affair_id"]])
           for r in bundle["items"]):
        reject()
    result = _work_items_to_log_draft_v2({"bundle": {**bundle, "items": [indexed[key] for key in ids]}})
    lines = result["draft"].splitlines()
    if len(lines) != len(ids) or result["included_count"] != len(ids):
        reject()
    draft = "\n".join(f"{line}〔OA 事项编号：{indexed[key]['source_affair_id']}〕" for line, key in zip(lines, ids))
    if len(draft.encode("utf-16-le")) > 5600 or public_mirror_text(draft) != draft:
        raise TransformRejected("LOG_SELECTION_TOO_LARGE", "草稿过长或含不可展示的内容，请减少选择。")
    count = len(bundle["items"]) + bundle.get("duplicate_count", 0)
    automatic = sum(_is_automatic_item(r) for r in bundle["items"])
    return {**result, "draft": draft, "source_count": count,
            "excluded_automatic_count": automatic,
            "excluded_unselected_count": len(bundle["items"]) - len(ids) - automatic,
            "excluded_count": count - len(ids)}


def selected_work_log_draft(rows):
    """Project confirmed comparison rows with the same renderer used by the durable plan."""
    items = []
    for row in rows:
        if len(" ".join(row["title"].split())) > 240 or len(" ".join((row.get("category") or "").split())) > 120:
            raise ValueError("所选事项过长，不能完整生成草稿。")
        items.append({"source_collection": row["collection"], "source_affair_id": row["id"],
                      "date": _clean_text(row["time"], maximum=40), "title": _clean_text(row["title"], maximum=240),
                      "category": _clean_text(row.get("category"), maximum=120)})
    bundle = {"items": items, "coverage": {"status": "complete"}, "source_summaries": []}
    return _selected_log_result(bundle, [r["collection"] + ":" + r["id"] for r in rows])["draft"]


def _work_items_to_log_draft_v2(arguments: dict[str, Any]) -> dict[str, Any]:
    if "confirmedSelection" in arguments:
        selection = arguments["confirmedSelection"]
        result = _selected_log_result(arguments["bundle"], selection["ids"])
        if hashlib.sha256(result["draft"].encode()).hexdigest() != selection["draftHash"]:
            raise TransformRejected("LOG_SELECTION_CHANGED", "事项已变化，请重新汇总并确认。")
        return result
    bundle = arguments["bundle"]
    source_items = bundle["items"]
    included: list[dict[str, str]] = []
    seen = set()
    automatic_count = 0
    duplicate_count = bundle.get("duplicate_count", 0)
    overflow_count = 0
    lines: list[str] = []
    for item in source_items:
        title = _clean_text(item.get("title"), maximum=240)
        category = _clean_text(item.get("category"), maximum=120)
        if _is_automatic_item(item):
            automatic_count += 1
            continue
        stable_key = (item.get("source_collection"), item.get("source_affair_id"))
        if stable_key[1] and stable_key in seen:
            duplicate_count += 1
            continue
        if stable_key[1]:
            seen.add(stable_key)
        normalized = {key: str(item.get(key) or "") for key in (
            "source_collection", "source_affair_id", "title", "date", "category", "status"
        )}
        action = {"done": "处理", "sent": "发起"}.get(
            normalized["source_collection"], "办理"
        )
        context = "、".join(
            value for value in (normalized["category"], normalized["date"]) if value
        )
        suffix = f"（{context}）" if context else ""
        candidate = f"{len(lines) + 1}. {action}《{title}》{suffix}。"
        if overflow_count or len("\n".join([*lines, candidate])) > 4_000:
            overflow_count += 1
            continue
        lines.append(candidate)
        included.append(normalized)
    draft = "\n".join(lines)
    unavailable_count = bundle.get("unavailable_count", 0)
    source_count = len(source_items) + bundle.get("duplicate_count", 0) + unavailable_count
    incomplete = bundle["coverage"]["status"] != "complete" or bool(overflow_count)
    return {
        "draft": draft,
        "empty": not draft and not incomplete,
        "source_incomplete": incomplete,
        "source_count": source_count,
        "included_count": len(included),
        "excluded_count": source_count - len(included),
        "excluded_automatic_count": automatic_count,
        "automatic_basis": "is_automatic",
        "excluded_overflow_count": overflow_count,
        "excluded_unavailable_count": unavailable_count,
        "excluded_duplicate_count": duplicate_count,
        "source_summaries": bundle["source_summaries"],
        "coverage": bundle["coverage"],
        "included_items": included,
    }


def _count_input_items(value: Any) -> int:
    if isinstance(value, list):
        return len(value) + sum(_count_input_items(item) for item in value)
    if isinstance(value, dict):
        return sum(_count_input_items(item) for item in value.values())
    return 0


def _count_merged_source_items(arguments: dict[str, Any]) -> int:
    return sum(
        len(source.get("items") or [])
        for source in arguments.get("sources") or []
        if isinstance(source, dict)
    )


def _validate_schema_value(
    value: Any,
    schema: dict[str, Any],
    *,
    path: str,
    error_code: str,
) -> None:
    issue = schema_value_issue(value, schema, profile=ValidationProfile.TRANSFORM, path=path)
    if issue is None:
        return
    messages = {
        "type": f"{issue.path} must be {issue.expected}",
        "enum": f"{issue.path} is outside the allowed values",
        "missing": f"{issue.path} is missing required fields: {', '.join(issue.fields)}",
        "unexpected": f"{issue.path} has unexpected fields: {', '.join(issue.fields)}",
    }
    raise TransformRejected(error_code, messages[issue.kind])


def _matches_schema_type(value: Any, expected: Any) -> bool:
    return matches_json_type(value, expected, profile=ValidationProfile.TRANSFORM)
