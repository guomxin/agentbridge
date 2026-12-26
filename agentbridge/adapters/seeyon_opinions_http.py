"""Public opinion projection only. Never supply approval materials or node permissions."""
from __future__ import annotations

import re
from urllib.parse import parse_qs, urljoin, urlsplit

from agentbridge.adapters.seeyon_home import _parse_html, _WORKFLOW_OPINION_RE
from agentbridge.adapters.seeyon_read_transport import OaPageRequired, _read, rejected_payload


_ID = re.compile(r"-?[0-9]{1,20}")
_REPLY_COUNT = re.compile(r"""\bvar\s+replyCounts\s*=\s*(['"])([0-9]{1,6})\1\s*;""")


def _mismatch(reason):
    from agentbridge.adapters.seeyon_central import SeeyonReadContractMismatch
    raise SeeyonReadContractMismatch(reason)


def _summary(html, base_url, affair_id, body_type):
    try:
        nodes = list(_parse_html(html).descendants())
    except (ValueError, AssertionError, RecursionError):
        raise OaPageRequired("Unsupported OA summary") from None

    def value(key):
        values = {n.attr("value") for n in nodes if n.tag == "input"
                  and key in (n.attr("id"), n.attr("name"))}
        if len(values) > 1:
            _mismatch("Conflicting OA summary identifiers")
        return next(iter(values), "")

    if value("affairId") != affair_id:
        _mismatch("OA summary does not match this workflow")
    summary = value("summaryId")
    if not _ID.fullmatch(summary) or not _ID.fullmatch(value("processId")):
        _mismatch("Missing OA summary identity")
    if value("bodyType") != body_type:
        raise OaPageRequired("Unsupported OA body")
    frames = [n.attr("src") for n in nodes if n.tag == "iframe" and n.attr("id") == "zwIframe"]
    if len(frames) != 1:
        raise OaPageRequired("OA body requires rendering")
    frame = urlsplit(urljoin(base_url, frames[0]))
    params = parse_qs(frame.query, keep_blank_values=True)
    if (frame[:3] != urlsplit(urljoin(base_url, "content/content.do"))[:3]
            or params.get("method") != ["index"]):
        raise OaPageRequired("Unsupported OA content frame")
    if params.get("moduleId") != [summary] or params.get("affairId", [affair_id]) != [affair_id]:
        _mismatch("OA body and summary refer to different workflows")
    counts = [count for n in nodes if n.tag == "script" and not n.attr("src")
              for _, count in _REPLY_COUNT.findall("".join(n.text_parts))]
    # Large lists can be rendered only in part, even on a single REST page.
    if len(counts) != 1 or not 1 <= int(counts[0]) <= 10:
        raise OaPageRequired("Unconfirmed OA opinion range")
    return summary, counts[0]


