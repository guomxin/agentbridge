"""Read the first tracked grid from its registered page without running scripts."""
from __future__ import annotations

import json
import re
from urllib.parse import parse_qs, urljoin, urlsplit

from agentbridge.adapters.seeyon_home import _join_app_url, _parse_html
from agentbridge.adapters.seeyon_read_transport import OaPageRequired, read_html, rejected_payload
from agentbridge.browser.read_budget import check_read_deadline


_MORE_LIST = re.compile(r"""["']?\bmoreList["']?\s*[:=]\s*""")
_IDENTIFIER = re.compile(r"-?[0-9]{1,20}")


def _unique_fields(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise OaPageRequired("Ambiguous OA tracked data")
    return values


def _payload(html):
    matches = []
    try:
        for node in _parse_html(html).descendants():
            if node.tag != "script" or "src" in node.attrs:
                continue
            script = "".join(node.text_parts)
            for match in _MORE_LIST.finditer(script):
                matches.append((script, match.end()))
                if len(matches) > 1:
                    raise OaPageRequired("Ambiguous OA tracked list")
        if not matches:
            raise OaPageRequired("Missing OA tracked list")
        script, start = matches[0]
        value, end = json.JSONDecoder(object_pairs_hook=_unique_fields).raw_decode(script, start)
        if not isinstance(value, dict) or not re.match(r"\s*(?:[,;})]|$)", script[end:]):
            raise OaPageRequired("Unexpected OA tracked list")
        return value
    except (AssertionError, ValueError, RecursionError):
        raise OaPageRequired("Invalid OA tracked data") from None


def _check_link(link, base_url, identifier):
    # The page links to listPending even for tracked items. Verify only the
    # source of the displayed ID. Never follow or expose a pending detail URL.
    if not isinstance(link, str) or not link:
        raise OaPageRequired("Missing OA tracked source")
    expected = urlsplit(urljoin(base_url, "collaboration/collaboration.do"))
    try:
        actual = urlsplit(_join_app_url(base_url, link))
        query = parse_qs(actual.query, keep_blank_values=True, strict_parsing=True, max_num_fields=4)
    except ValueError:
        raise OaPageRequired("Invalid OA tracked source") from None
    if actual[:3] != expected[:3] or actual.fragment or query != {
        "method": ["summary"], "openFrom": ["listPending"], "affairId": [identifier], "showTab": ["true"],
    }:
        raise OaPageRequired("OA tracked source changed")


def _text(row, key):
    value = row.get(key)
    if key == "currentNodesInfo" and value is None and key in row:
        return ""
    if not isinstance(value, str):
        raise OaPageRequired("Invalid OA tracked display field")
    return " ".join(value.split())


def _category(row):
    # The tracked grid adds a source suffix independently of the URL's
    # openFrom field. It is display text only, never evidence for navigation.
    state = row.get("state")
    if type(state) is not int or state not in {1, 2, 3, 4}:
        raise OaPageRequired("Unrecognized OA tracked source state")
    label = _text(row, "categoryLabel")
    if not label:
        raise OaPageRequired("Missing OA tracked category")
    source = {1: "待发", 2: "已发", 3: "待办", 4: "已办"}[state]
    if state == 3:
        sub, app = row.get("subState"), row.get("applicationCategoryKey")
        if any(v is not None and type(v) is not int for v in (sub, app)):
            raise OaPageRequired("Unrecognized OA tracked substate")
        if sub == 13 and app in {19, 20, 21}:
            source = "在办"
    return f"{label}({source})"


def read_tracked_list_http(worker, *, base_url):
    url = urljoin(base_url, "portalAffair/portalAffairController.do?method=moreTrack")
    payload = _payload(read_html(worker, url))
    check_read_deadline()
    if rejected_payload(payload):
        from agentbridge.adapters.seeyon_central import SeeyonReadContractMismatch
        raise SeeyonReadContractMismatch("OA rejected the tracked list read")
    page, size, total, pages = (payload.get(key) for key in ("page", "size", "total", "pages"))
    rows = payload.get("data")
    if (any(type(v) is not int or v < 0 for v in (page, size, total, pages))
            or page != 1 or not size or not isinstance(rows, list) or len(rows) != min(total, size)
            or (pages != (total + size - 1) // size and not (total == 0 and pages == 1))):
        raise OaPageRequired("Unexpected OA tracked pagination")
    items, seen = [], set()
    for row in rows:
        identifier = row.get("id") if isinstance(row, dict) else None
        if (not isinstance(identifier, str) or not _IDENTIFIER.fullmatch(identifier)
                or identifier in seen or row.get("openFrom") not in (None, "")):
            raise OaPageRequired("Invalid OA tracked identity")
        _check_link(row.get("link"), base_url, identifier)
        title = _text(row, "subject")
        if not title:
            raise OaPageRequired("Missing OA tracked title")
        seen.add(identifier)
        items.append({"affair_id": identifier, "title": title, "status": _text(row, "currentNodesInfo"),
                      "date": _text(row, "createDate"), "date_basis": "collection_display_date",
                      "category": _category(row)})
    check_read_deadline()
    return {"source": "tracked_page_grid", "transport": "central_http_session",
            "total": total, "page": page, "count": len(items), "items": items}
