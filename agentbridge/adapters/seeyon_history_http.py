"""Fixed Seeyon Done/Sent reads shared by lists, reports and visibility checks."""
from __future__ import annotations

import re
import time

from agentbridge.adapters.seeyon_history_query import HISTORY_QUERY_PAGE_SIZE, read_filtered_history
from agentbridge.adapters.seeyon_read_transport import read_manager_page
from agentbridge.browser.read_budget import check_read_deadline, read_deadline_scope


def read_history_page_http(worker, *, base_url, method, filters, number):
    if method not in {"getDoneList", "getSentList"} or type(number) is not int or number < 1:
        raise ValueError("Invalid OA history page")
    with read_deadline_scope(time.monotonic() + 8):
        payload = read_manager_page(
            worker, base_url=base_url, manager="colManager", method=method,
            arguments=[{"page": number, "size": HISTORY_QUERY_PAGE_SIZE}, filters],
        )
        check_read_deadline()
    # Preserve exact downstream integer metadata for the caller's validation.
    return {**{key: payload.get(key) for key in ("total", "pages", "page", "size")},
            "items": payload["data"]}


def _clean(value):
    return " ".join(value.split()) if isinstance(value, str) else ""


def _done_identity(row):
    """Private evidence for one exact affair. Never coerce a rounded JSON number."""
    from agentbridge.adapters.seeyon_central import SeeyonReadContractMismatch

    identity = {}
    needs_detail = False
    for key, names in (
        ("summary_id", ("summaryId",)),
        ("process_id", ("processId",)),
        ("template_id", ("templeteId", "templateId")),
        ("form_app_id", ("formAppId",)),
        ("form_record_id", ("formRecordid", "formRecordId")),
    ):
        values = [row[name] for name in names if name in row]
        if any(value is not None and (not isinstance(value, str) or not re.fullmatch(r"-?[0-9]{1,20}", value))
               for value in values):
            raise SeeyonReadContractMismatch("Invalid OA done identity")
        if len(set(values)) > 1:
            raise SeeyonReadContractMismatch("Contradictory OA done identity")
        if names[0] not in row:
            needs_detail = True
        if values:
            identity[key] = values[0] or ""
    return {"identity": identity, "_identity_requires_detail": needs_detail}


def read_history_list_http(worker, *, base_url, collection, start_date, end_date, target_affair_id, date_fields):
    first_only = not (start_date or end_date or target_affair_id is not None)

    def read_page(method, filters, number, date_field, date_basis, deadline):
        with read_deadline_scope(deadline):
            result = read_history_page_http(worker, base_url=base_url, method=method,
                                            filters=filters, number=number)
        items = []
        for row in result["items"]:
            if (not isinstance(row, dict) or not isinstance(row.get("affairId"), str)
                    or not re.fullmatch(r"-?[0-9]{1,20}", row["affairId"])):
                items.append(None)  # Keep the row count and fail the scanner's identity check.
                continue
            stamp, basis = _clean(row.get(date_field)), date_basis
            if first_only and not stamp:
                basis = "unknown"
                for field in date_fields:
                    stamp = _clean(row.get(field["abbr"]))
                    if stamp:
                        basis = field["basis"]
                        break
            items.append({
                "affair_id": row["affairId"], "title": _clean(row.get("subject")),
                "date": stamp, "date_basis": basis,
                "status": _clean(row.get("currentNodesInfo")),
                "category": _clean(row.get("category")),
                "sender": "" if first_only and collection == "sent" else _clean(row.get("startMemberName")),
                "is_track": row.get("isTrack") is True,
            })
            if collection == "done" and row["affairId"] == target_affair_id:
                items[-1].update(_done_identity(row))
        return {**result, "items": items}

    return read_filtered_history(
        None, collection=collection, start_date=start_date, end_date=end_date,
        target_affair_id=target_affair_id, page_reader=read_page, first_page_only=first_only,
    )
