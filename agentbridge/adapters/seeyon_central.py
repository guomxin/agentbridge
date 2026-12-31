from __future__ import annotations

import hashlib
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime
from html import unescape
from html.parser import HTMLParser
import json
import logging
import re
import time
from collections.abc import Callable
from copy import deepcopy
from urllib.parse import parse_qs, urlencode, urljoin, urlparse

from agentbridge.adapters.seeyon_history_query import read_filtered_history
from agentbridge.adapters.seeyon_read_transport import (
    OaPageRequired, fallback_to_page, rejected_payload, use_direct_reads,
)
from agentbridge.adapters.timing import stage, timed
from agentbridge.browser.navigation import is_navigation_race
from agentbridge.browser.read_budget import (
    ReadBudgetExceeded, check_read_deadline, remaining_seconds, remaining_ms,
)
from agentbridge.adapters.seeyon_pending_batch import (
    PENDING_BATCH_PREPARE_CAPABILITY, PENDING_BATCH_INPUT_SCHEMA, _supports_pending_category,
)
from agentbridge.core.query_contracts import HISTORY_QUERY_EVIDENCE_SCHEMA, oa_history_query_contract

from agentbridge.adapters.base import (
    AdapterAuthenticationRejected,
    AdapterLoginContractMismatch,
    AdapterLoginRequired,
    AdapterSessionCheckUnavailable,
    AdapterUnsupportedAuthMethod,
)

from agentbridge.adapters.seeyon_business_trip import (
    BUSINESS_TRIP_PREPARE_CAPABILITY,
    BUSINESS_TRIP_PREPARE_INPUT_SCHEMA,
    BUSINESS_TRIP_SAVE_CAPABILITY,
    BUSINESS_TRIP_SAVE_INPUT_SCHEMA,
)
from agentbridge.adapters.seeyon_addressbook import (
    ADDRESSBOOK_CAPABILITIES,
    ADDRESSBOOK_DEPARTMENT_MEMBERS_CAPABILITY,
    ADDRESSBOOK_EXPORT_CAPABILITY,
    ADDRESSBOOK_GROUP_LIST_CAPABILITY,
    ADDRESSBOOK_GROUP_MEMBERS_CAPABILITY,
    ADDRESSBOOK_INPUT_SCHEMAS,
    ADDRESSBOOK_ORGANIZATION_TREE_CAPABILITY,
    ADDRESSBOOK_PERSON_GET_CAPABILITY,
    ADDRESSBOOK_PERSON_SEARCH_CAPABILITY,
    ADDRESSBOOK_PRIVATE_CONTACT_GET_CAPABILITY,
    ADDRESSBOOK_PRIVATE_CONTACT_SEARCH_CAPABILITY,
    invoke_addressbook_capability,
)
from agentbridge.adapters.seeyon_business_trip_submit import (
    BUSINESS_TRIP_SUBMIT_CAPABILITY,
    BUSINESS_TRIP_SUBMIT_INPUT_SCHEMA,
    BUSINESS_TRIP_SUBMIT_PREPARE_CAPABILITY,
    BUSINESS_TRIP_SUBMIT_PREPARE_INPUT_SCHEMA,
)
from agentbridge.adapters.seeyon_leave import (
    LEAVE_PREPARE_CAPABILITY,
    LEAVE_PREPARE_INPUT_SCHEMA,
    LEAVE_SAVE_CAPABILITY,
    LEAVE_SAVE_INPUT_SCHEMA,
)
from agentbridge.adapters.seeyon_leave_submit import (
    LEAVE_SUBMIT_CAPABILITY,
    LEAVE_SUBMIT_INPUT_SCHEMA,
    LEAVE_SUBMIT_PREPARE_CAPABILITY,
    LEAVE_SUBMIT_PREPARE_INPUT_SCHEMA,
)
from agentbridge.adapters.seeyon_meeting import (
    MEETING_CREATE_CAPABILITY,
    MEETING_CREATE_INPUT_SCHEMA,
    MEETING_CREATE_WORKFLOW,
    MEETING_PREPARE_CAPABILITY,
    MEETING_PREPARE_INPUT_SCHEMA,
    _normalize_meeting_card_seed,
)
from agentbridge.adapters.seeyon_meeting_room import (
    MEETING_ROOM_AVAILABILITY_CAPABILITY,
    MEETING_ROOM_CAPABILITIES,
    MEETING_ROOM_INPUT_SCHEMAS,
    MEETING_ROOM_MY_APPLICATIONS_CAPABILITY,
    invoke_meeting_room_capability,
)
from agentbridge.adapters.seeyon_meeting_room_application import (
    MEETING_ROOM_APPLICATION_CANCEL_CAPABILITY,
    MEETING_ROOM_APPLICATION_CANCEL_INPUT_SCHEMA,
    MEETING_ROOM_APPLICATION_CANCEL_PREPARE_CAPABILITY,
    MEETING_ROOM_APPLICATION_CANCEL_PREPARE_INPUT_SCHEMA,
    MEETING_ROOM_APPLICATION_CANCEL_WORKFLOW,
    MEETING_ROOM_APPLICATION_CREATE_CAPABILITY,
    MEETING_ROOM_APPLICATION_CREATE_INPUT_SCHEMA,
    MEETING_ROOM_APPLICATION_CREATE_WORKFLOW,
    MEETING_ROOM_APPLICATION_PREPARE_CAPABILITY,
    MEETING_ROOM_APPLICATION_PREPARE_INPUT_SCHEMA,
    _normalize_application_card_seed,
)
from agentbridge.adapters.seeyon_missed_punch import (
    MISSED_PUNCH_APPROVAL_BATCH_PREPARE_CAPABILITY,
    MISSED_PUNCH_APPROVAL_BATCH_PREPARE_INPUT_SCHEMA,
    MISSED_PUNCH_APPROVAL_PREPARE_CAPABILITY,
    MISSED_PUNCH_APPROVAL_PREPARE_INPUT_SCHEMA,
    MISSED_PUNCH_APPROVE_CAPABILITY,
    MISSED_PUNCH_APPROVE_INPUT_SCHEMA,
    MISSED_PUNCH_PREPARE_CAPABILITY,
    MISSED_PUNCH_PREPARE_INPUT_SCHEMA,
    MISSED_PUNCH_SAVE_CAPABILITY,
    MISSED_PUNCH_SAVE_INPUT_SCHEMA,
)
from agentbridge.adapters.seeyon_pending_actions import (
    EFFICIENCY_DATA_APPROVAL_PREPARE_CAPABILITY,
    EFFICIENCY_DATA_APPROVE_CAPABILITY,
    PENDING_ACTION_CAPABILITY_DEFINITIONS,
    PENDING_ACTION_COMMIT_INPUT_SCHEMA,
    PENDING_ACTION_PREPARE_INPUT_SCHEMA,
    STANDARD_COLLABORATION_APPROVAL_PREPARE_CAPABILITY,
    STANDARD_COLLABORATION_APPROVE_CAPABILITY,
    TRAVEL_EXPENSE_APPROVAL_PREPARE_CAPABILITY,
    TRAVEL_EXPENSE_APPROVE_CAPABILITY,
    WEEKLY_REPORT_ACKNOWLEDGEMENT_PREPARE_CAPABILITY,
    WEEKLY_REPORT_ACKNOWLEDGE_CAPABILITY,
)
from agentbridge.adapters.seeyon_workflow_revoke import (
    WORKFLOW_REVOKE_CAPABILITY,
    WORKFLOW_REVOKE_INPUT_SCHEMA,
    WORKFLOW_REVOKE_PREPARE_CAPABILITY,
    WORKFLOW_REVOKE_PREPARE_INPUT_SCHEMA,
    _load_collection_rows,
)
from agentbridge.adapters.seeyon_system import SEEYON_OA_URL
from agentbridge.adapters.seeyon_documents import (
    DOCUMENT_CERTIFICATE_SEARCH_CAPABILITY,
    DOCUMENT_CERTIFICATE_SEARCH_INPUT_SCHEMA,
    fetch_certificate_document as fetch_oa_certificate_document,
    fetch_certificate_documents as fetch_oa_certificate_documents,
    search_certificate_documents,
)
from agentbridge.adapters.seeyon_home import (
    TEMPLATE_CENTER_API_URL,
    parse_oa_detail,
    parse_pending_projection,
    parse_template_center_response,
)
from agentbridge.adapters.seeyon_meeting_reply import MEETING_REPLY_WORKFLOW
from agentbridge.core.capability import CapabilityRegistry, CapabilitySpec
from agentbridge.adapters.seeyon_write_workflows import oa_write_capability_specs_by_name


_LOGGER = logging.getLogger("uvicorn.error")


class SeeyonLoginRequired(AdapterLoginRequired):
    def __init__(self, message: str, *, probe_status: int = 0) -> None:
        super().__init__(message)
        self.probe_status = probe_status


class SeeyonAuthenticationRejected(AdapterAuthenticationRejected):
    pass


class SeeyonLoginContractMismatch(AdapterLoginContractMismatch):
    pass


class SeeyonUnsupportedAuthMethod(AdapterUnsupportedAuthMethod):
    pass


class SeeyonReadContractMismatch(RuntimeError):
    pass


class SeeyonSessionCheckUnavailable(AdapterSessionCheckUnavailable):
    pass


class _UnconfirmedLogin(SeeyonSessionCheckUnavailable):
    """A protected read returned 401, but the home page was inconclusive."""


_AUTHENTICATION_FIELDS = [
    {
        "name": "username",
        "label": "OA 账号",
        "input_type": "text",
        "autocomplete": "username",
        "required": True,
    },
    {
        "name": "password",
        "label": "密码",
        "input_type": "password",
        "autocomplete": "current-password",
        "required": True,
    },
]

_REDIRECT_STATUSES = {301, 302, 303, 307, 308}

_USERNAME_SELECTORS = (
    '#login_username',
    '#loginName',
    '#username',
    '#userName',
    'input[name="login_username"]',
    'input[name="loginName"]',
    'input[name="username"]',
    'input[name="userName"]',
    'input[autocomplete="username"]',
    'input[type="text"]',
    'input:not([type])',
)

_PASSWORD_SELECTORS = (
    '#login_password1',
    '#login_password',
    '#password',
    '#pwd',
    'input[name="login_password1"]',
    'input[name="login_password"]',
    'input[name="password"]',
    'input[name="pwd"]',
    'input[type="password"]',
)

_SUBMIT_SELECTORS = (
    '#login_button',
    '#loginBtn',
    '#login',
    'button[type="submit"]',
    'input[type="submit"]',
    'button:has-text("登录")',
    'a:has-text("登录")',
)

_UNSUPPORTED_AUTH_SELECTORS = (
    'input[name*="captcha" i]',
    'input[id*="captcha" i]',
    'input[name*="verifyCode" i]',
    'input[id*="verifyCode" i]',
    'input[placeholder*="验证码"]',
)

_LOGIN_ERROR_SELECTORS = (
    '#login_error',
    '#phone_error',
)

# Eligible reads start with an isolated request context. Mixed reads can still
# promote to an authenticated page for details or an unsupported layout.
OA_REQUEST_ONLY_READS = frozenset({
    "oa.template.list",
    MEETING_ROOM_AVAILABILITY_CAPABILITY,
    MEETING_ROOM_MY_APPLICATIONS_CAPABILITY,
    "oa.workflow.done.list", "oa.workflow.sent.list",
    "oa.workflow.history.query", "oa.workflow.history.next",
    "oa.workflow.detail.get", "oa.workflow.opinions.list",
    "oa.workflow.pending.list", "oa.workflow.tracked.list",
    DOCUMENT_CERTIFICATE_SEARCH_CAPABILITY,
    *ADDRESSBOOK_CAPABILITIES,
})

# Request-first preparation still promotes to the original profile for
# material checks, CAP4 controls and the revoke eligibility dialog.
OA_REQUEST_FIRST_PREPARATIONS = frozenset({
    BUSINESS_TRIP_PREPARE_CAPABILITY, BUSINESS_TRIP_SUBMIT_PREPARE_CAPABILITY,
    LEAVE_PREPARE_CAPABILITY, LEAVE_SUBMIT_PREPARE_CAPABILITY,
    MISSED_PUNCH_PREPARE_CAPABILITY, WORKFLOW_REVOKE_PREPARE_CAPABILITY,
    MEETING_PREPARE_CAPABILITY, MEETING_ROOM_APPLICATION_PREPARE_CAPABILITY,
    MEETING_ROOM_APPLICATION_CANCEL_PREPARE_CAPABILITY, "oa.meeting.reply.prepare",
    MISSED_PUNCH_APPROVAL_PREPARE_CAPABILITY, MISSED_PUNCH_APPROVAL_BATCH_PREPARE_CAPABILITY,
    PENDING_BATCH_PREPARE_CAPABILITY,
    *(definition["prepare_capability"] for definition in PENDING_ACTION_CAPABILITY_DEFINITIONS),
})

