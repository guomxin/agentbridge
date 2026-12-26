"""Read the active personal portal's declared data without running its scripts."""
from __future__ import annotations

from html import unescape
import json
import re
import time
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

from agentbridge.adapters.seeyon_home import _cell_text, _parse_html, parse_pending_projection
from agentbridge.adapters.seeyon_read_transport import (
    OaIdentityMismatch, OaPageRequired, _read, read_html, rejected_payload,
)

_ID = re.compile(r"-?[0-9]{1,20}")
_SPACE = re.compile(r"""(?:^|\s|;)vPortal\.spacesSummary\[['"](-?[0-9]{1,20})['"]\]\s*=\s*""")
_PORTAL_FIELDS = frozenset({
    "method", "showName", "random", "portalId", "themeId", "mls", "fsid", "fspath", "fstype", "menuSource",
})


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise OaPageRequired("Ambiguous OA portal data")
    return result


def _literal(text, offset):
    try:
        obj, end = json.JSONDecoder(object_pairs_hook=_unique).raw_decode(text, offset)
    except (ValueError, RecursionError):
        raise OaPageRequired("Unsupported OA portal data") from None
    if not re.match(r"\s*;", text[end:]):
        raise OaPageRequired("Unsupported OA portal assignment")
    return obj


def _property(text, name):
    matches = list(re.finditer(r"(?:^|\s|;)vPortal\." + name + r"\s*=\s*", text))
    if len(matches) != 1:
        raise OaPageRequired("Missing or ambiguous OA portal identity")
    return _literal(text, matches[0].end())


def _portal_url(main, html):
    try:
        paths = [urljoin(main, node.attr("src")) for node in _parse_html(html).descendants()
                 if node.tag == "script" and "vPortalData" in node.attr("src")]
        if len(paths) != 1:
            raise OaPageRequired("OA portal reference is ambiguous")
        parsed = urlsplit(paths[0])
        query = parse_qs(parsed.query, keep_blank_values=True, strict_parsing=True, max_num_fields=12)
    except (AssertionError, RecursionError, ValueError):
        raise OaPageRequired("Unsupported OA portal reference") from None
    if (parsed[:3] != urlsplit(main)[:3] or parsed.fragment or parsed.username or parsed.password
            or query.get("method") != ["vPortalData"] or set(query) != _PORTAL_FIELDS
            or any(len(v) != 1 for v in query.values())):
        raise OaPageRequired("Unrecognized OA portal reference")
    return paths[0]


def read_portal(worker, *, base_url):
    from agentbridge.adapters.seeyon_central import _principal_from_title

    main = urljoin(base_url, "main.do?method=main")
    data = read_html(worker, _portal_url(main, read_html(worker, main)))
    user = _property(data, "CurrentUser")
    title = _property(data, "pageTitle")
    if (not isinstance(user, dict) or not isinstance(user.get("name"), str)
            or not isinstance(title, str) or not _principal_from_title(title)):
        raise OaPageRequired("OA portal identity format changed")
    name = user["name"].strip()
    expected = getattr(worker, "expected_principal_ref", None)
    if name != _principal_from_title(title) or (expected and name != expected):
        raise OaIdentityMismatch("OA portal identity differs from the active session")
    return name, data


def _pending_layout(data):
    candidates = []
    for match in _SPACE.finditer(data):
        space = _literal(data, match.end())
        if not isinstance(space, dict) or space.get("spaceType") != "personal":
            continue
        if space.get("spaceId") != match[1] or not isinstance(space.get("portlets"), dict):
            raise OaPageRequired("Invalid OA personal space")
        for column in space["portlets"].values():
            if not isinstance(column, list):
                raise OaPageRequired("Unsupported OA portal column")
            for board in column:
                if not isinstance(board, dict) or not isinstance(board.get("sections"), list):
                    raise OaPageRequired("Unsupported OA portal board")
                for panel in board["sections"]:
                    if (isinstance(panel, dict) and panel.get("sbd") == "pendingSection"
                            and panel.get("ordinal") == "0"):
                        candidates.append((space, board, panel))
    if len(candidates) != 1:
        raise OaPageRequired("OA default pending section is ambiguous")
    space, board, panel = candidates[0]
    # Scope and sort always come from this portal. Only the observed default
    # grid uses this display layout. Other layouts keep page-based discovery.
    if (board.get("style") != "standard" or board.get("x") != "0" or board.get("sbt") != "0"
            or panel.get("aiSort") != "1" or panel.get("aiSortValue") != "0"
            or panel.get("r_ordinal") != "0" or panel.get("height") != "300"):
        raise OaPageRequired("Unverified OA pending layout")
    args = {"entityId": board.get("id"), "panelId": panel.get("id"),
            "sectionBeanId": "pendingSection", "b_s": board["style"], "bodyHeight": panel["height"]}
    for source, keys in (
        (space, ("spaceId", "spaceType", "ownerId")),
        (board, ("x", "y", "sbt", "sst", "b_t", "s_tsc", "s_tbc")),
        (panel, ("ordinal", "r_ordinal", "fadd", "bgc", "rf", "aiSort", "aiSortValue")),
    ):
        args.update({key: source.get(key) for key in keys})
    if (any(not isinstance(v, str) or len(v) > 256 for v in args.values())
            or any(not _ID.fullmatch(args[key]) for key in ("spaceId", "ownerId", "entityId", "panelId"))):
        raise OaPageRequired("Incomplete OA pending layout")
    return {**args, "xIndex": "0", "width": "6", "sprint": "", "sectionWidth": 530,
            "paramKeys": ["lineHeight", "aiSort", "aiSortValue", "setAiSort"],
            "paramValues": ["31", panel["aiSort"], panel["aiSortValue"], "0"], "pageLoad": True}


