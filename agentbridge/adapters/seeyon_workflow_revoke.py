from __future__ import annotations

from contextlib import nullcontext
import hashlib
import json
import re
import time
from typing import Any, Callable
from urllib.parse import parse_qs, urlencode, urljoin, urlparse

from agentbridge.adapters.seeyon_form_observation import observe_form
from agentbridge.adapters.seeyon_read_transport import (
    OaPageRequired, _read, fallback_to_page, read_manager_page, readback_context, rejected_payload, use_direct_reads,
)
from agentbridge.adapters.seeyon_submit_phases import pump_browser_events
from agentbridge.browser.central import CentralBrowserPageWorker, CentralBrowserWorker
from agentbridge.browser.read_budget import check_read_deadline, read_deadline_scope, remaining_ms


WORKFLOW_REVOKE_PREPARE_CAPABILITY = "oa.workflow.revoke.prepare"
WORKFLOW_REVOKE_CAPABILITY = "oa.workflow.revoke"
WORKFLOW_REVOKE_CONTRACT_VERSION = "seeyon-workflow-revoke-v1"

WORKFLOW_REVOKE_PREPARE_INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "affair_id": {"type": "string"},
        "repeal_comment": {"type": "string", "maxLength": 100},
        "input_submission_id": {"type": "string"},
    },
    "required": ["affair_id"],
    "additionalProperties": False,
}

WORKFLOW_REVOKE_INPUT_SCHEMA = {
    "type": "object",
    "properties": {"authorization_id": {"type": "string"}},
    "required": ["authorization_id"],
    "additionalProperties": False,
}

WORKFLOW_REVOKE_FIELD_CARD_SCHEMA = {
    "schema_version": "agentbridge.oa_workflow_revoke_fields.v1",
    "title": "填写流程撤销附言",
    "system": "致远 OA",
    "effect": "撤销一条已发流程并退回待发事项",
    "submit_label": "提交撤销附言",
    "notice": (
        "撤销是正式写操作，可能留下审计记录、通知当前处理人或触发表单业务逻辑。"
        "提交附言后还需在独立授权卡中核对目标流程；授权前不会执行撤销。"
    ),
    "fields": [
        {
            "name": "repeal_comment",
            "label": "撤销附言",
            "control": "textarea",
            "required": True,
            "max_length": 100,
            "rows": 4,
        }
    ],
}

_PAGE_SIZE = 100
_MAX_PAGES = 20
_OA_ID = re.compile(r"-?[0-9]{1,20}")

_COLLECTION_CONTRACTS = {
    "sent": {
        "method": "listSent",
        "grid_id": "listSent",
        "manager_method": "getSentList",
    },
    "wait_send": {
        "method": "listWaitSend",
        "grid_id": "listWaitSend",
        "manager_method": "getWaitSendList",
    },
}


class WorkflowRevokeContractMismatch(RuntimeError):
    pass


class WorkflowRevokeOutcomeUnknown(RuntimeError):
    pass


def prepare_workflow_revoke(adapter, worker, arguments: dict) -> dict:
    inputs = normalize_workflow_revoke_inputs(arguments)
    row, page = _resolve_collection_row(
        adapter,
        worker,
        collection="sent",
        affair_id=inputs["affair_id"],
    )
    _validate_revoke_target(row)
    _check_revoke_eligibility(page, row)
    target = _frozen_target(row)
    return {
        "plan": {
            "schema_version": "agentbridge.oa_workflow_revoke_plan.v1",
            "business_intent": "revoke_sent_workflow",
            "target": target,
            "action_contract": {
                "version": WORKFLOW_REVOKE_CONTRACT_VERSION,
                "fingerprint": workflow_revoke_contract_fingerprint(),
                "selection_policy": "exactly_one_affair_id",
                "execution_entry": "cancelWorkFlow",
                "commit_entry": "colManager.transRepal",
                "verification": [
                    "sent_disappearance",
                    "wait_send_same_identity",
                    "wait_send_revoked_state",
                ],
            },
            "exact_input": {"repeal_comment": inputs["repeal_comment"]},
            "preconditions": {
                "sent_target_resolved": True,
                "target_identity_complete": True,
                "flow_not_finished": True,
                "oa_revoke_precheck_passed": True,
                "native_revoke_entry_present": True,
            },
            "expected_effect": {
                "workflow_revoked": True,
                "revoked_count": 1,
                "verification": "sent_to_wait_send_revoked_transition",
            },
        },
        "summary": workflow_revoke_summary(target, inputs["repeal_comment"]),
    }