# Separate from replayable reads. Meeting operations have fixed request
# contracts. The other entries still run their original page actions.
OA_REQUEST_FIRST_COMMITS = frozenset({
    MEETING_CREATE_CAPABILITY, "oa.meeting.reply",
    MEETING_ROOM_APPLICATION_CREATE_CAPABILITY, MEETING_ROOM_APPLICATION_CANCEL_CAPABILITY,
    BUSINESS_TRIP_SAVE_CAPABILITY, BUSINESS_TRIP_SUBMIT_CAPABILITY,
    LEAVE_SAVE_CAPABILITY, LEAVE_SUBMIT_CAPABILITY,
    MISSED_PUNCH_SAVE_CAPABILITY, WORKFLOW_REVOKE_CAPABILITY,
    MISSED_PUNCH_APPROVE_CAPABILITY,
    *(definition["commit_capability"] for definition in PENDING_ACTION_CAPABILITY_DEFINITIONS),
})

# Fail invalid time ranges before allocating a worker. The card builders
# independently enforce the same input contract for standalone callers.
OA_CARD_SEED_VALIDATORS = {
    MEETING_PREPARE_CAPABILITY: _normalize_meeting_card_seed,
    MEETING_ROOM_APPLICATION_PREPARE_CAPABILITY: _normalize_application_card_seed,
}

_WORKFLOW_LIST_CAPABILITIES = {
    "oa.workflow.pending.list": "pending",
    "oa.workflow.sent.list": "sent",
    "oa.workflow.done.list": "done",
    "oa.workflow.tracked.list": "tracked",
}

_WORKFLOW_COLLECTIONS = frozenset(_WORKFLOW_LIST_CAPABILITIES.values())
_INTERNAL_WORKFLOW_COLLECTIONS = _WORKFLOW_COLLECTIONS

_WORKFLOW_COLLECTION_DESCRIPTIONS = {
    "pending": "List workflows waiting for the current OA user in the Pending page.",
    "sent": (
        "查询当前用户已发事项，日期范围按发起时间在 OA 服务端筛选，并自动读取筛选结果的分页。"
        "start_date/end_date 为上海时区包含边界的日期，可只传一端。keyword 在筛选结果中匹配公开字段。"
        "完整汇总使用 limit=1000 并检查 coverage.status；数量截断、分页异常或预算不足均为 partial，不能用于后续写入。"
        "不传日期时只返回已加载页，不代表全部历史。"
    ),
    "done": (
        "查询当前用户已办事项，日期范围按本人处理时间（不是流程发起时间）在 OA 服务端筛选，"
        "并自动读取筛选结果的分页。start_date/end_date 为上海时区包含边界的日期，可只传一端。"
        "keyword 在筛选结果中匹配公开字段。完整汇总使用 limit=1000 并检查 coverage.status；"
        "数量截断、分页异常或预算不足均为 partial，不能用于后续写入。不传日期时只返回已加载页。"
    ),
    "tracked": "List workflows followed by the current OA user in the Tracked page.",
}

_HISTORY_PAGE_CONTRACTS = {
    "sent": {
        "method": "listSent",
        "grid_id": "listSent",
        "manager_method": "getSentList",
        "open_from": "listSent",
        "date_fields": [
            {"abbr": "startDate", "basis": "initiated_at"},
            {"abbr": "createDate", "basis": "initiated_at"},
            {"abbr": "dealDate", "basis": "fallback_display_date"},
        ],
    },
    "done": {
        "method": "listDone",
        "grid_id": "listDone",
        "manager_method": "getDoneList",
        "open_from": "listDone",
        "date_fields": [
            {"abbr": "dealTime", "basis": "processed_at"},
            {"abbr": "dealDate", "basis": "processed_at"},
            {"abbr": "completeTime", "basis": "processed_at"},
            {"abbr": "startDate", "basis": "fallback_display_date"},
            {"abbr": "createDate", "basis": "fallback_display_date"},
        ],
    },
}

_HISTORY_GRID_EXTRACT_SCRIPT = r"""
({gridId, dateFields}) => {
  const clean = (value) => String(value ?? "").replace(/\s+/g, " ").trim();
  const host = document.getElementById(gridId);
  const gridObject = window.grid || null;
  const cellValue = (row, abbr) => {
    const cell = row.querySelector(`td[abbr="${abbr}"]`);
    if (!cell) return "";
    const titled = cell.querySelector("[title]");
    return clean((titled && titled.getAttribute("title")) || cell.textContent);
  };
  const items = [];
  for (const row of Array.from(host ? host.querySelectorAll("tr") : [])) {
    const title = cellValue(row, "subject");
    if (!title) continue;
    const action = Array.from(row.querySelectorAll("[onclick]"))
      .map((node) => node.getAttribute("onclick") || "")
      .find((value) => value.includes("showFlowChartAJax(")) || "";
    const affairMatch = action.match(/showFlowChartAJax\(\s*["']?(-?\d+)/);
    if (!affairMatch) continue;
    const trackText = cellValue(row, "isTrack");
    let date = "";
    let dateBasis = "unknown";
    for (const field of (dateFields || [])) {
      const candidate = cellValue(row, field.abbr);
      if (candidate) {
        date = candidate;
        dateBasis = field.basis;
        break;
      }
    }
    items.push({
      affair_id: affairMatch[1],
      title,
      status: cellValue(row, "currentNodesInfo") || cellValue(row, "state"),
      date,
      date_basis: dateBasis,
      category: cellValue(row, "category"),
      sender: cellValue(row, "startMemberName") || cellValue(row, "senderName"),
      is_track: /^(?:是|yes|true|1)$/i.test(trackText),
      raw_text: clean(row.textContent).slice(0, 800),
    });
  }
  const total = Number(gridObject && gridObject.p && gridObject.p.total);
  const page = Number(gridObject && gridObject.p && gridObject.p.page);
  return {
    total: Number.isFinite(total) ? total : items.length,
    page: Number.isFinite(page) ? page : 1,
    items,
  };
}
"""

_TRACKED_GRID_EXTRACT_SCRIPT = r"""
({gridId}) => {
  const clean = (value) => String(value ?? "").replace(/\s+/g, " ").trim();
  const host = document.getElementById(gridId);
  const gridObject = window.grid || null;
  const cellValue = (row, abbr) => {
    const cell = row.querySelector(`td[abbr="${abbr}"]`);
    if (!cell) return "";
    const titled = cell.querySelector("[title]");
    return clean((titled && titled.getAttribute("title")) || cell.textContent);
  };
  const items = [];
  for (const row of Array.from(host ? host.querySelectorAll("tr") : [])) {
    const title = cellValue(row, "subject");
    const checkbox = row.querySelector('input[name="workitemId"]');
    const affairId = clean((checkbox && checkbox.value) || String(row.id || "").replace(/^row/, ""));
    if (!title || !affairId || !/^-?\d+$/.test(affairId)) continue;
    const sourceAction = Array.from(row.querySelectorAll("[onclick]"))
      .map((node) => node.getAttribute("onclick") || "")
      .find((value) => value.includes("linkToTrack(")) || "";
    const sourceMatch = sourceAction.match(/linkToTrack\(\s*["']([^"']+)/);
    items.push({
      affair_id: affairId,
      title,
      status: cellValue(row, "currentNodesInfo"),
      date: cellValue(row, "createDate"),
      category: cellValue(row, "categoryLabel"),
      open_from: sourceMatch ? sourceMatch[1] : "listSent",
      raw_text: clean(row.textContent).slice(0, 800),
    });
  }
  const total = Number(gridObject && gridObject.p && gridObject.p.total);
  const page = Number(gridObject && gridObject.p && gridObject.p.page);
  return {
    total: Number.isFinite(total) ? total : items.length,
    page: Number.isFinite(page) ? page : 1,
    items,
  };
}
"""

_TRACKED_ID_EXTRACT_SCRIPT = r"""
({gridId}) => {
  const host = document.getElementById(gridId);
  const gridObject = window.grid || null;
  const affairIds = [];
  for (const checkbox of Array.from(
    host ? host.querySelectorAll('input[name="workitemId"]') : []
  )) {
    const affairId = String(checkbox.value || "").trim();
    if (/^-?\d+$/.test(affairId) && !affairIds.includes(affairId)) {
      affairIds.push(affairId);
    }
  }
  const total = Number(gridObject && gridObject.p && gridObject.p.total);
  const page = Number(gridObject && gridObject.p && gridObject.p.page);
  return {
    total: Number.isFinite(total) ? total : affairIds.length,
    page: Number.isFinite(page) ? page : 1,
    affair_ids: affairIds,
  };
}
"""
_WORKFLOW_LIST_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "keyword": {"type": "string"},
        "limit": {"type": "integer"},
        "start_date": {"type": "string"},
        "end_date": {"type": "string"},
    },
    "additionalProperties": False,
}

_WORKFLOW_LIST_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "schema_version": {"type": "string"},
        "collection": {"type": "string"},
        "source": {"type": "string"},
        "source_count": {"type": "integer"},
        "date_filtered_count": {"type": "integer"},
        "unparsed_date_count": {"type": "integer"},
        "matched_count": {"type": "integer"},
        "count": {"type": "integer"},
        "total": {"type": ["integer", "null"]},
        "page": {"type": ["integer", "null"]},
        "coverage": {
            "type": "object",
            "properties": {
                **HISTORY_QUERY_EVIDENCE_SCHEMA,
                "status": {"type": "string"},
                "queryApplied": {"type": "boolean"},
                "dateBasis": {"type": "string"},
                "requestedRange": {
                    "type": "object",
                    "properties": {
                        "start": {"type": ["string", "null"]},
                        "end": {"type": ["string", "null"]},
                    },
                    "required": ["start", "end"],
                    "additionalProperties": False,
                },
                "scannedCount": {"type": "integer"},
                "matchedCount": {"type": "integer"},
                "hasMore": {"type": "boolean"},
                "completionReason": {"type": "string"},
                "observedAt": {"type": "string"},
                "queryHash": {"type": "string"},
            },
            "required": [
                "status", "queryApplied", "dateBasis", "requestedRange",
                "scannedCount", "matchedCount", "hasMore", "completionReason",
                "observedAt", "queryHash"
            ],
            "additionalProperties": False,
        },
        "filters": {
            "type": "object",
            "properties": {
                "keyword": {"type": ["string", "null"]},
                "start_date": {"type": ["string", "null"]},
                "end_date": {"type": ["string", "null"]},
                "limit": {"type": "integer"},
            },
            "required": ["keyword", "start_date", "end_date", "limit"],
            "additionalProperties": False,
        },
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "affair_id": {"type": "string"},
                    "title": {"type": "string"},
                    "status": {"type": "string"},
                    "date": {"type": "string"},
                    "category": {"type": "string"},
                    "sender": {"type": "string"},
                    "read": {"type": "boolean"},
                    "is_automatic": {"type": "boolean"},
                },
                "required": [
                    "affair_id",
                    "title",
                    "date",
                    "category",
                ],
                "additionalProperties": False,
            },
        },
        "transport": {"type": "string"},
    },
    "required": [
        "schema_version",
        "collection",
        "source",
        "source_count",
        "date_filtered_count",
        "unparsed_date_count",
        "matched_count",
        "count",
        "total",
        "page",
        "coverage",
        "filters",
        "items",
        "transport",
    ],
    "additionalProperties": False,
}

_WORKFLOW_DETAIL_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "collection": {"type": "string"},
        "affair_id": {"type": "string"},
        "text_limit": {"type": "integer"},
        "text_offset": {"type": "integer"},
        "expected_text_revision": {"type": "string"},
    },
    "required": ["collection", "affair_id"],
    "additionalProperties": False,
}


def _workflow_list_input_schema(collection: str) -> dict:
    schema = deepcopy(_WORKFLOW_LIST_INPUT_SCHEMA)
    if collection in {"done", "sent"}:
        schema["x-agentbridge-query"] = oa_history_query_contract(collection)
        label = "本人处理日期" if collection == "done" else "发起日期"
        for name, boundary in (("start_date", "起始"), ("end_date", "截止")):
            schema["properties"][name].update({
                "format": "date",
                "description": f"{label}的{boundary}日期，包含当天，YYYY-MM-DD；自动下推 OA 服务端。",
            })
        schema["properties"]["limit"].update({
            "minimum": 1, "maximum": 1000, "default": 50,
            "description": "最多返回的匹配条数；完整汇总建议 1000，并核对 coverage.status。",
        })
    return schema


