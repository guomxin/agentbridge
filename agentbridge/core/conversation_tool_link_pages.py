"""Which fields of an authorized page were actually shown in a native result?"""
import json

from . import conversation_tool_catalog as catalog


def _text(value):
    return catalog.encode(value).decode()


def rows(body, collection):
    items = body.get(collection)
    if isinstance(items, dict):
        items = [items]
    return items if isinstance(items, list) else []


def shown(state, ref, output, collection):
    """Yield row positions and only the cells visible in this projection.

    The central result can be larger than the native page. For a text slice
    use the original serializer and offsets, not substring matching against
    other rows with the same name. A field selection keeps row positions.
    """
    if isinstance(output.get("result"), dict):
        yield from enumerate(rows(output["result"], collection))
        return
    if "text" not in output:
        return
    raw = state["refs"][ref]
    if fields := output.get("fields"):
        raw = catalog.page(state, ref, 0, size=output["length"], fields=fields)["text"]
    data = json.loads(raw)
    body = data if fields else data["result"]
    if collection not in body:
        return
    start, end = output["offset"], output["offset"] + len(output["text"])
    if output["text"] != raw[start:end]:
        return
    # Each row is serialized with sorted keys and no optional whitespace.
    cells = body[collection]
    encoded = _text(cells)
    pos = raw.find(_text(collection) + ":" + encoded)
    if pos < 0:
        return
    pos += len(_text(collection)) + 1 + isinstance(cells, list)
    for index, row in enumerate(rows(body, collection)):
        if pos >= end:
            break
        serialized = _text(row)
        if isinstance(row, dict) and pos + len(serialized) > start:
            visible = {}
            cursor = pos + 1
            for key in sorted(row):
                pair = _text(key) + ":" + _text(row[key])
                if start <= cursor and cursor + len(pair) <= end:
                    visible[key] = row[key]
                cursor += len(pair) + 1
            yield index, visible
        pos += len(serialized) + 1
