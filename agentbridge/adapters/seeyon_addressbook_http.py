"""Static readers for the same OA directory documents as the rendered adapter."""
from __future__ import annotations

from collections import defaultdict
import json
import re

from agentbridge.adapters.seeyon_home import _Node, _parse_html
from agentbridge.adapters.seeyon_read_transport import OaPageRequired


_ACCOUNT = re.compile(r"""\baccountId\s*=\s*['"](-?[0-9]{1,32})['"]""")
_IDENTIFIER = re.compile(r"-?[0-9]{1,32}")
_TREE_START = re.compile(r'\[\s*\{\s*"')
_CARD_ID = re.compile(r"""showV3XMemberCard\(['"]?([^'",)]+)""", re.I)
_LAST_PAGE = re.compile(r"""last\([^,]+,\s*['"]?([0-9]+)""")
_HIDDEN = re.compile(r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*(?:hidden|collapse))\b", re.I)
_GRID_LAYOUT = re.compile(r"\s*display\s*:\s*none\s*(?:;\s*width\s*:\s*[1-9]\d*(?:px|%)\s*)?;?\s*", re.I)
_CELL_LAYOUT = re.compile(r"\s*text-align\s*:\s*(?:left|center|right)\s*;\s*width\s*:\s*[1-9]\d*px\s*;?\s*", re.I)


def _clean(value: str) -> str:
    return " ".join(value.split())


def _document(html: str) -> list[_Node]:
    try:
        return list(_parse_html(html).descendants())
    except (AssertionError, ValueError, RecursionError):
        raise OaPageRequired("OA address book document changed.") from None


def _scripts(nodes: list[_Node]):
    for node in nodes:
        if node.tag == "script" and not node.attr("src"):
            yield "".join(node.text_parts)


def directory_account(html: str) -> str:
    # The initial field is empty. Only the fixed numeric assignment is read.
    nodes = _document(html)
    fields = [n for n in nodes if n.tag == "input" and n.attr("id") == "accountId"]
    values = [value for script in _scripts(nodes) for value in _ACCOUNT.findall(script)]
    if len(fields) != 1 or len(values) != 1 or fields[0].attr("value").strip() not in ("", values[0]):
        raise OaPageRequired("OA address book account is ambiguous.")
    return values[0]


def _tree_arrays(script: str):
    decoder = json.JSONDecoder()
    position = 0
    while match := _TREE_START.search(script, position):
        try:
            data, position = decoder.raw_decode(script, match.start())
        except (ValueError, RecursionError):
            position = match.end()
            continue
        if data and isinstance(data[0], dict) and {"id", "name"} <= data[0].keys():
            yield data


def directory_tree(html: str, *, root_ids: set[str], organization: bool = False) -> list[dict]:
    """Follow the page's parent order without copying internal department objects."""
    candidates = [data for script in _scripts(_document(html)) for data in _tree_arrays(script)]
    if len(candidates) != 1:
        raise OaPageRequired("OA address book tree is absent or ambiguous.")
    data = candidates[0]
    nodes = {}
    children = defaultdict(list)
    for entry in data:
        if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
            raise OaPageRequired("OA address book tree node changed.")
        identifier = str(entry.get("id"))
        name = _clean(entry["name"])
        if not _IDENTIFIER.fullmatch(identifier) or identifier in nodes or not name:
            raise OaPageRequired("OA address book tree identity changed.")
        parent = "" if identifier in root_ids else str(entry.get("parentId"))
        if identifier not in root_ids and not _IDENTIFIER.fullmatch(parent):
            raise OaPageRequired("OA address book tree parent changed.")
        children[parent].append(identifier)
        nodes[identifier] = {"id": identifier, "parent_id": parent, "name": name, "path": []}
    if len(children[""]) != 1 or (organization and not any("v3xOrgDepartment" in row for row in data)):
        raise OaPageRequired("OA address book tree root changed.")
    ordered = []
    stack = list(children[""])
    while stack:
        identifier = stack.pop()
        descendants = children.get(identifier, [])
        ordered.append({**nodes[identifier], "has_children": bool(descendants)})
        stack.extend(reversed(descendants))
    if len(ordered) != len(nodes):
        raise OaPageRequired("OA address book tree is disconnected.")
    return ordered


def _hidden(node: _Node) -> bool:
    return (node.tag in {"script", "style", "head", "input", "noscript", "template", "textarea", "select"}
            or "hidden" in node.attrs or node.attr("aria-hidden").lower() == "true"
            or bool(_HIDDEN.search(node.attr("style"))) or node.has_class("hidden"))


def _visible_nodes(node: _Node):
    if not _hidden(node):
        yield node
        for child in node.children:
            yield from _visible_nodes(child)


def _visible_text(node: _Node) -> str:
    if _hidden(node):
        return ""
    text = "".join(item if isinstance(item, str) else _visible_text(item) for item in node.content)
    return " " + text + " " if node.tag in {"div", "br", "p", "tr", "td", "th", "li"} else text