_WORKFLOW_OPINIONS_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "collection": {"type": "string"},
        "affair_id": {"type": "string"},
        "limit": {"type": "integer"},
        "opinion_offset": {"type": "integer"},
        "expected_opinion_revision": {"type": "string"},
    },
    "required": ["collection", "affair_id"],
    "additionalProperties": False,
}


def build_central_capability_registry() -> CapabilityRegistry:
    registry = CapabilityRegistry()
    from agentbridge.core.oa_history_query_service import history_query_capability_specs
    for spec in history_query_capability_specs():
        registry.register(spec)
    from agentbridge.core.business_watch_service import watch_state_capability
    registry.register(watch_state_capability())
    # Keep each projection at its original position among read capabilities.
    write_specs = oa_write_capability_specs_by_name()
    registry.register(
        CapabilitySpec(
            name="oa.template.list",
            version="0.1.0",
            description="List templates available to the current OA user.",
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            output_schema={"type": "object"},
            effect="read",
            adapter="seeyon-central",
            workflow="template-list-v1",
        )
    )
    registry.register(
        CapabilitySpec(
            name=DOCUMENT_CERTIFICATE_SEARCH_CAPABILITY,
            version="0.1.0",
            description=(
                "Search patent and software-copyright certificate scans by name in "
                "OA Document Center and issue short-lived trusted download links."
            ),
            input_schema=DOCUMENT_CERTIFICATE_SEARCH_INPUT_SCHEMA,
            output_schema={"type": "object"},
            effect="read",
            adapter="seeyon-central",
            workflow="certificate-document-search-v1",
        )
    )
    registry.register(write_specs[BUSINESS_TRIP_PREPARE_CAPABILITY])
    for capability_name, description, workflow in (
        (
            MEETING_ROOM_AVAILABILITY_CAPABILITY,
            "List OA meeting rooms and their occupancy for an optional exact time range.",
            "meeting-room-availability-list-v1",
        ),
        (
            MEETING_ROOM_MY_APPLICATIONS_CAPABILITY,
            "List the authenticated user's meeting-room applications with OA-side filters.",
            "meeting-room-my-applications-list-v1",
        ),
    ):
        registry.register(
            CapabilitySpec(
                name=capability_name,
                version="0.1.0",
                description=description,
                input_schema=MEETING_ROOM_INPUT_SCHEMAS[capability_name],
                output_schema={"type": "object"},
                effect="read",
                adapter="seeyon-central",
                workflow=workflow,
            )
        )
    registry.register(write_specs[BUSINESS_TRIP_SAVE_CAPABILITY])
    registry.register(write_specs[BUSINESS_TRIP_SUBMIT_PREPARE_CAPABILITY])
    registry.register(write_specs[BUSINESS_TRIP_SUBMIT_CAPABILITY])
    registry.register(write_specs[LEAVE_PREPARE_CAPABILITY])
    registry.register(write_specs[LEAVE_SAVE_CAPABILITY])
    registry.register(write_specs[LEAVE_SUBMIT_PREPARE_CAPABILITY])
    registry.register(write_specs[LEAVE_SUBMIT_CAPABILITY])
    for spec in (
        write_specs[MISSED_PUNCH_PREPARE_CAPABILITY],
        write_specs[MISSED_PUNCH_SAVE_CAPABILITY],
        write_specs[MISSED_PUNCH_APPROVAL_PREPARE_CAPABILITY],
        write_specs[MISSED_PUNCH_APPROVAL_BATCH_PREPARE_CAPABILITY],
        write_specs[PENDING_BATCH_PREPARE_CAPABILITY],
        write_specs[MISSED_PUNCH_APPROVE_CAPABILITY],
        *MEETING_REPLY_WORKFLOW.capability_specs(),
        *MEETING_CREATE_WORKFLOW.capability_specs(),
        *MEETING_ROOM_APPLICATION_CREATE_WORKFLOW.capability_specs(),
        *MEETING_ROOM_APPLICATION_CANCEL_WORKFLOW.capability_specs(),
    ):
        registry.register(spec)
    for definition in PENDING_ACTION_CAPABILITY_DEFINITIONS:
        registry.register(write_specs[definition["prepare_capability"]])
        registry.register(write_specs[definition["commit_capability"]])
    registry.register(write_specs[WORKFLOW_REVOKE_PREPARE_CAPABILITY])
    registry.register(write_specs[WORKFLOW_REVOKE_CAPABILITY])
    for capability_name, collection in _WORKFLOW_LIST_CAPABILITIES.items():
        registry.register(
            CapabilitySpec(
                name=capability_name,
                version="0.4.0" if collection in {"done", "sent"} else "0.3.0",
                description=_WORKFLOW_COLLECTION_DESCRIPTIONS[collection],
                input_schema=_workflow_list_input_schema(collection),
                output_schema=_WORKFLOW_LIST_OUTPUT_SCHEMA,
                effect="read",
                adapter="seeyon-central",
                workflow="workflow-list-v2",
            )
        )
    registry.register(
        CapabilitySpec(
            name="oa.workflow.detail.get",
            version="0.1.0",
            description="Get a rendered OA workflow detail by opaque affair ID.",
            input_schema=_WORKFLOW_DETAIL_INPUT_SCHEMA,
            output_schema={"type": "object"},
            effect="read",
            adapter="seeyon-central",
            workflow="workflow-detail-v1",
        )
    )
    registry.register(
        CapabilitySpec(
            name="oa.workflow.opinions.list",
            version="0.1.0",
            description="List visible opinions for an OA workflow.",
            input_schema=_WORKFLOW_OPINIONS_INPUT_SCHEMA,
            output_schema={"type": "object"},
            effect="read",
            adapter="seeyon-central",
            workflow="workflow-opinions-v1",
        )
    )
    addressbook_descriptions = {
        ADDRESSBOOK_ORGANIZATION_TREE_CAPABILITY: (
            "List the visible OA organization and department hierarchy."
        ),
        ADDRESSBOOK_DEPARTMENT_MEMBERS_CAPABILITY: (
            "List visible members of one OA department, optionally including descendants."
        ),
        ADDRESSBOOK_PERSON_SEARCH_CAPABILITY: (
            "Search the visible OA organization directory by name or multiple fields."
        ),
        ADDRESSBOOK_PERSON_GET_CAPABILITY: (
            "Resolve one exact visible OA person returned by address-book search."
        ),
        ADDRESSBOOK_GROUP_LIST_CAPABILITY: (
            "List visible private, personal, system, and project address-book groups."
        ),
        ADDRESSBOOK_GROUP_MEMBERS_CAPABILITY: (
            "List visible members of one exact OA address-book group."
        ),
        ADDRESSBOOK_PRIVATE_CONTACT_SEARCH_CAPABILITY: (
            "Search the current OA user's private contacts without changing them."
        ),
        ADDRESSBOOK_PRIVATE_CONTACT_GET_CAPABILITY: (
            "Resolve one exact private contact returned by private-contact search."
        ),
        ADDRESSBOOK_EXPORT_CAPABILITY: (
            "Export a bounded visible OA address-book result as a governed CSV artifact."
        ),
    }
    for capability_name, description in addressbook_descriptions.items():
        registry.register(
            CapabilitySpec(
                name=capability_name,
                version="0.1.0",
                description=description,
                input_schema=ADDRESSBOOK_INPUT_SCHEMAS[capability_name],
                output_schema={"type": "object"},
                effect="read",
                adapter="seeyon-central",
                workflow="addressbook-read-v1",
            )
        )
    return registry