def revoke_workflow(
    adapter,
    worker,
    plan: dict,
    *,
    enter_commit_boundary: Callable[[], None],
    timeout_seconds: float = 75,
) -> dict:
    _validate_revoke_plan(plan)
    target = dict(plan["target"])
    affair_id = _bounded_identifier(target.get("affair_id"), "affair_id")
    comment = _bounded_text(
        plan.get("exact_input", {}).get("repeal_comment"),
        "repeal_comment",
        100,
    )
    row, page = _resolve_collection_row(
        adapter,
        worker,
        collection="sent",
        affair_id=affair_id,
        defer_page=True,
    )
    _assert_frozen_target(target, row)
    _validate_revoke_target(row)
    if page is None:
        # Detect stale approvals against the authoritative scan before paying
        # for a browser. A matching row still needs the native OA checks.
        page = _open_revoke_page(adapter, worker, row)
    with observe_form(adapter, page, "check", target=target):
        _check_revoke_eligibility(page, row)
    _select_exact_sent_row(page, row)
    dialog_frame = _open_revoke_dialog(page)
    _fill_revoke_comment(dialog_frame, comment)

    boundary_crossed = False
    with readback_context(worker) as readback_worker:
        enter_commit_boundary()
        boundary_crossed = True
        try:
            with observe_form(adapter, page, "revoke", target=target):
                _confirm_revoke_dialog(page)
                verification = _wait_for_revoke_readback(
                    adapter,
                    readback_worker,
                    target=target,
                    action_page=page,
                    timeout_seconds=timeout_seconds,
                )
            return {
                "schema_version": "agentbridge.oa_workflow_revoke_result.v1",
                "business_intent": "revoke_sent_workflow",
                "workflow_revoked": True,
                "revoked_count": 1,
                "target": {
                    "affair_id": affair_id,
                    "summary_id": target["summary_id"],
                    "process_id": target["process_id"],
                    "title": target["title"],
                },
                "verification": {
                    "confirmed": True,
                    "methods": [
                        "sent_disappearance",
                        "wait_send_same_identity",
                        "wait_send_revoked_state",
                    ],
                    "wait_send_state": verification,
                },
                "transport": "central_browser_session",
            }
        except WorkflowRevokeOutcomeUnknown:
            raise
        except BaseException as exc:
            if boundary_crossed:
                raise WorkflowRevokeOutcomeUnknown(
                    "The OA workflow revoke boundary was crossed, but verification failed."
                ) from exc
            raise


def normalize_workflow_revoke_inputs(arguments: dict) -> dict:
    if not isinstance(arguments, dict):
        raise ValueError("workflow revoke input must be an object")
    return {
        "affair_id": _bounded_identifier(arguments.get("affair_id"), "affair_id"),
        "repeal_comment": _bounded_text(
            arguments.get("repeal_comment"),
            "repeal_comment",
            100,
        ),
    }


def workflow_revoke_summary(target: dict, comment: str) -> dict:
    fields = [
        {"label": "事项", "value": str(target.get("title") or "")},
        {"label": "发起时间", "value": str(target.get("create_date") or "")},
        {"label": "当前待办人", "value": str(target.get("current_nodes") or "")},
        {"label": "撤销附言", "value": comment},
    ]
    return {
        "title": "撤销已发流程",
        "system": "致远 OA",
        "effect": "撤销后流程将终止当前流转并退回待发事项",
        "authorization_notice": (
            "授权后将立即执行一次撤销。该操作不可在 AgentBridge 中恢复，"
            "可能通知当前处理人并留下 OA 审计记录。"
        ),
        "authorize_label": "授权撤销流程",
        "fields": fields,
        "revoked_count": 1,
    }