def _member_text(cell: _Node, *, name: bool) -> str:
    # No stylesheet or script runs here. Only accept the server's plain text
    # cells and known wrappers. Ambiguous markup requires rendered innerText.
    for node in _visible_nodes(cell):
        classes = node.attr("class").split()
        style = node.attr("style").strip()
        if node is cell and not classes and not style:
            continue
        if (node.tag == "div" and classes in (["sort"], ["cursor-hand", "sort"])
                and (not style or _CELL_LAYOUT.fullmatch(style))):
            continue
        if name and not style and (
            (node.tag == "a" and classes in ([], ["defaulttitlecss", "div-float"]))
            or (node.tag == "span" and not classes)
            or (node.tag == "div" and classes == ["div-float-right"] and not node.text().strip())
        ):
            continue
        raise OaPageRequired("OA address book member visibility requires a rendered page.")
    return _clean(_visible_text(cell))


def _row_id(row: _Node) -> str:
    ids = set()
    for node in row.descendants():
        if node.tag == "input" and node.attr("name") == "id" and node.attr("value"):
            ids.add(node.attr("value").strip())
        if node.tag == "a":
            match = _CARD_ID.search(node.attr("href") + " " + node.attr("onclick"))
            if match:
                ids.add(match[1].strip())
    if len(ids) != 1 or not _IDENTIFIER.fullmatch(next(iter(ids))):
        raise OaPageRequired("OA address book member identity changed.")
    return ids.pop()


def directory_list(html: str, *, page_size: int) -> dict:
    # OA also appends a second HTML document for auxiliary controls.
    # Require a single, unambiguous member table pair in the same body.
    documents = _document(html)
    tables_by_id = ("hTablememberlist", "bTablememberlist")
    if any(sum(n.attr("id") == key for n in documents) != 1 for key in tables_by_id):
        raise OaPageRequired("OA address book member tables changed.")
    bodies = [n for n in documents if n.tag == "body"
              and any(v.attr("id") in tables_by_id for v in n.descendants())]
    if len(bodies) != 1:
        raise OaPageRequired("OA address book member document changed.")
    # OA hides the table wrapper until its layout script has run. Only
    # unwrap that grid, never a hidden row, cell or value inside it.
    grids = [n for n in bodies[0].descendants() if n.tag == "div" and n.has_class("mxtgrid")
             and {v.attr("id") for v in n.descendants() if v.tag == "table"} >= set(tables_by_id)]
    if grids:
        if len(grids) != 1 or grids[0].attr("class").split() != ["mxtgrid"]:
            raise OaPageRequired("OA address book grid layout changed.")
        style = grids[0].attr("style").strip()
        if style and not _GRID_LAYOUT.fullmatch(style):
            raise OaPageRequired("OA address book grid visibility changed.")
        if style:
            grids[0].attrs["style"] = _HIDDEN.sub("", style)
    nodes = list(_visible_nodes(bodies[0]))
    headings = [n for n in nodes if n.attr("id") == "hTablememberlist"]
    tables = [n for n in nodes if n.attr("id") == "bTablememberlist"]
    if len(headings) != 1 or len(tables) != 1:
        raise OaPageRequired("OA address book member tables changed.")
    headers = [_clean(_visible_text(cell)) for cell in headings[0].descendants() if cell.tag == "th"]
    labels = [label for label in headers if label]
    if "姓名" not in labels or len(labels) != len(set(labels)):
        raise OaPageRequired("OA address book column names changed.")
    rows = []
    identifiers = set()
    name_index = headers.index("姓名")
    for row in _visible_nodes(tables[0]):
        if row.tag != "tr":
            continue
        if row.attr("class").split() not in ([], ["erow"]) or row.attr("style").strip():
            raise OaPageRequired("OA address book member row visibility changed.")
        columns = [cell for cell in row.descendants() if cell.tag == "td"]
        cells = [_member_text(cell, name=i == name_index) for i, cell in enumerate(columns)]
        if not any(cells):
            continue
        if len(cells) != len(headers) or not cells[name_index]:
            raise OaPageRequired("OA address book member columns changed.")
        identifier = _row_id(row)
        if identifier in identifiers:
            raise OaPageRequired("OA address book member identity repeated.")
        identifiers.add(identifier)
        rows.append({"person_id": identifier, "values": dict(zip(headers, cells))})
    totals = re.findall(r"(?:共|总数)\s*([0-9]+)(?!\d|\s*页)", _visible_text(bodies[0]))
    last_links = [node.attr("href") for node in nodes if node.tag == "a" and "last(" in node.attr("href")]
    page_matches = [_LAST_PAGE.search(link) for link in last_links]
    if (len(set(totals)) > 1 or any(len(value) > 10 for value in totals)
            or any(not match or len(match[1]) > 10 for match in page_matches)
            or len({match[1] for match in page_matches}) > 1):
        raise OaPageRequired("OA address book page information changed.")
    total = int(totals[0]) if totals else None
    pages = int(page_matches[0][1]) if page_matches else int(bool(rows))
    if (len(rows) > page_size or (total is not None and (total < len(rows) or total > 0 and not rows))
            or (pages > 1 and (total is None or total == len(rows))) or (not pages and rows)):
        raise OaPageRequired("OA address book member counts are inconsistent.")
    return {"rows": rows, "total": total, "total_pages": pages}