class SeeyonCentralAdapter:
    def __init__(self, *, base_url: str = SEEYON_OA_URL) -> None:
        self.base_url = base_url
        parsed = urlparse(base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("Seeyon base URL must include an http(s) origin")
        self.origin = f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
        self.template_center_url = urljoin(base_url, TEMPLATE_CENTER_API_URL)
        self._capability_state = ContextVar("seeyon_capability_state", default=None)

    @contextmanager
    def capability_scope(self, worker):
        """Reuse navigation/probe proof only for this worker's current invocation.

        Pending coverage, rendered materials and write decisions are deliberately
        absent: preparation and final freshness checks must read them again.
        ContextVar also keeps concurrent accounts and nested readback workers apart.
        """
        current = self._scope_for(worker)
        if current is not None:
            yield
            return
        token = self._capability_state.set({"worker": worker})
        try:
            yield
        finally:
            self._capability_state.reset(token)

    def _scope_for(self, worker):
        state = self._capability_state.get()
        return state if state is not None and state["worker"] is worker else None

    def authentication_contract(self) -> dict:
        fingerprint_input = {
            "version": "seeyon-form-login-v1",
            "origin": self.origin,
            "fields": _AUTHENTICATION_FIELDS,
            "username_selectors": _USERNAME_SELECTORS,
            "password_selectors": _PASSWORD_SELECTORS,
            "submit_selectors": _SUBMIT_SELECTORS,
        }
        digest = hashlib.sha256(
            json.dumps(
                fingerprint_input,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()[:24]
        return {
            "system_id": "oa",
            "system_name": "致远 OA",
            "origin": self.origin,
            "page_fingerprint": f"seeyon-form-login-v1:{digest}",
            "fields": [dict(field) for field in _AUTHENTICATION_FIELDS],
        }

    def authenticate(
        self,
        worker,
        credentials: dict,
        *,
        timeout_seconds: float = 45,
    ) -> dict:
        if set(credentials) != {"username", "password"}:
            raise ValueError("Seeyon authentication requires username and password")
        username = credentials.get("username")
        password = credentials.get("password")
        if not isinstance(username, str) or not username or len(username) > 256:
            raise ValueError("Seeyon username is invalid")
        if not isinstance(password, str) or not password or len(password) > 1024:
            raise ValueError("Seeyon password is invalid")

        worker.clear_session_state()
        self.open_login(worker)
        page = worker.page
        contract_deadline = time.monotonic() + min(max(timeout_seconds, 1), 15)
        login_frame = username_locator = password_locator = None
        while time.monotonic() < contract_deadline:
            frames = list(getattr(page, "frames", []) or [page])
            if any(_has_visible(frame, _UNSUPPORTED_AUTH_SELECTORS) for frame in frames):
                raise SeeyonUnsupportedAuthMethod(
                    "The OA login page requires a verification challenge not supported by this card."
                )
            login_frame, username_locator, password_locator = _find_login_form(frames)
            if login_frame is not None:
                break
            time.sleep(0.1)
        if login_frame is None or username_locator is None or password_locator is None:
            raise SeeyonLoginContractMismatch(
                "The OA login page no longer matches the registered form contract."
            )
        username_locator.fill(username)
        password_locator.fill(password)

        dialogs: list[str] = []

        def _on_dialog(dialog) -> None:
            try:
                dialogs.append(str(getattr(dialog, "message", "") or "").strip()[:200])
            finally:
                dismiss = getattr(dialog, "dismiss", None)
                if callable(dismiss):
                    try:
                        dismiss()
                    except Exception:
                        pass

        attach_dialog = getattr(page, "on", None)
        detach_dialog = getattr(page, "remove_listener", None)
        if callable(attach_dialog):
            attach_dialog("dialog", _on_dialog)

        deadline = time.monotonic() + max(timeout_seconds, 1)
        try:
            submit_locator = _find_visible([login_frame], _SUBMIT_SELECTORS)
            if submit_locator is not None:
                submit_locator.click()
            else:
                password_locator.press("Enter")

            while time.monotonic() < deadline:
                try:
                    templates = self.list_templates(worker)
                except SeeyonLoginRequired:
                    frames = list(getattr(page, "frames", []) or [page])
                    if _has_visible_any(frames, _UNSUPPORTED_AUTH_SELECTORS):
                        raise SeeyonUnsupportedAuthMethod(
                            "The OA login page requires a verification challenge not supported by this card."
                        )
                    if dialogs or _visible_login_error_text(frames):
                        raise SeeyonAuthenticationRejected(
                            "The OA login was rejected by the downstream login page."
                        )
                    time.sleep(0.25)
                    continue
                except SeeyonSessionCheckUnavailable:
                    frames = list(getattr(page, "frames", []) or [page])
                    if _has_visible_any(frames, _UNSUPPORTED_AUTH_SELECTORS):
                        raise SeeyonUnsupportedAuthMethod(
                            "The OA login page requires a verification challenge not supported by this card."
                        )
                    time.sleep(0.25)
                    continue
                observed_principal = _principal_from_title(worker.page_title)
                if observed_principal:
                    return {
                        "templates": templates,
                        "observed_principal_ref": observed_principal,
                        "page_url": worker.page_url,
                    }
                time.sleep(0.25)
            raise SeeyonAuthenticationRejected(
                "The OA login was not accepted before the authentication challenge expired."
            )
        finally:
            if callable(detach_dialog):
                try:
                    detach_dialog("dialog", _on_dialog)
                except Exception:
                    pass

    def list_templates(self, worker) -> dict:
        scope = self._scope_for(worker)
        if scope is not None and "templates" in scope:
            return deepcopy(scope["templates"])
        try:
            with stage("oa.session_probe_http"):
                response = worker.request("GET", self.template_center_url, timeout_seconds=remaining_seconds(30))
            check_read_deadline()
        except ReadBudgetExceeded:
            raise
        except Exception as exc:
            check_read_deadline()
            raise SeeyonSessionCheckUnavailable(
                f"OA session check request failed ({_safe_exception_code(exc)})."
            ) from exc
        status = int(response.get("status") or 0)
        final_url = str(response.get("url") or "")
        payload = response.get("json")
        text = str(response.get("text") or "")
        if status in _REDIRECT_STATUSES or status in {401, 403} or _looks_like_login_url(final_url):
            raise SeeyonLoginRequired(
                "The central OA session is not logged in or has expired.",
                probe_status=status,
            )
        if status < 200 or status >= 300:
            diagnostics = _safe_response_diagnostics(response)
            if status in {408, 425, 429} or status >= 500:
                raise SeeyonSessionCheckUnavailable(
                    f"OA session check received a temporary response ({diagnostics})."
                )
            raise SeeyonReadContractMismatch(
                f"The OA template center returned an unexpected response ({diagnostics})."
            )
        if not isinstance(payload, dict):
            if _looks_like_login_html(text):
                raise SeeyonLoginRequired(
                    "The central OA session is not logged in or has expired.",
                    probe_status=status,
                )
            raise SeeyonSessionCheckUnavailable(
                "OA session check did not return JSON "
                f"({_safe_response_diagnostics(response)})."
            )
        result = parse_template_center_response(payload, base_url=self.base_url)
        result = {
            **result,
            "transport": "central_http_session",
        }
        if scope is not None:
            scope["templates"] = deepcopy(result)
        return result

    def probe_session(self, worker) -> dict:
        templates = self.list_templates(worker)
        return {
            "authenticated": True,
            "template_count": int(templates.get("count") or 0),
            "transport": templates["transport"],
        }

    def keepalive_session(self, worker) -> dict:
        """Only let a corroborated OA login response discard the saved session."""
        try:
            return self.probe_session(worker)
        except SeeyonLoginRequired as exc:
            template_status = exc.probe_status

        try:
            # Use the same session, but a separate read-only endpoint. The Worker
            # does not follow Location, so this probe never navigates to its target.
            response = worker.request_bytes(
                "GET", self.base_url, timeout_seconds=remaining_seconds(5),
            )
            check_read_deadline()
        except ReadBudgetExceeded:
            raise
        except Exception as exc:
            raise SeeyonSessionCheckUnavailable(
                f"OA keepalive could not confirm login (template HTTP {template_status}; "
                f"home request failed: {_safe_exception_code(exc)})."
            ) from None

        home_status = int(response.get("status") or 0)
        login_signal = _confirmed_home_login(response, self.origin, home_status)
        if login_signal:
            raise SeeyonLoginRequired(
                f"OA keepalive confirmed login required (template HTTP {template_status}; "
                f"home HTTP {home_status}: {login_signal})."
            )
        error = _UnconfirmedLogin if template_status == 401 and home_status == 200 else SeeyonSessionCheckUnavailable
        raise error(
            f"OA keepalive could not confirm login (template HTTP {template_status}; "
            f"home HTTP {home_status}: inconclusive)."
        )

    def recheck_keepalive_session(self, worker) -> dict:
        """Use the fixed history page shell only for a login signal. Never load the data grid."""
        try:
            return self.keepalive_session(worker)
        except _UnconfirmedLogin:
            pass
        url = urljoin(self.base_url, "collaboration/collaboration.do?" +
                      urlencode({"method": _HISTORY_PAGE_CONTRACTS["done"]["method"]}))
        try:
            response = worker.request_bytes("GET", url, timeout_seconds=remaining_seconds(5))
            check_read_deadline()
            status = int(response.get("status") or 0)
        except ReadBudgetExceeded:
            raise
        except Exception as exc:
            raise SeeyonSessionCheckUnavailable(
                f"OA keepalive page check failed ({_safe_exception_code(exc)})."
            ) from None
        signal = response.get("url") == url and _confirmed_home_login(response, self.origin, status)
        if signal:
            raise SeeyonLoginRequired(
                f"OA keepalive confirmed login required (template HTTP 401; protected page HTTP {status}: {signal})."
            )
        raise SeeyonSessionCheckUnavailable(
            f"OA keepalive needs verification (template HTTP 401; protected page HTTP {status}: inconclusive)."
        )

    @timed("oa.identity_probe")
    def probe_business_draft_session(self, worker) -> dict:
        """Observe the account on the authenticated home page before draft reads."""
        if getattr(worker, "request_only", False) is True:
            from agentbridge.adapters.seeyon_portal_http import read_portal
            try:
                principal, portal = read_portal(worker, base_url=self.base_url)
            except OaPageRequired:
                fallback_to_page(worker)
            else:
                scope = self._scope_for(worker)
                if scope is not None:
                    scope["portal"] = portal
                return {**self.probe_session(worker), "observed_principal_ref": principal}
        worker.goto(self.base_url, timeout_seconds=remaining_seconds(30))
        check_read_deadline()
        scope = self._scope_for(worker)
        if scope is not None:
            scope["home_observed"] = True
        probe = self.probe_session(worker)
        return {**probe, "observed_principal_ref": _principal_from_title(worker.page_title)}

    def invoke_capability(self, capability_name: str, worker, arguments: dict) -> dict:
        if capability_name == "oa.template.list":
            if arguments:
                raise ValueError("oa.template.list does not accept arguments")
            return self.list_templates(worker)
        if capability_name == DOCUMENT_CERTIFICATE_SEARCH_CAPABILITY:
            return search_certificate_documents(
                worker,
                base_url=self.base_url,
                arguments=arguments,
            )
        if capability_name in MEETING_ROOM_CAPABILITIES:
            return invoke_meeting_room_capability(
                capability_name,
                self,
                worker,
                arguments,
            )
        collection = _WORKFLOW_LIST_CAPABILITIES.get(capability_name)
        if collection:
            return self.list_workflows(worker, collection=collection, arguments=arguments)
        if capability_name == "oa.workflow.detail.get":
            return self.get_workflow_detail(worker, arguments=arguments)
        if capability_name == "oa.workflow.opinions.list":
            return self.list_workflow_opinions(worker, arguments=arguments)
        if capability_name in ADDRESSBOOK_CAPABILITIES:
            return invoke_addressbook_capability(
                capability_name,
                worker,
                base_url=self.base_url,
                arguments=arguments,
            )
        raise KeyError(f"unsupported Seeyon central capability: {capability_name}")

    def fetch_certificate_document(self, worker, reference: dict) -> dict:
        return fetch_oa_certificate_document(
            worker,
            base_url=self.base_url,
            reference=reference,
        )

    def fetch_certificate_documents(
        self,
        worker,
        references: list[dict],
    ) -> list[dict | Exception]:
        return fetch_oa_certificate_documents(
            worker,
            base_url=self.base_url,
            references=references,
        )

    def list_workflows(self, worker, *, collection: str, arguments: dict | None = None) -> dict:
        collection = _validated_internal_collection(collection)
        arguments = arguments or {}
        keyword = _validated_optional_string(arguments.get("keyword"), "keyword", maximum=200)
        limit = _validated_integer(
            arguments.get("limit"), "limit", default=50, minimum=1,
            maximum=1000 if collection in {"done", "sent"} else 100,
        )
        start_date = _validated_optional_date(arguments.get("start_date"), "start_date")
        end_date = _validated_optional_date(arguments.get("end_date"), "end_date")
        if start_date and end_date and start_date > end_date:
            raise ValueError("start_date cannot be after end_date")
        if collection == "tracked" and getattr(worker, "request_only", False) is True:
            from agentbridge.adapters.seeyon_tracked_http import read_tracked_list_http
            self.list_templates(worker)
            parsed = read_tracked_list_http(worker, base_url=self.base_url)
        else:
            parsed = self._fetch_workflow_collection(
                worker, collection, start_date=start_date, end_date=end_date
            )
        return self._workflow_list_result(parsed, collection, limit, keyword, start_date, end_date)

    @staticmethod
    def _workflow_list_result(parsed, collection, limit, keyword=None, start_date=None, end_date=None):
        expected_date_basis = {
            "done": "processed_at",
            "sent": "initiated_at",
        }.get(collection, "collection_display_date")
        raw_items = parsed.get("items")
        if parsed.get("error") or not isinstance(raw_items, list) or any(not isinstance(item, dict) for item in raw_items):
            raise SeeyonReadContractMismatch("The OA workflow source did not return a valid list.")
        rows = [(_public_workflow_item(item, collection), item.get("date_basis") == expected_date_basis)
                for item in raw_items]
        rows = [(item, exact) for item, exact in rows if item.get("title")]
        date_basis_is_exact = all(exact for _, exact in rows)
        public_items = [item for item, _ in rows]
        source_count = len(public_items)
        unparsed_date_count = 0
        if start_date or end_date:
            date_filtered_items = []
            for item, exact in rows:
                item_date = _workflow_item_date(item.get("date"))
                if item_date is None:
                    unparsed_date_count += 1
                    continue
                if not exact:
                    # A display fallback cannot prove an initiation or processing date.
                    continue
                if start_date and item_date < start_date:
                    continue
                if end_date and item_date > end_date:
                    continue
                date_filtered_items.append(item)
            public_items = date_filtered_items
        date_filtered_count = len(public_items)
        if keyword:
            needle = keyword.casefold()
            public_items = [
                item
                for item in public_items
                if needle in " ".join(str(value) for value in item.values()).casefold()
            ]
        matched_count = len(public_items)
        public_items = public_items[:limit]
        output_truncated = matched_count > len(public_items)
        total = parsed.get("total")
        numeric_total = total if type(total) is int else None
        source_exhausted = (
            numeric_total is not None and numeric_total == source_count
            and int(parsed.get("page") or 1) == 1
        )
        evidence = parsed.get("query_evidence") or {}
        if evidence:
            source_exhausted = evidence.get("complete") is True
        query_applied = bool(start_date or end_date)
        date_contract_satisfied = bool(
            not query_applied
            or (unparsed_date_count == 0 and date_basis_is_exact)
        )
        coverage_complete = date_contract_satisfied and source_exhausted and not output_truncated
        has_more = bool(
            output_truncated
            or (
                not coverage_complete
                and not source_exhausted
                and (numeric_total is None or numeric_total > source_count)
            )
        )
        completion_reason = (
            "result_limit_truncated"
            if output_truncated
            else "date_basis_not_proven"
            if query_applied and not date_basis_is_exact
            else "unparsed_dates_in_scanned_rows"
            if query_applied and unparsed_date_count
            else str(evidence["completionReason"])
            if evidence
            else "source_exhausted"
            if source_exhausted
            else "loaded_page_does_not_cover_requested_range"
            if query_applied
            else "collection_not_exhausted"
        )
        query_identity = {
            "collection": collection,
            "keyword": keyword or None,
            "start_date": start_date.isoformat() if start_date else None,
            "end_date": end_date.isoformat() if end_date else None,
            "limit": limit,
        }
        coverage = {
            "status": "complete" if coverage_complete else "partial",
            "queryApplied": query_applied,
            "serverFilterApplied": evidence.get("serverFilterApplied") is True,
            "sourceQueryTotal": evidence.get("sourceQueryTotal"),
            "sourceQueryPages": evidence.get("sourceQueryPages"),
            "pagesFetched": int(evidence.get("pagesFetched", 1)),
            "scanBudget": int(evidence.get("scanBudget", source_count)),
            "dateBasis": expected_date_basis,
            "dateBasisProven": date_basis_is_exact,
            "source_exhausted": source_exhausted,
            "output_truncated": output_truncated,
            "requestedRange": {
                "start": start_date.isoformat() if start_date else None,
                "end": end_date.isoformat() if end_date else None,
            },
            "scannedCount": source_count,
            "matchedCount": matched_count,
            "hasMore": has_more,
            "completionReason": completion_reason,
            "observedAt": datetime.now().astimezone().isoformat(),
            "queryHash": "sha256:"
            + hashlib.sha256(
                json.dumps(
                    query_identity,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest(),
        }
        return {
            "schema_version": "agentbridge.oa_workflow_list.v2",
            "collection": collection,
            "source": parsed.get("source") or "section_api",
            "source_count": source_count,
            "date_filtered_count": date_filtered_count,
            "unparsed_date_count": unparsed_date_count,
            "matched_count": matched_count,
            "count": len(public_items),
            "total": total,
            "page": parsed.get("page"),
            "coverage": coverage,
            "filters": {
                "keyword": keyword or None,
                "start_date": start_date.isoformat() if start_date else None,
                "end_date": end_date.isoformat() if end_date else None,
                "limit": limit,
            },
            "items": public_items,
            "transport": parsed.get("transport") or (
                "central_http_session"
                if collection == "pending"
                else "central_browser_session"
            ),
        }

    def get_workflow_detail(self, worker, *, arguments: dict) -> dict:
        collection = _validated_collection(arguments.get("collection"))
        affair_id = _validated_identifier(arguments.get("affair_id"), "affair_id")
        text_limit = _validated_integer(
            arguments.get("text_limit"),
            "text_limit",
            default=6000,
            minimum=0,
            maximum=20000,
        )
        source_item, parsed_detail = self._render_workflow_detail(
            worker,
            collection=collection,
            affair_id=affair_id,
        )
        import hashlib
        text = str(parsed_detail.get("text") or "")
        revision = hashlib.sha256(text.encode("utf-8")).hexdigest()
        expected_revision = arguments.get("expected_text_revision")
        if expected_revision and expected_revision != revision:
            raise ValueError("OA text changed; restart reading from text_offset=0")
        text_offset = _validated_integer(arguments.get("text_offset"), "text_offset",
                                         default=0, minimum=0, maximum=10000000)
        returned_text = text[text_offset:text_offset + text_limit]
        next_offset = text_offset + len(returned_text)
        opinions = _public_opinions(parsed_detail.get("workflow"))
        attachments = [
            {"name": _public_text(item.get("name"))}
            for item in parsed_detail.get("attachments") or []
            if isinstance(item, dict) and item.get("name")
        ]
        fields = [
            {
                "name": _public_text(item.get("name")),
                "value": _public_text(item.get("value")),
            }
            for item in parsed_detail.get("fields") or []
            if isinstance(item, dict) and item.get("name")
        ]
        return {
            "schema_version": "agentbridge.oa_workflow_detail.v1",
            "collection": collection,
            "source_item": _public_workflow_item(source_item, collection),
            "detail": {
                "title": _public_text(source_item.get("title") or parsed_detail.get("title")),
                "text": returned_text,
                "textTruncated": text_offset > 0 or next_offset < len(text),
                "textLength": len(text),
                "returnedTextLength": len(returned_text),
                "textOffset": text_offset,
                "nextTextOffset": next_offset if returned_text and next_offset < len(text) else None,
                "textRevision": revision,
                "fields": fields,
                "field_count": len(fields),
                "attachments": attachments,
                "attachment_count": len(attachments),
                "opinions": opinions,
                "opinion_count": len(opinions),
            },
            "transport": ("central_http_session" if getattr(worker, "request_only", False) is True
                          else "central_browser_session"),
        }

    def list_workflow_opinions(self, worker, *, arguments: dict) -> dict:
        collection = _validated_collection(arguments.get("collection"))
        affair_id = _validated_identifier(arguments.get("affair_id"), "affair_id")
        limit = _validated_integer(arguments.get("limit"), "limit", default=100, minimum=1, maximum=100)
        offset = _validated_integer(arguments.get("opinion_offset"), "opinion_offset",
                                    default=0, minimum=0, maximum=10000000)
        expected = arguments.get("expected_opinion_revision")
        if offset and not expected:
            raise ValueError("A continuation requires the previous opinion revision.")
        source_item = self._workflow_source(worker, collection=collection, affair_id=affair_id)
        workflow = None
        if (getattr(worker, "request_only", False) is True and getattr(worker, "expected_principal_ref", None)
                and collection in {"pending", "done"} and source_item.get("category") != "会议"):
            from agentbridge.adapters.seeyon_opinions_http import read_opinions_http

            try:
                with stage("oa.opinions_http"):
                    workflow = read_opinions_http(worker, base_url=self.base_url,
                                                   collection=collection, source=source_item)
            except OaPageRequired:
                fallback_to_page(worker)
        if workflow is None:
            workflow = self._render_workflow_source_detail(worker, source_item).get("workflow")
        visible = _public_opinions(workflow)
        opinions = visible[offset:offset + limit]
        page = {}
        if "opinion_offset" in arguments or expected:
            revision = hashlib.sha256(json.dumps(visible, ensure_ascii=False, sort_keys=True,
                                                  separators=(",", ":")).encode()).hexdigest()
            if expected and (expected != revision or offset >= len(visible)):
                raise ValueError("OA opinions changed during pagination.")
            page = {"opinion_offset": offset, "opinion_revision": revision}
        return {
            "schema_version": "agentbridge.oa_workflow_opinions.v1",
            "collection": collection,
            "source_item": _public_workflow_item(source_item, collection),
            "count": len(opinions),
            "available_count": len(visible) if isinstance(workflow, list) else None,
            "has_more": len(visible) > offset + limit if isinstance(workflow, list) else None,
            **page,
            "items": opinions,
            "transport": ("central_http_session" if getattr(worker, "request_only", False) is True
                          else "central_browser_session"),
        }

    supports_pending_source_validation = True

    def resolve_workflow_detail(
        self,
        worker,
        *,
        collection: str,
        affair_id: str,
        validate_source: Callable[[dict], None] | None = None,
    ) -> tuple[dict, dict]:
        """Resolve one workflow for a process adapter without exposing its URL."""
        collection = _validated_internal_collection(collection)
        affair_id = _validated_identifier(affair_id, "affair_id")
        if collection != "pending":
            return self._render_workflow_detail(worker, collection=collection, affair_id=affair_id)
        parsed = self._fetch_workflow_collection(worker, collection, pending_action=True)
        source = _pending_action_source(parsed, affair_id, validate_source)
        return source, self._render_workflow_source_detail(worker, source)

    @timed("oa.materials_revalidation")
    def revalidate_workflow_detail(
        self, worker, *, collection: str, affair_id: str,
        validate_source: Callable[[dict], None] | None = None,
    ) -> tuple[dict, dict]:
        """Re-read an authoritative source and current materials without navigating."""
        collection = _validated_internal_collection(collection)
        affair_id = _validated_identifier(affair_id, "affair_id")
        scope = self._scope_for(worker)
        parsed = None
        if (collection == "pending" and scope is not None and "portal" in scope
                and getattr(worker, "expected_principal_ref", None)):
            # The worker has since opened the form. Re-read the live account
            # and pending rows via its context, leaving the action page intact.
            from agentbridge.adapters.seeyon_portal_http import read_pending_http
            try:
                parsed = read_pending_http(worker, base_url=self.base_url, verification=True)
            except OaPageRequired:
                pass  # Unsupported layout: rediscover on an isolated page below.
        if parsed is None and collection == "pending" and scope is not None and "pending_route" in scope:
            # This route is frozen for this exact worker/invocation. Its HTTP
            # projection read cannot change the active submission document.
            parsed = self._fetch_workflow_collection(worker, collection, pending_action=True)
        if parsed is None:
            # Bootstrap and history collection discovery may navigate. Keep
            # those operations off the action page even for standalone callers
            # which have no invocation-local route cache yet.
            with worker.fork_page() as reader, self.capability_scope(reader):
                parsed = self._fetch_workflow_collection(reader, collection, pending_action=collection == "pending")
        if collection == "pending":
            source = _pending_action_source(parsed, affair_id, validate_source)
        else:
            source = next((row for row in parsed.get("items", [])
                           if str(row.get("affair_id") or "") == affair_id), None)
            if source is None:
                raise SeeyonReadContractMismatch("The frozen workflow is no longer in its authoritative collection.")

        snapshot = worker.current_snapshot(
            readiness={"kind": "oa_workflow_detail", "affair_id": affair_id, "title": str(source.get("title") or "")},
            include_frames=True, timeout_seconds=remaining_seconds(10),
        )
        return source, self._parse_workflow_detail_snapshot(worker, snapshot, str(source.get("href") or ""))

    def load_sent_workflow_rows(self, worker) -> tuple[list[dict], object | None]:
        """Scan the authoritative sent collection. Only the grid fallback returns a page."""
        return _load_collection_rows(self, worker, collection="sent")

    def resolve_sent_workflow_row_detail(
        self,
        worker,
        *,
        source_item: dict,
    ) -> tuple[dict, dict]:
        affair_id = _validated_identifier(source_item.get("affair_id"), "affair_id")
        normalized_item = dict(source_item)
        normalized_item["affair_id"] = affair_id
        normalized_item["href"] = urljoin(
            self.base_url,
            "collaboration/collaboration.do?"
            + urlencode(
                {
                    "method": "summary",
                    "openFrom": "listSent",
                    "affairId": affair_id,
                    "showTab": "true",
                }
            ),
        )
        return normalized_item, self._render_workflow_source_detail(
            worker, normalized_item
        )

    @staticmethod
    def _pending_http_reader(worker) -> bool:
        from agentbridge.browser.central import CentralBrowserPageWorker

        principal = getattr(worker, "expected_principal_ref", None)
        return (isinstance(principal, str) and bool(principal.strip())
                and callable(getattr(worker, "request", None))
                and (isinstance(worker, CentralBrowserPageWorker)
                     or getattr(worker, "request_only", False) is True))

    def read_pending_for_verification(self, worker) -> dict:
        """Read fresh, unfiltered pending evidence without navigating the action page."""
        if self._pending_http_reader(worker):
            from agentbridge.adapters.seeyon_portal_http import read_pending_http

            self.list_templates(worker)
            try:
                with stage("oa.pending_readback_http"):
                    parsed = read_pending_http(worker, base_url=self.base_url, verification=True)
            except OaPageRequired:
                if getattr(worker, "request_only", False) is True:
                    fallback_to_page(worker)
            else:
                return self._workflow_list_result(parsed, "pending", 100)
        elif getattr(worker, "request_only", False) is True:
            raise SeeyonReadContractMismatch("OA readback requires a bound session")
        return self.list_workflows(worker, collection="pending", arguments={"limit": 100})

    def read_pending_done(self, worker, *, target: dict) -> dict:
        """Internal exact-affair presence scan; no client-supplied query filters."""
        affair_id = _validated_identifier(target.get("affair_id"), "affair_id")
        self.list_templates(worker)
        result = self._read_history_page(worker, "done", target_affair_id=affair_id)
        evidence = result.get("query_evidence") or {}
        complete = evidence.get("complete") is True
        result["coverage"] = {
            "status": "complete" if complete else "partial", "hasMore": not complete,
            "completionReason": evidence.get("completionReason"),
        }
        return result

    def resolve_done_workflow_row_detail(self, worker, *, source_item: dict) -> tuple[dict, dict]:
        """Resolve a row from this readback's done scan without reloading page 1."""
        affair_id = _validated_identifier(source_item.get("affair_id"), "affair_id")
        source = dict(source_item)
        source["affair_id"] = affair_id
        # Ignore href from the row; the route is the registered done contract.
        source["href"] = urljoin(self.base_url, "collaboration/collaboration.do?" + urlencode({
            "method": "summary", "openFrom": "listDone", "affairId": affair_id, "showTab": "true",
        }))
        return source, self._render_workflow_source_detail(worker, source)

    @timed("oa.workflow_collection")
    def _fetch_workflow_collection(
        self, worker, collection: str, *, start_date: date | None = None, end_date: date | None = None,
        pending_action: bool = False,
    ) -> dict:
        self.list_templates(worker)
        if collection in {"done", "sent"} and (start_date or end_date):
            return self._read_history_page(
                worker, collection, start_date=start_date, end_date=end_date
            )
        if collection != "pending":
            return self._fetch_history_page_collection(worker, collection)

        if getattr(worker, "request_only", False) is True:
            from agentbridge.adapters.seeyon_portal_http import read_pending_http
            try:
                with stage("oa.pending_http"):
                    return read_pending_http(worker, base_url=self.base_url, verification=pending_action,
                                             portal=(self._scope_for(worker) or {}).get("portal"))
            except OaPageRequired:
                fallback_to_page(worker)

        with stage("oa.pending_route"):
            section_url = self._discover_pending_section_url(worker)
        with stage("oa.pending_projection_http"):
            response = worker.request("GET", section_url, timeout_seconds=remaining_seconds(30))
        check_read_deadline()
        status = int(response.get("status") or 0)
        final_url = str(response.get("url") or "")
        payload = response.get("json")
        if status in {301, 302, 303, 307, 308, 401, 403} or _looks_like_login_url(final_url):
            raise SeeyonLoginRequired("The central OA session expired while reading workflows.")
        if status < 200 or status >= 300:
            raise SeeyonReadContractMismatch(f"The OA workflow section returned HTTP {status}.")
        if not isinstance(payload, dict):
            raise SeeyonReadContractMismatch("The OA workflow section did not return JSON.")
        if rejected_payload(payload) or rejected_payload(payload.get("Data")):
            raise SeeyonReadContractMismatch("OA rejected the pending section read.")
        if not isinstance(payload.get("Data"), dict):
            raise SeeyonReadContractMismatch("The OA workflow section JSON is missing Data.")
        parsed = parse_pending_projection(payload, base_url=final_url or self.base_url)
        if parsed.get("error"):
            raise SeeyonReadContractMismatch(str(parsed["error"]))
        raw_rows = payload["Data"].get("rows")
        if pending_action and isinstance(raw_rows, list) and len(raw_rows) != len(parsed["items"]):
            raise SeeyonReadContractMismatch("The OA pending section contains unreadable rows.")
        total = parsed.get("total")
        if type(total) is int and total > len(parsed.get("items") or []):
            from agentbridge.adapters.seeyon_pending_query import (
                PendingQueryContractMismatch, PendingQueryLoginRequired, read_pending_more,
            )
            if callable(getattr(worker, "fork_page", None)):
                try:
                    with stage("oa.pending_full_list"), worker.fork_page() as reader, self.capability_scope(reader):
                        full = read_pending_more(reader, base_url=self.base_url, projection=payload)
                    if ((full.get("query_evidence") or {}).get("complete") is not True
                            and len(full.get("items") or []) < len(parsed.get("items") or [])):
                        parsed["query_evidence"] = full["query_evidence"]
                        return parsed
                    if pending_action and (
                            full.get("total") != total
                            or [row.get("affair_id") for row in full["items"][:len(parsed["items"])]]
                            != [row.get("affair_id") for row in parsed["items"]]):
                        raise SeeyonReadContractMismatch("The OA pending list changed during the read.")
                    return full
                except ReadBudgetExceeded:
                    raise
                except PendingQueryLoginRequired as exc:
                    raise SeeyonLoginRequired(str(exc)) from exc
                except PendingQueryContractMismatch:
                    # The observed home rows remain facts, never a complete
                    # preparation source when the full-list contract fails.
                    parsed["query_evidence"] = {
                        "complete": False, "pagesFetched": 1,
                        "scanBudget": len(parsed.get("items") or []),
                        "completionReason": "pending_full_list_unavailable",
                    }
        return parsed

    def _fetch_history_page_collection(self, worker, collection: str) -> dict:
        if collection == "tracked":
            if getattr(worker, "request_only", False) is True:
                worker.ensure_browser()
            return self._read_tracked_page(worker)
        return self._read_history_page(worker, collection)

    def _read_history_page(
        self, worker, collection: str, *, start_date: date | None = None, end_date: date | None = None,
        target_affair_id: str | None = None,
    ) -> dict:
        contract = _HISTORY_PAGE_CONTRACTS.get(collection)
        if contract is None:
            raise SeeyonReadContractMismatch(
                f"The OA history page contract does not support {collection}."
            )
        from agentbridge.adapters.seeyon_history_http import read_history_list_http

        extracted = None
        if use_direct_reads(worker) or (target_affair_id is not None and self._pending_http_reader(worker)):
            try:
                extracted = read_history_list_http(
                    worker, base_url=self.base_url, collection=collection, start_date=start_date,
                    end_date=end_date, target_affair_id=target_affair_id, date_fields=contract["date_fields"],
                )
            except OaPageRequired:
                # The scanner only propagates this on its first page. Never
                # combine a partial HTTP scan with a different browser reading.
                if getattr(worker, "request_only", False) is True:
                    fallback_to_page(worker)
        direct = extracted is not None
        if not direct:
            page_url = urljoin(
                self.base_url,
                "collaboration/collaboration.do?"
                + urlencode({"method": contract["method"]}),
            )
            page = worker.goto(page_url, timeout_seconds=remaining_seconds(30))
            check_read_deadline()
            if _looks_like_login_url(worker.page_url):
                raise SeeyonLoginRequired(
                    f"The central OA session expired while opening the {collection} page."
                )
            try:
                page.wait_for_function(
                    "({gridId, managerMethod}) => { const host = document.getElementById(gridId); "
                    "const current = window.grid; return Boolean(host && current && current.p && "
                    "current.p.managerMethod === managerMethod && "
                    "(host.querySelector('td[abbr=\"subject\"]') || Number(current.p.total) === 0)); }",
                    arg={
                        "gridId": contract["grid_id"],
                        "managerMethod": contract["manager_method"],
                    },
                    timeout=remaining_ms(12000),
                )
                check_read_deadline()
                extracted = read_filtered_history(
                    page, collection=collection, start_date=start_date, end_date=end_date,
                    target_affair_id=target_affair_id,
                ) if start_date or end_date or target_affair_id else page.evaluate(
                    _HISTORY_GRID_EXTRACT_SCRIPT,
                    {
                        "gridId": contract["grid_id"],
                        "dateFields": contract["date_fields"],
                    },
                )
            except ReadBudgetExceeded:
                raise
            except Exception as exc:
                check_read_deadline()
                if _looks_like_login_url(worker.page_url):
                    raise SeeyonLoginRequired(
                        f"The central OA session expired while loading the {collection} page."
                    ) from exc
                raise SeeyonReadContractMismatch(
                    f"The OA {collection} page did not expose its workflow grid."
                ) from exc
        check_read_deadline()
        if not isinstance(extracted, dict) or not isinstance(extracted.get("items"), list):
            raise SeeyonReadContractMismatch(
                f"The OA {collection} page returned an invalid workflow grid."
            )

        items = []
        for raw_item in extracted["items"]:
            if not isinstance(raw_item, dict):
                continue
            affair_id = str(raw_item.get("affair_id") or "").strip()
            title = str(raw_item.get("title") or "").strip()
            if not affair_id or not title:
                continue
            href = urljoin(
                self.base_url,
                "collaboration/collaboration.do?"
                + urlencode(
                    {
                        "method": "summary",
                        "openFrom": contract["open_from"],
                        "affairId": affair_id,
                        "showTab": "true",
                    }
                ),
            )
            items.append(
                {
                    "index": len(items),
                    "affair_id": affair_id,
                    "title": title,
                    "status": str(raw_item.get("status") or ""),
                    "date": str(raw_item.get("date") or ""),
                    "date_basis": str(raw_item.get("date_basis") or "unknown"),
                    "category": str(raw_item.get("category") or ""),
                    "sender": str(raw_item.get("sender") or ""),
                    "is_track": bool(raw_item.get("is_track")),
                    "raw_text": str(raw_item.get("raw_text") or "")[:800],
                    "href": href,
                }
            )
            if direct and collection == "done" and affair_id == target_affair_id:
                # Only the verifier's matched row receives private identity.
                # Ordinary lists, search and history projections omit it.
                items[-1]["identity"] = raw_item["identity"]
                items[-1]["_identity_requires_detail"] = raw_item["_identity_requires_detail"]
        return {
            **({"transport": "central_http_session"} if direct else {}),
            "source": "history_target_query" if target_affair_id else ("history_filtered_query" if start_date or end_date else "history_page_grid"),
            "count": len(items),
            "total": extracted.get("total"),
            "page": extracted.get("page"),
            "items": items,
            "query_evidence": extracted.get("query_evidence"),
        }

    def _read_tracked_page_fallback(self, worker) -> dict:
        page = worker.goto(
            urljoin(
                self.base_url,
                "portalAffair/portalAffairController.do?"
                + urlencode({"method": "moreTrack"}),
            ),
            timeout_seconds=60,
        )
        if _looks_like_login_url(worker.page_url):
            raise SeeyonLoginRequired(
                "The central OA session expired while opening the tracked page."
            )
        try:
            page.wait_for_function(
                "({gridId}) => { const host = document.getElementById(gridId); "
                "const current = window.grid; return Boolean(host && current && current.p && "
                "(host.querySelector('input[name=\"workitemId\"]') || "
                "Number(current.p.total) === 0)); }",
                arg={"gridId": "gridId"},
                timeout=12000,
            )
            shell = page.evaluate(
                _TRACKED_ID_EXTRACT_SCRIPT,
                {"gridId": "gridId"},
            )
        except Exception as exc:
            if _looks_like_login_url(worker.page_url):
                raise SeeyonLoginRequired(
                    "The central OA session expired while loading the tracked page."
                ) from exc
            raise SeeyonReadContractMismatch(
                "The OA Tracked page did not expose its workflow identifiers."
            ) from exc
        if not isinstance(shell, dict) or not isinstance(shell.get("affair_ids"), list):
            raise SeeyonReadContractMismatch(
                "The OA Tracked page returned invalid workflow identifiers."
            )

        tracked_ids = [str(value).strip() for value in shell["affair_ids"]]
        if not tracked_ids:
            return {
                "total": shell.get("total"),
                "page": shell.get("page"),
                "items": [],
            }

        source_rows = {}
        for collection, open_from in (("sent", "listSent"), ("done", "listDone")):
            collection_result = self._read_history_page(worker, collection)
            for item in collection_result.get("items") or []:
                affair_id = str(item.get("affair_id") or "").strip()
                if affair_id in tracked_ids and affair_id not in source_rows:
                    source_rows[affair_id] = {
                        **item,
                        # Reconciled history rows have no tracked-grid display date.
                        "date_basis": item.get("date_basis") or "unknown",
                        "open_from": open_from,
                    }

        missing_count = sum(1 for affair_id in tracked_ids if affair_id not in source_rows)
        if missing_count:
            raise SeeyonReadContractMismatch(
                "The OA Tracked identifiers could not be fully reconciled with the "
                f"authoritative Sent and Done grids ({missing_count} unmatched)."
            )
        return {
            "total": shell.get("total"),
            "page": shell.get("page"),
            "items": [source_rows[affair_id] for affair_id in tracked_ids],
        }

    def _read_tracked_page(self, worker) -> dict:
        page = worker.goto(
            urljoin(self.base_url, "main.do?" + urlencode({"method": "main"})),
            timeout_seconds=60,
        )
        if _looks_like_login_url(worker.page_url):
            raise SeeyonLoginRequired(
                "The central OA session expired while opening the tracked page."
            )
        try:
            def click_across_surfaces(selector: str, *, timeout_seconds: float) -> None:
                deadline = time.monotonic() + timeout_seconds
                last_error = None
                while time.monotonic() < deadline:
                    context = getattr(page, "context", None)
                    candidate_pages = list(getattr(context, "pages", []) or [])
                    if page not in candidate_pages:
                        candidate_pages.insert(0, page)
                    for candidate_page in candidate_pages:
                        candidates = [candidate_page]
                        candidates.extend(list(getattr(candidate_page, "frames", []) or []))
                        for candidate in candidates:
                            locator_method = getattr(candidate, "locator", None)
                            if not callable(locator_method):
                                continue
                            try:
                                locator = locator_method(selector)
                                count_method = getattr(locator, "count", None)
                                if callable(count_method) and count_method() < 1:
                                    continue
                                target = locator.first
                                target.wait_for(state="attached", timeout=500)
                                target.click(force=True)
                                return
                            except Exception as exc:
                                last_error = exc
                    page.wait_for_timeout(250)
                if last_error is not None:
                    raise last_error
                raise SeeyonReadContractMismatch(
                    "The OA Tracked page control was not attached."
                )

            click_across_surfaces(
                'li[title*="跟踪"], li:has-text("跟踪事项")',
                timeout_seconds=12,
            )
            click_across_surfaces(
                '[onclick*="method=moreTrack"]',
                timeout_seconds=12,
            )

            tracked_surface = None
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                if _looks_like_login_url(worker.page_url):
                    raise SeeyonLoginRequired(
                        "The central OA session expired while loading the tracked page."
                    )
                context = getattr(page, "context", None)
                candidate_pages = list(getattr(context, "pages", []) or [])
                if page not in candidate_pages:
                    candidate_pages.insert(0, page)
                for candidate_page in candidate_pages:
                    candidates = [candidate_page]
                    candidates.extend(list(getattr(candidate_page, "frames", []) or []))
                    for candidate in candidates:
                        parsed = urlparse(str(getattr(candidate, "url", "") or ""))
                        if (
                            parsed.path.endswith(
                                "/portalAffair/portalAffairController.do"
                            )
                            and parse_qs(parsed.query).get("method") == ["moreTrack"]
                        ):
                            tracked_surface = candidate
                            break
                    if tracked_surface is not None:
                        break
                if tracked_surface is not None:
                    break
                page.wait_for_timeout(250)
            if tracked_surface is None:
                raise SeeyonReadContractMismatch(
                    "The OA Tracked page did not open its moreTrack surface."
                )
            tracked_surface.wait_for_function(
                "({gridId}) => { const host = document.getElementById(gridId); "
                "const current = window.grid; return Boolean(host && current && current.p && "
                "(host.querySelector('td[abbr=\"subject\"]') || Number(current.p.total) === 0)); }",
                arg={"gridId": "gridId"},
                timeout=12000,
            )
            extracted = tracked_surface.evaluate(
                _TRACKED_GRID_EXTRACT_SCRIPT,
                {"gridId": "gridId"},
            )
        except SeeyonLoginRequired:
            raise
        except Exception as exc:
            if _looks_like_login_url(worker.page_url):
                raise SeeyonLoginRequired(
                    "The central OA session expired while loading the tracked page."
                ) from exc
            _LOGGER.info(
                "OA tracked page using identifier reconciliation fallback: %s",
                type(exc).__name__,
            )
            extracted = self._read_tracked_page_fallback(worker)
        if not isinstance(extracted, dict) or not isinstance(extracted.get("items"), list):
            raise SeeyonReadContractMismatch(
                "The OA Tracked page returned an invalid workflow grid."
            )

        items = []
        for raw_item in extracted["items"]:
            if not isinstance(raw_item, dict):
                continue
            affair_id = str(raw_item.get("affair_id") or "").strip()
            title = str(raw_item.get("title") or "").strip()
            if not affair_id or not title:
                continue
            open_from = str(raw_item.get("open_from") or "")
            if open_from not in {"listSent", "listDone"}:
                open_from = "listSent"
            href = urljoin(
                self.base_url,
                "collaboration/collaboration.do?"
                + urlencode(
                    {
                        "method": "summary",
                        "openFrom": open_from,
                        "affairId": affair_id,
                        "showTab": "true",
                    }
                ),
            )
            items.append(
                {
                    "index": len(items),
                    "affair_id": affair_id,
                    "title": title,
                    "status": str(raw_item.get("status") or ""),
                    "date": str(raw_item.get("date") or ""),
                    "date_basis": raw_item.get("date_basis", "collection_display_date"),
                    "category": str(raw_item.get("category") or ""),
                    "raw_text": str(raw_item.get("raw_text") or "")[:800],
                    "href": href,
                }
            )
        return {
            "source": "tracked_page_grid",
            "count": len(items),
            "total": extracted.get("total"),
            "page": extracted.get("page"),
            "items": items,
        }
    def _discover_pending_section_url(
        self,
        worker,
        *,
        timeout_seconds: float = 10,
    ) -> str:
        scope = self._scope_for(worker)
        if scope is not None and "pending_route" in scope:
            return scope["pending_route"]
        if not (scope is not None and scope.get("home_observed")
                and worker.page_url == self.base_url):
            worker.goto(self.base_url, timeout_seconds=remaining_seconds(30))
        check_read_deadline()
        deadline = time.monotonic() + remaining_seconds(max(timeout_seconds, 0.1))
        while time.monotonic() < deadline:
            check_read_deadline()
            if _looks_like_login_url(worker.page_url):
                raise SeeyonLoginRequired("The central OA session expired while opening the home page.")
            try:
                resources = worker.resource_urls()
            except Exception as exc:
                if not is_navigation_race(exc):
                    raise
                resources = []
            section_url = _find_section_resource_url(resources, "pendingSection")
            check_read_deadline()
            if section_url:
                route = _section_url_with_arguments(
                    section_url,
                    {"sectionBeanId": "pendingSection"},
                )
                if scope is not None:
                    scope["pending_route"] = route
                return route
            # Wake early on the projection finishing. The event itself grants
            # no authority: recheck login and the worker's same-origin resources.
            wait = min(remaining_seconds(0.25), deadline - time.monotonic())
            if wait <= 0:
                break
            wait_for_event = getattr(getattr(worker, "page", None), "wait_for_event", None)
            if callable(wait_for_event):
                from playwright.sync_api import TimeoutError as PlaywrightTimeout
                try:
                    wait_for_event("requestfinished", timeout=wait * 1000,
                                   predicate=lambda request: "doProjection" in request.url)
                except PlaywrightTimeout:
                    pass  # Event may already have fired before the waiter was installed.
            else:
                time.sleep(wait)
        check_read_deadline()
        raise SeeyonReadContractMismatch(
            "The OA home page did not expose the pending section contract in time."
        )

    @timed("oa.workflow_detail")
    def _render_workflow_detail(self, worker, *, collection: str, affair_id: str) -> tuple[dict, dict]:
        source_item = self._workflow_source(worker, collection=collection, affair_id=affair_id)
        return source_item, self._render_workflow_source_detail(worker, source_item)

    def _workflow_source(self, worker, *, collection: str, affair_id: str) -> dict:
        parsed = self._fetch_workflow_collection(worker, collection)
        matches = [item for item in parsed.get("items") or []
                   if str(item.get("affair_id") or "") == affair_id]
        if not matches:
            raise SeeyonReadContractMismatch(
                f"Workflow affair_id was not found in the current {collection} collection."
            )
        if len(matches) != 1:
            raise SeeyonReadContractMismatch("Ambiguous OA workflow identifier in this collection.")
        return matches[0]

    @timed("oa.detail_page")
    def _render_workflow_source_detail(self, worker, source_item: dict) -> dict:
        if source_item.get("category") == "会议":
            from agentbridge.adapters.seeyon_meeting_reply import meeting_target, _view, _snapshot, meeting_review
            target = meeting_target(self, source_item)
            target.update(_snapshot(_view(self, worker, target["meeting_id"]), target["meeting_id"], require_reply=False))
            review = meeting_review(target)
            return {"title": target["meeting"]["title"], "text": review["sections"][1]["text"],
                    "fields": [{"name": x["label"], "value": x["value"]} for x in review["fields"]],
                    "attachments": review["attachments"], "workflow": []}
        detail_url = str(source_item.get("href") or "")
        if not detail_url:
            raise SeeyonReadContractMismatch("The selected workflow does not expose a detail page.")
        if getattr(worker, "request_only", False) is True:
            with stage("oa.detail_browser_start"):
                worker.ensure_browser()
        try:
            snapshot = worker.rendered_snapshot(
                detail_url, settle_ms=0, include_frames=True, timeout_seconds=remaining_seconds(30),
                readiness={"kind": "oa_workflow_detail",
                           "affair_id": str(source_item.get("affair_id") or ""),
                           "title": str(source_item.get("title") or "")},
            )
        except ReadBudgetExceeded:
            raise
        except TimeoutError as exc:
            check_read_deadline()
            if _looks_like_login_url(worker.page_url):
                raise SeeyonLoginRequired(
                    "The central OA session expired while rendering workflow detail."
                ) from exc
            raise SeeyonReadContractMismatch(
                "The OA workflow detail did not expose stable, complete target materials in time."
            ) from exc
        check_read_deadline()
        return self._parse_workflow_detail_snapshot(worker, snapshot, detail_url)

    @timed("oa.detail_parse")
    def _parse_workflow_detail_snapshot(self, worker, snapshot: dict, detail_url: str) -> dict:
        final_url = str(snapshot.get("url") or detail_url)
        if _looks_like_login_url(final_url):
            raise SeeyonLoginRequired("The central OA session expired while rendering workflow detail.")
        html_parts = [str(snapshot.get("html") or "")]
        html_parts.extend(
            str(frame.get("html") or "")
            for frame in snapshot.get("frames") or []
            if isinstance(frame, dict)
        )
        parsed_detail = parse_oa_detail("\n".join(html_parts), base_url=final_url)
        page = getattr(worker, "page", None)
        frames = getattr(page, "frames", None)
        if isinstance(frames, (list, tuple)):
            main_frame = getattr(page, "main_frame", None)
            expected_frames = [frame for frame in frames if frame is not main_frame]
            captured_frames = [frame for frame in snapshot.get("frames") or []
                               if isinstance(frame, dict) and str(frame.get("html") or "").strip()]
            if len(expected_frames) > len(captured_frames):
                coverage = parsed_detail["_trusted_materials"]["completeness"]
                coverage["status"] = "incomplete"
                coverage["reasons"].append("detail_frame_unavailable")
        return parsed_detail

    def open_login(self, worker) -> None:
        worker.goto(self.base_url)

    def wait_for_login(
        self,
        worker,
        *,
        timeout_seconds: float = 120,
        poll_interval: float = 1,
    ) -> dict:
        self.open_login(worker)
        deadline = time.monotonic() + max(timeout_seconds, 1)
        last_error: Exception | None = None
        while time.monotonic() < deadline:
            try:
                templates = self.list_templates(worker)
            except (SeeyonLoginRequired, SeeyonSessionCheckUnavailable) as exc:
                last_error = exc
                time.sleep(max(poll_interval, 0.1))
                continue
            return {
                "templates": templates,
                "observed_principal_ref": _principal_from_title(worker.page_title),
                "page_url": worker.page_url,
            }
        raise SeeyonLoginRequired(
            str(last_error) if last_error else "Timed out waiting for the central OA login."
        )


def _find_section_resource_url(resource_urls: list[str], section_bean_id: str) -> str:
    for url in resource_urls:
        parsed = urlparse(str(url or ""))
        query = parse_qs(parsed.query, keep_blank_values=True)
        if query.get("managerName", [""])[0] != "sectionManager":
            continue
        if query.get("managerMethod", [""])[0] != "doProjection":
            continue
        arguments = _section_arguments(url)
        if arguments.get("sectionBeanId") == section_bean_id:
            return url
    return ""


def _section_arguments(url: str) -> dict:
    query = parse_qs(urlparse(str(url or "")).query, keep_blank_values=True)
    raw_arguments = query.get("arguments", ["{}"])[0] or "{}"
    try:
        arguments = json.loads(raw_arguments)
    except json.JSONDecodeError:
        return {}
    return arguments if isinstance(arguments, dict) else {}


def _section_url_with_arguments(url: str, updates: dict) -> str:
    parsed = urlparse(str(url or ""))
    query = parse_qs(parsed.query, keep_blank_values=True)
    arguments = _section_arguments(url)
    for key, value in updates.items():
        if value not in (None, ""):
            arguments[key] = str(value)
    query["arguments"] = [json.dumps(arguments, ensure_ascii=False, separators=(",", ":"))]
    return parsed._replace(query=urlencode(query, doseq=True)).geturl()


def _pending_action_source(
    parsed: dict, affair_id: str, validate_source: Callable[[dict], None] | None,
) -> dict:
    """Only an unambiguous live row may lead to a form or final material check."""
    rows = parsed.get("items") if isinstance(parsed, dict) else None
    if not isinstance(rows, list) or parsed.get("error"):
        raise SeeyonReadContractMismatch("Invalid OA pending source.")
    count, total, page = parsed.get("count"), parsed.get("total"), parsed.get("page")
    home = parsed.get("source") == "section_api"
    if ((count is not None and (type(count) is not int or count != len(rows)))
            or (total is not None and (type(total) is not int or total < len(rows)))
            or (not home and total is not None and total != len(rows))
            or (page is not None and (type(page) is not int or page not in (0, 1)))):
        raise SeeyonReadContractMismatch("Inconsistent OA pending source metadata.")

    # A visible row in the original section can prove presence when there is
    # no usable full-list route. Never use the prefix of an interrupted scan,
    # even if the row count matches after a failed first-page anchor recheck.
    evidence = parsed.get("query_evidence")
    if evidence is not None or parsed.get("source") == "pending_more_query":
        if not isinstance(evidence, dict):
            raise SeeyonReadContractMismatch("Missing OA pending pagination evidence.")
        unexpanded = (home and total is not None and total > len(rows)
                      and evidence.get("complete") is False
                      and evidence.get("completionReason") == "pending_full_list_unavailable")
        exhausted = (evidence.get("complete") is True and total == len(rows)
                     and evidence.get("completionReason") == "pending_source_exhausted"
                     and type(evidence.get("sourceQueryTotal")) is int
                     and evidence.get("sourceQueryTotal") == total)
        if not (unexpanded or exhausted):
            raise SeeyonReadContractMismatch("Unverified OA pending pagination.")

    by_id = {}
    for row in rows:
        key = row.get("affair_id") if isinstance(row, dict) else None
        if not isinstance(key, str) or not key.strip() or key != key.strip() or key in by_id:
            raise SeeyonReadContractMismatch("Invalid or duplicate OA pending identifier.")
        by_id[key] = row
    source = by_id.get(affair_id)
    if source is None:
        raise SeeyonReadContractMismatch("The workflow is no longer in the pending collection.")
    if not _supports_pending_category(source) or str(source.get("category") or "").strip() == "会议":
        raise SeeyonReadContractMismatch("The pending item is not a collaboration workflow.")
    if not isinstance(source.get("title"), str) or not source["title"].strip():
        raise SeeyonReadContractMismatch("Missing OA pending title.")
    if validate_source is not None:
        validate_source(source)
    return source


def _validated_collection(value) -> str:
    if not isinstance(value, str) or value not in _WORKFLOW_COLLECTIONS:
        choices = ", ".join(sorted(_WORKFLOW_COLLECTIONS))
        raise ValueError(f"collection must be one of: {choices}")
    return value


def _validated_internal_collection(value) -> str:
    if not isinstance(value, str) or value not in _INTERNAL_WORKFLOW_COLLECTIONS:
        choices = ", ".join(sorted(_INTERNAL_WORKFLOW_COLLECTIONS))
        raise ValueError(f"internal collection must be one of: {choices}")
    return value


def _validated_identifier(value, name: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 256:
        raise ValueError(f"{name} must be a non-empty string of at most 256 characters")
    if any(ord(character) < 32 for character in value):
        raise ValueError(f"{name} must not contain control characters")
    return value


def _validated_optional_string(value, name: str, *, maximum: int) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    if len(value) > maximum:
        raise ValueError(f"{name} must be at most {maximum} characters")
    return value.strip()


def _validated_optional_date(value, name: str) -> date | None:
    if value in (None, ""):
        return None
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a YYYY-MM-DD string")
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%d").date()
    except ValueError as exc:
        raise ValueError(f"{name} must be a valid YYYY-MM-DD date") from exc


def _workflow_item_date(value) -> date | None:
    matches = re.findall(r"(?<!\d)(\d{4})-(\d{2})-(\d{2})(?!\d)", str(value or ""))
    if len(matches) != 1:
        return None
    try:
        return date(*map(int, matches[0]))
    except ValueError:
        return None


def _validated_integer(value, name: str, *, default: int, minimum: int, maximum: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    if value < minimum or value > maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return value


def _public_workflow_item(item: dict, collection: str) -> dict:
    public = {
        "affair_id": str(item.get("affair_id") or ""),
        "title": _public_text(item.get("title")),
    }
    if collection == "pending":
        public.update(
            {
                "sender": _public_text(item.get("sender")),
                "date": _public_text(item.get("date")),
                "category": _public_text(item.get("category")),
                "read": item.get("read") if type(item.get("read")) is bool else None,
            }
        )
    else:
        public.update(
            {
                "status": _public_text(item.get("status")),
                "date": _public_text(item.get("date")),
                "category": _public_text(item.get("category")),
            }
        )
    # Only a typed fact supplied by an authoritative collection may exclude
    # a work item. Legacy OA pages do not always carry such a fact.
    if collection in {"done", "sent"} and type(item.get("is_automatic")) is bool:
        public["is_automatic"] = item["is_automatic"]
    return public


def _public_opinions(value) -> list[dict]:
    opinions = []
    for item in value or []:
        if not isinstance(item, dict):
            continue
        public = {
            key: _public_text(item.get(key))
            for key in ("text", "handler", "opinion", "time")
            if item.get(key) not in (None, "")
        }
        if public:
            opinions.append(public)
    return opinions


def _public_text(value) -> str:
    text = re.sub(r"&nbsp;?", " ", str(value or ""), flags=re.IGNORECASE)
    text = unescape(text).replace("\xa0", " ")
    return re.sub(r"\s+", " ", text).strip()


def _looks_like_login_url(url: str) -> bool:
    lowered = url.lower()
    return any(marker in lowered for marker in ("/login", "login.do", "method=login"))


def _looks_like_login_html(value: str) -> bool:
    detector = _LoginFormDetector()
    try:
        detector.feed(str(value or "")[:262_144])
    except Exception:
        return False
    return detector.has_username and detector.has_password


_META_REFRESH_URL_PATTERN = re.compile(
    r"(?:^|;)\s*url\s*=\s*(?:'([^']*)'|\"([^\"]*)\"|([^\s;]+))",
    re.IGNORECASE,
)


def _resolve_same_origin_url(base_url: str, target: str, origin: str) -> str | None:
    if not target or "\\" in target or any(ord(char) < 32 for char in target):
        return None
    parsed = urlparse(target)
    if (parsed.scheme or target.startswith("//")) and not parsed.netloc:
        return None
    resolved = urljoin(base_url, target)
    resolved_parsed = urlparse(resolved)
    if (
        resolved_parsed.username is not None
        or f"{resolved_parsed.scheme}://{resolved_parsed.netloc.lower()}" != origin
    ):
        return None
    return resolved


def _confirmed_home_login(response: dict, origin: str, status: int) -> str | None:
    try:
        response_url = str(response.get("url") or "")
        page = urlparse(response_url)
        if page.username is not None or f"{page.scheme}://{page.netloc.lower()}" != origin:
            return None
        if status in _REDIRECT_STATUSES:
            resolved = _resolve_same_origin_url(
                response_url, str(response.get("location") or ""), origin
            )
            if resolved and _is_oa_login_endpoint(resolved, origin):
                return "oa_login_redirect"
        media_type = str(response.get("content_type") or "").split(";", 1)[0].strip().lower()
        if 200 <= status < 300 and media_type == "text/html":
            body = response.get("body")
            if isinstance(body, bytes):
                detector = _OALoginFormDetector(response_url, origin)
                detector.feed(body[:262_144].decode("utf-8", errors="replace"))
                if detector.found:
                    return "oa_login_form"
                if detector.meta_refresh_found:
                    return "oa_login_meta_refresh"
    except (AssertionError, ValueError):
        # A malformed Location or HTML is not evidence of expiry.
        return None
    return None


def _is_oa_login_endpoint(url: str, origin: str) -> bool:
    target = urlparse(url)
    if target.username is not None or f"{target.scheme}://{target.netloc.lower()}" != origin:
        return False
    query = parse_qs(target.query, keep_blank_values=True)
    methods = query.get("method", [])
    if target.path == "/seeyon/login.do":
        return methods in ([], ["login"])
    if target.path == "/seeyon/index.jsp":
        return True
    if target.path == "/seeyon/main.do":
        if methods in (["login"], ["index"]):
            return True
        if methods == ["main"] and query.get("loginPortal", []) == ["1"]:
            return True
    return False


class _OALoginFormDetector(HTMLParser):
    """Require the OA login fields in the same form or an OA login meta refresh."""

    def __init__(self, page_url: str, origin: str) -> None:
        super().__init__()
        self._page_url = page_url
        self._origin = origin
        self._form: tuple[bool, bool] | None = None
        self._inert_tags = 0
        self._found_form = False
        self._found_meta_refresh = False
        self._in_title = False
        self._title: list[str] = []

    @property
    def found(self) -> bool:
        return self._found_form and not _principal_from_title("".join(self._title)[:512])

    @property
    def meta_refresh_found(self) -> bool:
        return self._found_meta_refresh and not _principal_from_title("".join(self._title)[:512])

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"template", "noscript"}:
            self._inert_tags += 1
        if self._inert_tags:
            return
        values = dict(attrs)
        if tag == "title":
            self._in_title = True
        elif tag == "meta":
            if "hidden" in values or "inert" in values:
                return
            http_equiv = str(values.get("http-equiv") or "").strip().lower()
            if http_equiv == "refresh":
                content = str(values.get("content") or "")
                match = _META_REFRESH_URL_PATTERN.search(content)
                if match is not None:
                    target = next((group for group in match.groups() if group is not None), "").strip()
                    resolved = _resolve_same_origin_url(self._page_url, target, self._origin)
                    if resolved and _is_oa_login_endpoint(resolved, self._origin):
                        self._found_meta_refresh = True
        elif tag == "form":
            self._form = None
            if "hidden" in values or "inert" in values:
                return
            action = values.get("action") or ""
            if not action or _is_oa_login_endpoint(urljoin(self._page_url, action), self._origin):
                self._form = (False, False)
        elif tag == "input" and self._form is not None and "hidden" not in values:
            names = {str(values.get(key) or "").lower() for key in ("name", "id")}
            kind = str(values.get("type") or "").lower()
            username, password = self._form
            if kind == "password":
                password = password or bool({"login_password1", "login_password"} & names)
            elif kind in {"", "text"}:
                username = username or "login_username" in names
            self._form = (username, password)

    def handle_endtag(self, tag: str) -> None:
        if self._inert_tags:
            if tag in {"template", "noscript"}:
                self._inert_tags -= 1
        elif tag == "title":
            self._in_title = False
        elif tag == "form" and self._form is not None:
            self._found_form = self._found_form or all(self._form)
            self._form = None

    def handle_data(self, data: str) -> None:
        if self._in_title and not self._inert_tags:
            self._title.append(data)


def _safe_response_diagnostics(response: dict) -> str:
    status = int(response.get("status") or 0)
    media_type = str(response.get("content_type") or "unknown")
    media_type = media_type.split(";", 1)[0].strip().lower()
    media_type = re.sub(r"[^a-z0-9.+/-]", "_", media_type)[:80] or "unknown"
    try:
        elapsed_ms = max(0, int(response.get("elapsed_ms") or 0))
    except (TypeError, ValueError):
        elapsed_ms = 0
    return f"HTTP {status}, content_type={media_type}, elapsed_ms={elapsed_ms}"


def _safe_exception_code(exc: Exception) -> str:
    value = re.sub(r"[^A-Z0-9_.-]", "_", exc.__class__.__name__.upper())[:80]
    return value or "REQUEST_ERROR"


class _LoginFormDetector(HTMLParser):
    _USERNAME_NAMES = {"login_username", "loginname", "username"}
    _PASSWORD_NAMES = {"login_password1", "login_password", "password", "pwd"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.has_username = False
        self.has_password = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "input":
            return
        values = {
            str(name or "").lower(): str(value or "").strip()
            for name, value in attrs
        }
        input_type = values.get("type", "").lower()
        field_name = (values.get("name") or values.get("id") or "").lower()
        autocomplete = values.get("autocomplete", "").lower()
        if input_type == "password" or field_name in self._PASSWORD_NAMES:
            self.has_password = True
        if (
            field_name in self._USERNAME_NAMES
            or autocomplete == "username"
            or input_type == "text"
        ):
            self.has_username = True


def _principal_from_title(title: str) -> str | None:
    match = re.search(r",\s*([^,]+?)\s*,\s*您好", title or "")
    return match.group(1).strip() if match else None


def _find_visible(frames: list, selectors: tuple[str, ...]):
    for frame in frames:
        for selector in selectors:
            locator = frame.locator(selector)
            count = locator.count()
            for index in range(count):
                candidate = locator.nth(index)
                if candidate.is_visible():
                    return candidate
    return None


def _find_login_form(frames: list):
    for frame in frames:
        username_locator = _find_visible([frame], _USERNAME_SELECTORS)
        password_locator = _find_visible([frame], _PASSWORD_SELECTORS)
        if username_locator is not None and password_locator is not None:
            return frame, username_locator, password_locator
    return None, None, None


def _has_visible(frame, selectors: tuple[str, ...]) -> bool:
    return _find_visible([frame], selectors) is not None


def _has_visible_any(frames: list, selectors: tuple[str, ...]) -> bool:
    for frame in frames:
        try:
            if _has_visible(frame, selectors):
                return True
        except Exception:
            continue
    return False


def _visible_login_error_text(frames: list) -> str | None:
    for frame in frames:
        for selector in _LOGIN_ERROR_SELECTORS:
            try:
                locator = frame.locator(selector)
                count = locator.count()
            except Exception:
                continue
            for index in range(count):
                try:
                    candidate = locator.nth(index)
                    if not candidate.is_visible():
                        continue
                    if callable(getattr(candidate, "inner_text", None)):
                        text = candidate.inner_text()
                    elif callable(getattr(candidate, "text_content", None)):
                        text = candidate.text_content()
                    else:
                        text = ""
                    cleaned = str(text or "").strip()
                    if cleaned:
                        return cleaned[:200]
                except Exception:
                    continue
    return None