def _visible_opinions(payload, summary, count):
    if rejected_payload(payload) or (isinstance(payload, dict) and rejected_payload(payload.get("data"))):
        _mismatch("OA denied the opinion read")
    if not isinstance(payload, dict) or "code" not in payload:
        raise OaPageRequired("Unknown OA opinion response")
    if type(payload["code"]) is not int or payload["code"] != 0:
        _mismatch("OA rejected the opinion read")
    data = payload.get("data")
    if (not isinstance(data, dict) or data.get("currentHasNext") != "false"
            or data.get("forwardHasNext") != "false"
            or not isinstance(data.get("commentList"), list) or len(data["commentList"]) != int(count)
            or "commentSenderList" not in data):
        raise OaPageRequired("Incomplete OA opinions")
    senders = data["commentSenderList"]
    if senders is None:
        senders = []
    if not isinstance(senders, list) or len(senders) > 1:
        raise OaPageRequired("Unknown OA sender notes")
    opinions, seen = [], set()
    for items, kind in ((data["commentList"], 0), (senders, -1)):
        for row in items:
            if not isinstance(row, dict):
                raise OaPageRequired("Unknown OA comment")
            if type(row.get("moduleId")) is not int or str(row["moduleId"]) != summary:
                _mismatch("OA opinion belongs to a different summary")
            if (row.get("canView") is not True or row.get("hidden") is not False
                    or row.get("children") != [] or type(row.get("childrenCount")) is not int
                    or row["childrenCount"] != 0 or row.get("attachList") != []
                    or type(row.get("ctype")) is not int or row["ctype"] != kind
                    or row.get("content") != "" or row.get("extAtt2I18n") != ""
                    or type(row.get("id")) is not int or row["id"] in seen):
                raise OaPageRequired("Complex OA comment")
            seen.add(row["id"])
            opinion, action = row.get("extAtt1I18n"), row.get("extAtt3I18n")
            extra = row.get("escapedContent")
            # Sender notes and a blank temporary save are not rendered as decisions.
            if kind == -1 and opinion == action == "" and isinstance(extra, str) and not _WORKFLOW_OPINION_RE.search(extra):
                continue
            if kind == 0 and action == "暂存待办" and opinion == extra == "":
                continue
            name, stamp = row.get("createName"), row.get("createDateStr")
            if (kind != 0 or action != "" or opinion not in ("同意", "已阅") or extra not in ("", opinion)
                    or not isinstance(name, str) or not isinstance(stamp, str)):
                raise OaPageRequired("Nonstandard OA opinion")
            text = f"{name} {opinion} {stamp}"
            match = _WORKFLOW_OPINION_RE.fullmatch(text)
            if not match or len(text) > 1000 or match.groups() != (name, opinion, stamp):
                raise OaPageRequired("Unsupported OA opinion formatting")
            entry = {"text": text, **match.groupdict()}
            if entry not in opinions:
                opinions.append(entry)
    if not opinions:
        raise OaPageRequired("Unconfirmed empty OA opinion list")
    return opinions


def read_opinions_http(worker, *, base_url, collection, source):
    """Only called with a unique row of the current user's own collection."""
    from agentbridge.adapters.seeyon_pending_batch import pending_workflow

    body_type = {"standard_collaboration": "10", "efficiency_data": "10",
                 "weekly_report": "20"}.get(pending_workflow(source))
    affair_id = source["affair_id"]
    if (not body_type or not isinstance(affair_id, str) or not _ID.fullmatch(affair_id)
            or collection == "pending" and (source.get("read") is not True
                                            or source.get("_read_confirmed") is not True)):
        # No request was attempted. Keep the successful list's session renewals.
        return None
    origin = {"done": "listDone", "pending": "listPending"}.get(collection)
    url = source.get("href") or ""
    route = urlsplit(url)
    if (not origin or route[:3] != urlsplit(urljoin(base_url, "collaboration/collaboration.do"))[:3]
            or route.fragment or parse_qs(route.query, keep_blank_values=True) != {
                "affairId": [affair_id], "method": ["summary"], "openFrom": [origin], "showTab": ["true"]}):
        raise OaPageRequired("Unsupported OA opinion route")
    response = _read(worker, url)
    if response.get("url") != url:
        _mismatch("OA summary route changed")
    return _read_summary_opinions(worker, base_url, source, response.get("text") or "", body_type)


def _read_summary_opinions(worker, base_url, source, html, body_type):
    affair_id = source["affair_id"]
    summary, count = _summary(html, base_url, affair_id, body_type)
    expected = (source.get("_pending_identity") or {}).get("summary_id")
    if expected and expected != summary:
        _mismatch("OA summary changed after the pending list read")
    endpoint = urljoin(base_url, "rest/collPC/findSummaryComments")
    result = _read(worker, endpoint, body={
        "affairId": affair_id, "moduleId": summary, "forwardMember": "", "hideEmptyContent": "0",
        "isHistory": "false", "page": "1", "pageNo": "1", "pageSize": "500", "queryType": "0",
        "relatedToMe": "0", "replyCounts": count, "searchByKey": "",
    })
    if result.get("url") != endpoint:
        _mismatch("OA opinion route changed")
    return _visible_opinions(result.get("json"), summary, count)
