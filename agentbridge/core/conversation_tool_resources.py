"""A bounded, rediscoverable index over the current sealed run's projections.

The index is not an authority. It stores neither business content nor locator
values from a previous run. Reads still go through the normal live checks.
"""

LIST = "list_results"


def definition(tool):
    return tool(LIST, "按步骤列出可复查结果。旧组移出窗口后仍可用 resultRef 读取，不会重查业务。"
                "historical 表示先前已获准的结果。翻页用 nextOffset。",
                offset=dict(type="integer", minimum=0))


def register(state, ref, source, *, step, ordinal, historical=False):
    if not state["route"].get("autonomy") or ref not in state["refs"]:
        return
    # Seal and unseal may sort dictionary keys. Preserve an explicit order.
    entries = state.setdefault("resultIndex", {})
    if ref not in entries:
        entries[ref] = dict(source=source, step=step, ordinal=ordinal, historical=historical,
                            position=len(entries))


def restored(state, summary):
    for ordinal, item in enumerate(summary):
        ref, source = item["resultRef"], item["source"]
        register(state, ref, source, step=0, ordinal=ordinal, historical=True)
        # Only a new, budgeted read_result can establish visible rows. Never
        # restore old object links or read privileges from a past generation.
        if source in state["index"] and "resolve_object" in state["index"]:
            from .conversation_tool_links import register as bind_source
            bind_source(state, {"key": source, "args": {}}, ref)


def bounded_page(entries, offset):
    """Use stable item offsets. Size the serialized response, including UTF-8."""
    from .conversation_tool_catalog import encode
    if not 0 <= offset <= len(entries):
        raise ValueError
    items = []
    room = 3840
    for entry in entries[offset:]:
        size = len(encode(entry)) + 1
        if items and size > room:
            break
        items.append(entry)
        room -= size
    end = offset + len(items)
    return dict(items=items, nextOffset=end if end < len(entries) else None)


def list_results(state, args):
    if state.get("isolated") or not state["route"].get("autonomy"):
        raise ValueError
    offset = args.get("offset", 0)
    entries = sorted(state.get("resultIndex", {}).items(), key=lambda pair: pair[1]["position"])
    items = [dict(resultRef=ref, **data) for ref, data in entries
             if ref in state["refs"] and data["source"] in state["index"]]
    return dict(status="succeeded", result=bounded_page(items, offset))
