"""Read a centrally scoped log request using only the current authorized MCP turn."""

from datetime import date
import json
import re


QUERY = "database.logs.query"
# Bound the combined evidence sent to either SDK as well as the number of MCP requests.
MAX_READS = 16
MAX_CHARS = 64_000


def check(ok):
    if not ok:
        raise ValueError("Unconfirmed log scope or coverage")


def log_arguments(scope):
    check(isinstance(scope, dict) and set(scope) == {"source_id", "owner_id", "start_date", "end_date_exclusive"})
    check(all(isinstance(v, str) and v.strip() for v in scope.values()))
    owner = scope["owner_id"]
    check(re.fullmatch("[1-9][0-9]{0,18}", owner))
    start, end = scope["start_date"], scope["end_date_exclusive"]
    first, stop = date.fromisoformat(start), date.fromisoformat(end)
    check(first.isoformat() == start and stop.isoformat() == end)
    days = (stop - first).days
    check(days == 1 or first.weekday() == 0 and 2 <= days <= 7)
    return {"user_id": int(owner) if int(owner) < 2**53 else owner, "start_date": start,
            "end_date_exclusive": end, "max_chars": 14_000}


def page_rows(page, scope, capability):
    check(page.get("source_id") == scope["source_id"] and page.get("capability") == capability
          and page.get("coverage") == "page")
    rows = page.get("rows")
    check(isinstance(rows, list))
    for row in rows:
        stamp = row.get("log_date")
        check(str(row.get("user_id")) == scope["owner_id"] and isinstance(stamp, str)
              and scope["start_date"] <= stamp < scope["end_date_exclusive"]
              and date.fromisoformat(stamp).isoformat() == stamp)
        check(re.fullmatch("[1-9][0-9]*", str(row.get("id"))))
    total = page["total_matching"]
    check(type(total) is int and total >= len(rows) and type(page.get("returned")) is int and page["returned"] == len(rows))
    cursor = page.get("next_cursor")
    check((cursor is None or isinstance(cursor, dict) and cursor and rows)
          and page.get("has_more") is bool(cursor) and page.get("truncated") is bool(cursor))
    check(page.get("content_complete") is all(r.get("content_complete", True) is True for r in rows))
    return rows, total, cursor


def add_text(row, pieces):
    passages = row.get("passages")
    if passages is None:
        check(isinstance(row.get("content"), str))
        pieces.append(("", row["content"]))
        return
    check(isinstance(passages, list))
    for item in passages:
        check(isinstance(item.get("text"), str) and isinstance(item.get("evidence_id"), str))
        if pieces and pieces[-1][0] == item["evidence_id"]:
            pieces[-1] = (item["evidence_id"], pieces[-1][1] + item["text"])
        else:
            pieces.append((item["evidence_id"], item["text"]))


async def read_logs(scope, arguments, capability, execute):
    """Combine stable, disjoint pages. Never substitute another source or claim a partial page is complete."""
    calls = 0

    async def read(params):
        nonlocal calls
        calls += 1
        check(calls <= MAX_READS)
        receipt = await execute({"capability": capability, "source_id": scope["source_id"], "arguments": params})
        check(not receipt.isError and not receipt.meta)
        page = receipt.structuredContent
        check(isinstance(page, dict) and page.get("status") == "succeeded")
        return page_rows(page, scope, capability)

    logs = {}
    params = arguments
    expected = None
    while True:
        rows, total, cursor = await read(params)
        if expected is None:
            expected = total
        check(total == expected)
        for row in rows:
            identity = str(row["id"])
            check(identity not in logs and not row.get("text_offset"))
            pieces = []
            add_text(row, pieces)
            offset = row.get("next_text_offset")
            check(row.get("content_complete", True) is (offset is None))
            previous = 0
            while offset is not None:
                revision = row.get("source_revision_hash")
                check(isinstance(revision, str) and re.fullmatch("[0-9a-f]{64}", revision)
                      and type(offset) is int and previous < offset < row["total_text_chars"])
                parts, count, more = await read({**arguments, "log_id": row["id"], "text_offset": offset,
                                                 "expected_revision": revision})
                check(count == len(parts) == 1 and more is None)
                part = parts[0]
                check(part["id"] == row["id"] and part["log_date"] == row["log_date"] and part.get("text_offset") == offset
                      and part.get("source_revision_hash") == revision and part.get("total_text_chars") == row["total_text_chars"]
                      and "next_text_offset" in part)
                add_text(part, pieces)
                previous, offset = offset, part["next_text_offset"]
            logs[identity] = {k: row[k] for k in ("log_date", "fullname", "user_name", "source_label", "source_url") if isinstance(row.get(k), str)}
            logs[identity]["content"] = "\n".join(text for _, text in pieces)
        if not cursor:
            check(len(logs) == expected)
            break
        check(len(logs) < expected and cursor.get("date") == rows[-1]["log_date"]
              and str(cursor.get("id")) == identity and cursor != params.get("after"))
        params = {**arguments, "after": cursor}
    start, end = scope["start_date"], scope["end_date_exclusive"]
    span = ({"date": start} if (date.fromisoformat(end) - date.fromisoformat(start)).days == 1
            else {"start_date": start, "end_date_exclusive": end})
    material = json.dumps({"source_id": scope["source_id"], **span, "count": len(logs),
                           "user_id": scope["owner_id"], "logs": list(logs.values())}, ensure_ascii=False)
    check(len(material) <= MAX_CHARS)
    return material