def _pending_projection(payload, base_url):
    from agentbridge.adapters.seeyon_pending_query import pending_item_href

    data = payload["Data"]
    rows, total, page = data.get("rows"), data.get("dataCount"), data.get("pageNo")
    if (not isinstance(rows, list) or type(page) is not int or page != 0
            or type(total) is not int or total < len(rows) or (not rows and total != 0)):
        raise OaPageRequired("Incomplete OA pending projection")
    ids = set()
    for row in rows:
        cells = row.get("cells") if isinstance(row, dict) else None
        if (not isinstance(cells, list) or not cells
                or any(not isinstance(cell, dict) for cell in cells)):
            raise OaPageRequired("Invalid OA pending cells")
        for cell in cells:
            if any(cell.get(key) is not None and not isinstance(cell[key], str)
                   for key in ("cellContentHTML", "cellContent", "alt", "title")):
                raise OaPageRequired("Invalid OA pending cell content")
        key = cells[0].get("id")
        if (not pending_item_href(base_url, key, cells[0].get("linkURL"), _cell_text(cells, 3))
                or key in ids):
            raise OaPageRequired("Invalid or duplicate OA pending row")
        ids.add(key)
    parsed = parse_pending_projection(payload, base_url=base_url)
    if (parsed["count"] != len(rows)
            or any(item["affair_id"] != row["cells"][0]["id"] or not unescape(item["title"]).strip()
                   for item, row in zip(parsed["items"], rows, strict=True))):
        raise OaPageRequired("Incomplete OA pending rows")
    for item, row in zip(parsed["items"], rows, strict=True):
        cell = row["cells"][0]
        # The legacy display flag also treats an unknown CSS class as read.
        # Only an explicit positive signal qualifies for a direct summary read.
        item["_read_confirmed"] = cell.get("className") == "AlreadyReadByCurrentUser"
        item["_pending_identity"] = {"body_type": cell.get("bodyType")}
    return parsed


def read_pending_http(worker, *, base_url, portal=None, verification=False):
    from agentbridge.adapters.seeyon_pending_query import (
        pending_more_params, read_pending_more_http, PendingQueryContractMismatch,
    )
    from agentbridge.adapters.seeyon_central import SeeyonReadContractMismatch

    if portal is None:
        _, portal = read_portal(worker, base_url=base_url)
    layout = _pending_layout(portal)
    query = urlencode({"method": "ajaxAction", "managerName": "sectionManager",
                       "t": str(int(time.time() * 1000)), "managerMethod": "doProjection",
                       "arguments": json.dumps(layout, ensure_ascii=False, separators=(",", ":"))})
    url = urljoin(base_url, "ajax.do?" + query)
    payload = _read(worker, url).get("json")
    if rejected_payload(payload) or (isinstance(payload, dict) and rejected_payload(payload.get("Data"))):
        raise SeeyonReadContractMismatch("OA rejected the pending projection")
    if not isinstance(payload, dict) or not isinstance(payload.get("Data"), dict):
        raise OaPageRequired("OA projection unavailable")
    try:
        params = pending_more_params(base_url=base_url, projection=payload, layout=layout)
    except PendingQueryContractMismatch as exc:
        if verification:
            raise SeeyonReadContractMismatch("Unverified OA pending readback scope") from exc
        raise OaPageRequired("Unsupported OA pending scope") from exc
    if (params["fragmentId"] != layout["entityId"] or params["ordinal"] != layout["ordinal"]
            or params["bigTitleIndex"] != layout["sbt"]):
        raise SeeyonReadContractMismatch("OA pending section binding changed")
    try:
        parsed = _pending_projection(payload, base_url)
    except OaPageRequired as exc:
        # An unsupported portal can require page discovery. Once its projection
        # arrives, invalid rows or counts cannot be discarded to infer absence.
        if verification:
            raise SeeyonReadContractMismatch("Invalid OA pending readback projection") from exc
        raise
    total = parsed["total"]
    if total == parsed["count"]:
        return parsed
    ids = [item["affair_id"] for item in parsed["items"]]
    full = read_pending_more_http(worker, base_url=base_url, params=params)
    if (full["total"] != total
            or [item["affair_id"] for item in full["items"][:len(ids)]] != ids):
        raise SeeyonReadContractMismatch("OA pending list changed during the read")
    return full