def workflow_revoke_contract_fingerprint() -> str:
    contract = {
        "version": WORKFLOW_REVOKE_CONTRACT_VERSION,
        "selection_policy": "exactly_one_affair_id",
        "page_method": "listSent",
        "grid_manager_method": "getSentList",
        "execution_entry": "cancelWorkFlow",
        "dialog_method": "showRepealCommentDialog",
        "comment_limit": 100,
        "commit_entry": "colManager.transRepal",
        "verification": [
            "sent_disappearance",
            "wait_send_same_identity",
            "wait_send_revoked_state",
        ],
    }
    canonical = json.dumps(contract, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return f"sha256:{hashlib.sha256(canonical.encode('utf-8')).hexdigest()}"


def _resolve_collection_row(
    adapter,
    worker,
    *,
    collection: str,
    affair_id: str,
    required: bool = True,
    defer_page: bool = False,
):
    rows, page = _load_collection_rows(adapter, worker, collection=collection)
    matches = [row for row in rows if row.get("affair_id") == affair_id]
    if len(matches) == 1:
        if required and collection == "sent" and page is None and not defer_page:
            # Only the eligibility checks and the native action need the grid.
            # A post-commit observation must never navigate the action page.
            _validate_revoke_target(matches[0])
            page = _open_revoke_page(adapter, worker, matches[0])
        return matches[0], page
    if not matches and not required:
        return None, page
    if not matches:
        raise WorkflowRevokeContractMismatch(
            f"The OA affair_id was not found in the {collection} collection."
        )
    raise WorkflowRevokeContractMismatch(
        f"The OA affair_id was not unique in the {collection} collection."
    )


def _load_collection_rows(adapter, worker, *, collection: str):
    """Return a complete, fresh collection or fail. Never splice two transports."""
    try:
        contract = _COLLECTION_CONTRACTS[collection]
    except KeyError as exc:
        raise ValueError(f"unsupported revoke collection: {collection}") from exc
    adapter.list_templates(worker)
    direct = use_direct_reads(worker) or isinstance(worker, (CentralBrowserWorker, CentralBrowserPageWorker))
    if direct:
        def fetch(number):
            return read_manager_page(
                worker, base_url=adapter.base_url, manager="colManager", method=contract["manager_method"],
                arguments=[{"page": number, "size": _PAGE_SIZE}, {"dumpData": "false"}],
            )

        with read_deadline_scope(time.monotonic() + 20):
            try:
                first = fetch(1)
            except OaPageRequired:
                if getattr(worker, "request_only", False) is True:
                    fallback_to_page(worker)
            else:
                try:
                    return _scan_collection(first, fetch, collection), None
                except (OaPageRequired, WorkflowRevokeContractMismatch) as exc:
                    discard = getattr(worker, "reject_last_response", None)
                    if callable(discard):
                        discard()
                    raise WorkflowRevokeContractMismatch(
                        f"The OA {collection} collection was incomplete or changed during the read."
                    ) from exc

    page = _open_collection_page(adapter, worker, collection)

    def fetch_grid(number):
        args = {"manager_method": contract["manager_method"], "page_size": _PAGE_SIZE, "max_pages": _MAX_PAGES}
        if number != 1:
            args["page"] = number
        if direct:
            args["timeout_ms"] = remaining_ms(8000)
        try:
            return page.evaluate(_LOAD_COLLECTION_ROWS_SCRIPT, args)
        except Exception as exc:
            raise WorkflowRevokeContractMismatch(f"Could not read the OA {collection} grid.") from exc

    with read_deadline_scope(time.monotonic() + 20):
        first = fetch_grid(1)
        if not direct and isinstance(first, list):
            # Older page-only workers supply a fully materialized collection.
            # A bare list cannot prove absence for an empty collection.
            if not first or len(first) > _PAGE_SIZE * _MAX_PAGES or any(not isinstance(row, dict) for row in first):
                raise WorkflowRevokeContractMismatch("Invalid OA collection rows.")
            rows = [_normalize_collection_row(row) for row in first]
            ids = {row["affair_id"] for row in rows}
            if not all(ids) or len(ids) != len(rows):
                raise WorkflowRevokeContractMismatch("Invalid OA collection identities.")
            return rows, page
        return _scan_collection(first, fetch_grid, collection), page


def _open_collection_page(adapter, worker, collection):
    if getattr(worker, "request_only", False) is True:
        worker.ensure_browser()
    contract = _COLLECTION_CONTRACTS[collection]
    page_url = urljoin(
        adapter.base_url,
        f"collaboration/collaboration.do?method={contract['method']}",
    )
    page = worker.goto(page_url, timeout_seconds=60)
    try:
        actual, expected = urlparse(page.url), urlparse(page_url)
        if actual[:3] != expected[:3] or parse_qs(actual.query).get("method") != [contract["method"]]:
            raise WorkflowRevokeContractMismatch("Unexpected OA collection page.")
        page.wait_for_function(
            "() => typeof window.colManager === 'function' "
            "&& typeof window.CallerResponder === 'function' "
            "&& window.grid && window.grid.grid",
            timeout=remaining_ms(20000),
        )
    except Exception as exc:
        raise WorkflowRevokeContractMismatch(
            f"The OA {collection} list no longer matches the registered grid contract."
        ) from exc
    return page


def _scan_collection(first, fetch, collection):
    def validate(payload, number):
        check_read_deadline()
        if (not isinstance(payload, dict) or rejected_payload(payload)
                or payload.get("success", True) is not True
                or str(payload.get("code", "0")) not in ("0", "200")
                or any(type(payload.get(key)) is not int for key in ("total", "pages", "page", "size"))):
            raise WorkflowRevokeContractMismatch("Missing OA collection metadata.")
        total, pages = payload["total"], payload["pages"]
        data = payload.get("data")
        if (payload["page"] != number or payload["size"] != _PAGE_SIZE
                or not 0 <= total <= _MAX_PAGES * _PAGE_SIZE
                or (pages != (total + _PAGE_SIZE - 1) // _PAGE_SIZE and not (total == 0 and pages == 1))
                or not isinstance(data, list)
                or len(data) != min(_PAGE_SIZE, total - (number - 1) * _PAGE_SIZE)):
            raise WorkflowRevokeContractMismatch("Invalid OA collection coverage.")
        return (total, pages), [_checked_collection_row(row, collection) for row in data]

    metadata, anchor = validate(first, 1)
    total, pages = metadata
    rows = list(anchor)
    for number in range(2, pages + 1):
        check_read_deadline()
        current, batch = validate(fetch(number), number)
        if current != metadata:
            raise WorkflowRevokeContractMismatch("OA collection changed during pagination.")
        rows.extend(batch)
    if len(rows) != total or len({row["affair_id"] for row in rows}) != total:
        raise WorkflowRevokeContractMismatch("Incomplete or duplicate OA collection identities.")
    check_read_deadline()
    if validate(fetch(1), 1) != (metadata, anchor):
        raise WorkflowRevokeContractMismatch("OA collection ordering or identity changed.")
    return rows


def _checked_collection_row(row, collection):
    if (not isinstance(row, dict) or not isinstance(row.get("subject"), str) or not row["subject"].strip()
            or type(row.get("flowFinished")) is not bool
            or any(type(row.get(key)) is not int for key in ("state", "subState", "summaryState", "affairState"))):
        raise WorkflowRevokeContractMismatch("Invalid OA collection state.")
    for name in ("affairId", "summaryId", "processId", "templeteId", "formAppId", "formRecordid"):
        if name in ("templeteId", "formAppId", "formRecordid") and row.get(name) in (None, ""):
            continue
        if collection == "wait_send" and name == "processId" and name in row and row[name] is None:
            continue
        if not isinstance(row.get(name), str) or not _OA_ID.fullmatch(row[name]):
            raise WorkflowRevokeContractMismatch("Invalid OA collection identity.")
    return _normalize_collection_row(row)


def _normalize_collection_row(row: dict) -> dict:
    def text(name: str) -> str:
        return str(row.get(name) or "").strip()

    return {
        "affair_id": text("affairId"),
        "summary_id": text("summaryId"),
        "process_id": text("processId"),
        "title": text("subject"),
        "create_date": text("createDate") or text("startDate"),
        "current_nodes": text("currentNodesInfo"),
        "body_type": text("bodyType"),
        "template_id": text("templeteId"),
        "form_app_id": text("formAppId"),
        "form_record_id": text("formRecordid"),
        "flow_finished": row.get("flowFinished") is True
        or text("flowFinished").lower() == "true",
        "state": _optional_int(row.get("state")),
        "sub_state": _optional_int(row.get("subState")),
        "sub_state_name": text("subStateName"),
        "summary_state": _optional_int(row.get("summaryState")),
        "affair_state": _optional_int(row.get("affairState")),
    }


def _validate_revoke_target(row: dict) -> None:
    for name in ("affair_id", "summary_id", "process_id", "title"):
        if not str(row.get(name) or "").strip():
            raise WorkflowRevokeContractMismatch(
                f"The OA sent row is missing its stable {name}."
            )
    if row.get("flow_finished"):
        raise WorkflowRevokeContractMismatch(
            "The OA workflow is already finished and cannot be revoked."
        )
    if row.get("summary_state") not in (None, 0):
        raise WorkflowRevokeContractMismatch(
            "The OA workflow is not in an active sent state."
        )


def _open_revoke_page(adapter, worker, row):
    """A direct denial can stop here. Only the native page can establish eligibility."""
    principal = getattr(worker, "expected_principal_ref", None)
    if (isinstance(worker, CentralBrowserWorker) and worker.request_only is True
            and isinstance(principal, str) and principal.strip()):
        try:
            with read_deadline_scope(time.monotonic() + 10):
                _check_revoke_denial_http(worker, adapter.base_url, row)
        except OaPageRequired:
            fallback_to_page(worker)
        except Exception:
            worker.reject_last_response()
            raise
    return _open_collection_page(adapter, worker, "sent")


def _check_revoke_denial_http(worker, base_url, row):
    # Only server identities from the complete sent scan are used here.
    checks = (
        ("secretAjaxManager", "checkUserSecretLevel", row["summary_id"]),
        ("colManager", "checkIsCanRepeal", {"summaryId": row["summary_id"]}),
        ("portalAffairManager", "checkAffairValid", row["affair_id"]),
    )
    for manager, method, argument in checks:
        query = urlencode({"method": "ajaxAction", "managerName": manager, "rnd": str(time.time_ns() / 1e19)})
        body = urlencode({"managerMethod": method, "arguments": json.dumps([argument], separators=(",", ":"))})
        response = _read(worker, urljoin(base_url, "ajax.do?" + query), body=body)
        try:
            # An empty JSON string is a valid reply. An empty body is not.
            payload = json.loads(response.get("text"))
        except (TypeError, ValueError, RecursionError):
            raise OaPageRequired("Unsupported OA revoke check response.") from None
        if rejected_payload(payload):
            from agentbridge.adapters.seeyon_central import SeeyonLoginRequired, SeeyonReadContractMismatch
            if str(payload.get("code")) == "401":
                raise SeeyonLoginRequired("OA login required during a revoke check.", probe_status=401)
            raise SeeyonReadContractMismatch("OA denied the revoke check.")
        if method == "checkIsCanRepeal":
            if payload == {}:
                continue
            if (isinstance(payload, dict) and set(payload) <= {"msg", "isConfirm"}
                    and isinstance(payload.get("msg"), str) and payload["msg"].strip()):
                raise WorkflowRevokeContractMismatch("OA denied revocation of this workflow.")
        elif payload == "":
            continue
        elif isinstance(payload, str) and payload.strip():
            raise WorkflowRevokeContractMismatch("OA denied revocation of this workflow.")
        raise OaPageRequired("Unsupported OA revoke check response.")


def _check_revoke_eligibility(page, row: dict) -> None:
    try:
        result = page.evaluate(
            _REVOKE_PRECHECK_SCRIPT,
            {
                "affair_id": row["affair_id"],
                "summary_id": row["summary_id"],
            },
        )
    except Exception as exc:
        raise WorkflowRevokeContractMismatch(
            "The OA revoke eligibility contract could not be evaluated."
        ) from exc
    if not isinstance(result, dict) or result.get("ready") is not True:
        raise WorkflowRevokeContractMismatch(
            "The OA revoke entry or its eligibility checks are unavailable."
        )
    for key in ("secret_message", "repeal_message", "affair_message"):
        message = str(result.get(key) or "").strip()
        if message:
            raise WorkflowRevokeContractMismatch(message)


def _frozen_target(row: dict) -> dict:
    return {
        key: row.get(key)
        for key in (
            "affair_id",
            "summary_id",
            "process_id",
            "title",
            "create_date",
            "current_nodes",
            "body_type",
            "template_id",
            "form_app_id",
            "form_record_id",
            "summary_state",
        )
    }


def _assert_frozen_target(target: dict, row: dict) -> None:
    for name in (
        "affair_id",
        "summary_id",
        "process_id",
        "title",
        "body_type",
        "template_id",
        "form_app_id",
        "form_record_id",
    ):
        if str(target.get(name) or "") != str(row.get(name) or ""):
            raise WorkflowRevokeContractMismatch(
                f"The OA workflow {name} changed after revoke authorization."
            )


def _select_exact_sent_row(page, row: dict) -> None:
    try:
        result = page.evaluate(
            _SELECT_SENT_ROW_SCRIPT,
            {"affair_id": row["affair_id"], "subject": row["title"]},
        )
    except Exception as exc:
        raise WorkflowRevokeContractMismatch(
            "The authorized OA sent row could not be selected."
        ) from exc
    if not isinstance(result, dict) or result.get("selected") is not True:
        raise WorkflowRevokeContractMismatch(
            "The authorized OA sent row could not be selected uniquely."
        )


def _open_revoke_dialog(page):
    try:
        control = page.locator("#cancelWorkFlow_a")
        if control.count() != 1 or not control.is_visible():
            raise WorkflowRevokeContractMismatch(
                "The OA revoke control is not uniquely available."
            )
        control.click(timeout=10000)
    except WorkflowRevokeContractMismatch:
        raise
    except Exception as exc:
        raise WorkflowRevokeContractMismatch(
            "The OA revoke dialog could not be opened."
        ) from exc
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        for frame in list(page.frames):
            if "method=showRepealCommentDialog" not in str(frame.url or ""):
                continue
            try:
                if frame.locator("#comment").count() == 1:
                    return frame
            except Exception:
                continue
        page.wait_for_timeout(100)
    raise WorkflowRevokeContractMismatch(
        "OA did not open the registered revoke-comment dialog."
    )


def _fill_revoke_comment(dialog_frame, comment: str) -> None:
    try:
        control = dialog_frame.locator("#comment")
        if control.count() != 1:
            raise WorkflowRevokeContractMismatch(
                "The OA revoke-comment control is not unique."
            )
        control.fill(comment)
        if str(control.input_value() or "").strip() != comment:
            raise WorkflowRevokeContractMismatch(
                "The OA revoke comment did not match the authorized value."
            )
    except WorkflowRevokeContractMismatch:
        raise
    except Exception as exc:
        raise WorkflowRevokeContractMismatch(
            "The OA revoke comment could not be filled."
        ) from exc


def _confirm_revoke_dialog(page) -> None:
    try:
        result = page.evaluate(_CONFIRM_REVOKE_SCRIPT)
    except Exception as exc:
        raise WorkflowRevokeOutcomeUnknown(
            "The authorized OA revoke confirmation could not be activated."
        ) from exc
    if not isinstance(result, dict) or result.get("clicked") is not True:
        raise WorkflowRevokeOutcomeUnknown(
            "The OA revoke confirmation control was not uniquely identifiable."
        )


def _wait_for_revoke_readback(
    adapter,
    worker,
    *,
    target: dict,
    action_page=None,
    timeout_seconds: float,
) -> dict:
    deadline = time.monotonic() + max(timeout_seconds, 5)
    affair_id = str(target["affair_id"])
    last_observation: dict[str, Any] = {}
    scope = getattr(adapter, "capability_scope", None)
    while time.monotonic() < deadline:
        if action_page is not None:
            pump_browser_events(action_page)
        # The independent reader may share one template probe within this
        # observation. Never cache the business rows or a previous observation.
        with read_deadline_scope(deadline), (scope(worker) if callable(scope) else nullcontext()):
            sent_row, _ = _resolve_collection_row(
                adapter, worker, collection="sent", affair_id=affair_id, required=False,
            )
            wait_row = None
            if sent_row is None:
                wait_row, _ = _resolve_collection_row(
                    adapter, worker, collection="wait_send", affair_id=affair_id, required=False,
                )
            check_read_deadline()
        last_observation = {
            "sent_present": sent_row is not None,
            "wait_send_present": (wait_row is not None) if sent_row is None else None,
            "wait_send_state": wait_row.get("state") if wait_row else None,
            "wait_send_sub_state": wait_row.get("sub_state") if wait_row else None,
            "wait_send_sub_state_name": wait_row.get("sub_state_name") if wait_row else "",
        }
        if sent_row is None and wait_row is not None:
            _assert_revoked_wait_send_target(target, wait_row)
            return {
                "state": wait_row.get("state"),
                "sub_state": wait_row.get("sub_state"),
                "sub_state_name": wait_row.get("sub_state_name"),
            }
        time.sleep(0.8)
    raise WorkflowRevokeOutcomeUnknown(
        "The revoked workflow was not confirmed in both OA sent and wait-send collections. "
        f"Last observation: {json.dumps(last_observation, ensure_ascii=False, sort_keys=True)}"
    )


def _assert_revoked_wait_send_target(target: dict, wait_row: dict) -> None:
    for name in ("affair_id", "summary_id", "process_id", "title"):
        if not target.get(name) or target[name] != wait_row.get(name):
            raise WorkflowRevokeOutcomeUnknown(
                f"The OA wait-send revoke readback changed the frozen {name}."
            )
    for name in ("template_id", "form_app_id", "form_record_id"):
        if target.get(name) and target[name] != wait_row.get(name):
            raise WorkflowRevokeOutcomeUnknown("The OA wait-send item changed its form identity.")
    if (wait_row.get("state") != 2 or wait_row.get("sub_state") != 3
            or str(wait_row.get("sub_state_name") or "").strip() != "撤销"):
        raise WorkflowRevokeOutcomeUnknown(
            "The OA wait-send item did not expose the registered revoked state."
        )


def _validate_revoke_plan(plan: dict) -> None:
    if not isinstance(plan, dict) or plan.get("business_intent") != "revoke_sent_workflow":
        raise WorkflowRevokeContractMismatch(
            "The frozen plan is not a workflow revoke plan."
        )
    contract = plan.get("action_contract")
    if not isinstance(contract, dict) or any(
        (
            contract.get("version") != WORKFLOW_REVOKE_CONTRACT_VERSION,
            contract.get("fingerprint") != workflow_revoke_contract_fingerprint(),
        )
    ):
        raise WorkflowRevokeContractMismatch(
            "The workflow revoke contract changed after authorization."
        )
    target = plan.get("target")
    if not isinstance(target, dict):
        raise WorkflowRevokeContractMismatch("The frozen revoke target is missing.")
    _bounded_identifier(target.get("affair_id"), "affair_id")
    _bounded_identifier(target.get("summary_id"), "summary_id")
    _bounded_identifier(target.get("process_id"), "process_id")


def _bounded_identifier(value, name: str) -> str:
    if not isinstance(value, str):
        value = str(value or "")
    value = value.strip()
    if not value or len(value) > 256:
        raise ValueError(f"{name} must be a non-empty string of at most 256 characters")
    if any(ord(character) < 32 for character in value):
        raise ValueError(f"{name} must not contain control characters")
    return value


def _bounded_text(value, name: str, maximum: int) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    value = value.strip()
    if not value:
        raise ValueError(f"{name} must not be empty")
    if len(value) > maximum:
        raise ValueError(f"{name} must be at most {maximum} characters")
    if any(ord(character) < 32 and character not in "\r\n\t" for character in value):
        raise ValueError(f"{name} contains unsupported control characters")
    return value


def _optional_int(value) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


_LOAD_COLLECTION_ROWS_SCRIPT = r"""
async ({ manager_method, page_size, max_pages, page = 1, timeout_ms = 8000 }) => {
  if (typeof window.colManager !== 'function'
      || typeof window.CallerResponder !== 'function') {
    throw new Error('OA grid manager contract is missing');
  }
  const manager = new window.colManager();
  if (typeof manager[manager_method] !== 'function') {
    throw new Error('OA collection manager method is missing');
  }
  if (!Number.isInteger(page) || page < 1 || page > max_pages) {
    throw new Error('OA collection exceeds the registered page limit');
  }
  const payload = await new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error('OA collection read timed out')), timeout_ms);
    const responder = new window.CallerResponder();
    responder.success = value => { clearTimeout(timer); resolve(value); };
    responder.error = () => { clearTimeout(timer); reject(new Error('OA collection manager request failed')); };
    manager[manager_method](
      { page, size: page_size },
      { dumpData: 'false' },
      responder,
    );
  });
  if (!payload || typeof payload !== 'object' || Array.isArray(payload)) {
    throw new Error('OA collection metadata missing');
  }
  if (!('data' in payload) && Array.isArray(payload.rows)) {
    return {...payload, data: payload.rows};
  }
  return payload;
}
"""


_REVOKE_PRECHECK_SCRIPT = r"""
({ affair_id, summary_id }) => {
  const required = [
    'callBackendMethod',
    'cancelWorkFlow',
    'onBeforeWorkflowOperationValidate',
    'executeWorkflowBeforeEvent',
    'beforeSubmit',
  ];
  const missing = required.filter((name) => typeof window[name] !== 'function');
  if (missing.length) return { ready: false, missing };
  const secret = window.callBackendMethod(
    'secretAjaxManager',
    'checkUserSecretLevel',
    String(summary_id),
  );
  const repeal = window.callBackendMethod(
    'colManager',
    'checkIsCanRepeal',
    { summaryId: String(summary_id) },
  );
  const affair = window.callBackendMethod(
    'portalAffairManager',
    'checkAffairValid',
    String(affair_id),
  );
  // Do not transport downstream messages, which may contain private details.
  const denial = 'OA denied revocation of this workflow.';
  return {
    ready: true,
    secret_message: (Array.isArray(secret) ? secret.join(' ') : String(secret || '')).trim() ? denial : '',
    repeal_message: repeal?.msg != null ? denial : '',
    affair_message: String(affair || '').trim() ? denial : '',
  };
}
"""


_SELECT_SENT_ROW_SCRIPT = r"""
async ({ affair_id, subject }) => {
  if (!window.grid?.grid || typeof window.$ !== 'function') {
    throw new Error('OA sent grid is missing');
  }
  window.$('#listSent').ajaxgridLoad({ subject: String(subject), dumpData: 'false' });
  const deadline = Date.now() + 20000;
  let rows = [];
  while (Date.now() < deadline) {
    if (!window.grid.grid.loading) {
      rows = window.grid.grid.getPageRows();
      if (rows.some((row) => String(row.affairId || '') === String(affair_id))) break;
    }
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  const indexes = [];
  rows.forEach((row, index) => {
    if (String(row.affairId || '') === String(affair_id)) indexes.push(index);
  });
  if (indexes.length !== 1) return { selected: false, matches: indexes.length };
  const index = indexes[0];
  const checkboxes = Array.from(document.querySelectorAll('input[gridrowcheckbox][row]'));
  for (const checkbox of checkboxes) {
    const shouldSelect = String(checkbox.getAttribute('row')) === String(index);
    if (checkbox.checked !== shouldSelect) checkbox.click();
  }
  const selected = window.grid.grid.getSelectRows();
  return {
    selected: selected.length === 1
      && String(selected[0].affairId || '') === String(affair_id),
    matches: indexes.length,
  };
}
"""


_CONFIRM_REVOKE_SCRIPT = r"""
() => {
  const visible = (element) => {
    const style = getComputedStyle(element);
    const rect = element.getBoundingClientRect();
    return style.display !== 'none'
      && style.visibility !== 'hidden'
      && rect.width > 0
      && rect.height > 0;
  };
  const elements = Array.from(document.querySelectorAll(
    'button, a, [role="button"], input[type="button"], input[type="submit"]',
  ));
  const candidates = elements.filter((element) => {
    const label = String(element.value || element.textContent || '').replace(/\s+/g, ' ').trim();
    return visible(element) && label === '确定';
  });
  if (candidates.length !== 1) {
    return { clicked: false, candidates: candidates.length };
  }
  candidates[0].click();
  return { clicked: true };
}
"""
