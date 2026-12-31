"""Bind a displayed OA workflow row to its source, independently of permission to prepare it."""
import re
import time
from uuid import uuid4

from agentbridge.adapters.seeyon_pending_batch import pending_workflow
from . import actionable_results as actions, conversation_compaction as compact, conversation_pending as pending
from . import conversation_tool_catalog as catalog, conversation_tool_resume as resume
from . import conversation_tool_targets as targets
from .store_transactions import store_transaction

PENDING = "oa_workflow_pending_list"
KEYS = {PENDING, "oa_workflow_sent_list", "oa_workflow_done_list", "oa_workflow_tracked_list"}


def _selected(state, args):
    private = state["private"]
    ref = private.get("recheckRefs", {}).get(args.get("recheckRef"))
    source = private.get("workflowLists", {}).get(ref)
    if (not source or source["key"] != PENDING or source["expires"] <= time.time()
            or not source.get("shown") or state.get("limits", {}).get("noFetch")
            or ref in private.get("supersededLists", {})):
        raise ValueError
    rows = source["rows"]
    if "rowRefs" in args:
        by_ref = {r["rowRef"]: r for r in rows}
        refs = args["rowRefs"]
        if len(set(refs)) != len(refs) or set(refs) - by_ref.keys():
            raise ValueError
        rows = [by_ref[r] for r in refs]
    elif not _ordered(rows):
        raise ValueError
    return ref, source, rows


def recheck_arguments(state, args):
    _, source, _ = _selected(state, args)
    query = dict(source["query"], limit=100)
    # Providers sometimes repeat the original filters or the full-page limit.
    # These must match the frozen request, never replace or narrow it.
    for name in args.keys() - {"recheckRef", "rowRefs"}:
        if name not in query or args[name] != query[name]:
            raise ValueError
    return query


def recheck_hint(state, args):
    """Explain how to retry a failed preflight without guessing a selection or issuing a read."""
    ref = args.get("recheckRef")
    private = state["private"]
    source = (private.get("workflowLists", {}).get(private.get("recheckRefs", {}).get(ref))
              if isinstance(ref, str) else None)
    if not source or state.get("limits", {}).get("noFetch"):
        return "只用当前已展示清单提供的 recheckRef 核对原选择，无法定位时停止并请本人核对。"
    if "rowRefs" in args or not _ordered(source["rows"]):
        return "保留用户原选项和次序，核对同一展示清单中的 rowRefs，只传它与 recheckRef。引用缺失或有歧义先请本人核对。"
    return "本次没有查询。本人同意按整份已展示短名单查全时，只传该清单的 recheckRef，不要另传范围或条数。"


def check_locator(state, locator):
    private = state["private"]
    if (locator["displayExpires"] <= time.time()
            or locator["displaySource"] in private.get("supersededLists", {})):
        raise ValueError
    private["resumeExpiry"] = min(private.get("resumeExpiry", float("inf")), locator["displayExpires"])


def _ordered(rows):
    return (len(rows) == 1 or
            all(item.get("displayPosition") == i for i, item in enumerate(rows, 1)))


def _scope(public, query):
    coverage = public.get("coverage", {})
    fetched = len(public["items"])
    matched = coverage.get("matchedCount", public.get("matched_count"))
    total = public.get("total")
    complete = (coverage.get("status") == "complete" and not coverage.get("hasMore")
                and (matched is None or matched == fetched))
    scope = dict(fetched=fetched, complete=complete, matched=matched, total=total,
                 reason=coverage.get("completionReason"), observedAt=coverage.get("observedAt"))
    if public["collection"] == "pending":
        read = sum(row.get("read") is True for row in public["items"])
        unread = sum(row.get("read") is False for row in public["items"])
        scope["fetchedReadStatus"] = dict(read=read, unread=unread, unknown=fetched-read-unread)
    if not complete:
        scope["notice"] = "来源未取全，只能核对已有摘要，不能办理预览或建卡。经本人允许可补查。"
        expected = matched if query.get("keyword") or type(total) is not int else total
        if type(expected) is int and expected > fetched:
            scope["missing"] = expected - fetched
    return scope


def _record(item, raw, index):
    return dict(rowRef=item["rowRef"], sourcePosition=index, uid=raw["affair_id"],
                fingerprint=catalog.digest({k: v for k, v in raw.items() if k != "read"}),
                **{k: item[k] for k in ("title", "date", "sender", "read", "category", "workflow") if k in item})


def _recheck(state, args, view, public):
    ref, old, selected = _selected(state, args)
    rows = {r["uid"]: (r, item) for r, item in zip(view["rows"], public["items"], strict=True)}
    changes, kept, items = [], [], []
    for row in selected:
        pair = rows.get(row["uid"])
        if not pair or pair[0]["fingerprint"] != row["fingerprint"]:
            changes.append(dict(title=row["title"], sourcePosition=row["sourcePosition"],
                                reason="已不在当前待办中" if not pair else "事项信息已变化"))
            continue
        current, item = pair
        current["originalPosition"] = row["sourcePosition"]
        for field in ("originalPosition", "sourcePosition"):
            item[field] = current[field]
        if current.get("read") != row.get("read"):
            item["readStatusChanged"] = True
        kept.append(current)
        items.append(item)
    scope = view["scope"]
    scope.update(selected=len(selected), previousFetched=old["scope"]["fetched"],
                 reordered=any(r["originalPosition"] != r["sourcePosition"] for r in kept))
    state["private"].setdefault("supersededLists", {})[ref] = True
    if not scope["complete"]:
        scope["notice"] = "补查仍未取全，未替换原选择，不能办理。"
        return False
    if changes:
        scope.update(changes=changes, notice="原选择有变化，已停止整组办理，请重新核对。")
        return False
    view.update(rows=kept, fixed=True)
    public.update(items=items, count=len(items))
    scope["notice"] = "已按原事项核对，仅保留所选项及顺序，不含新增待办。"
    return True


def _activate(state, ref, view, original):
    """The native preparation path still uses the full, verified operation for its source hash."""
    rows = view["rows"]
    entry = dict(rows={v["rowRef"]: v["uid"] for v in rows}, original=original,
                 **{k: view[k] for k in ("authority", "task", "operation", "until", "pin", "scope")})
    if view.get("shown") or view.get("fixed"):
        entry.update(selection=[v["uid"] for v in rows], ordered=not view.get("unresolved") and
                     (_ordered(rows) or view.get("fixed", False)))
        entry["scope"] = dict(view["scope"], displayed=len(rows))
        if view.get("unresolved"):
            entry["singleOnly"] = True
    state["private"].setdefault("resume", {}).setdefault("oa", {}).setdefault("pending", {})[ref] = entry


def capture(service, row, state, key, args, query, raw, public, task, operation):
    """Keep read-only rows even if the coverage or current route forbids preparation."""
    from . import conversation_tool_oa as oa
    owner = row["subject"]
    # An empty or malformed new result must not leave the previous list in focus.
    state["private"].setdefault("queriedWorkflows", {})[key] = True
    scope = _scope(public, query)
    if key == PENDING:
        public["scope"] = scope
    items = raw["items"]
    ids = [r.get("affair_id") for r in items]
    if (any(not isinstance(i, str) or not i.strip() for i in ids)
            or len(set(ids)) != len(ids) or not all("rowRef" in item for item in public["items"])):
        if "recheckRef" in args:
            previous, _, _ = _selected(state, args)
            state["private"].setdefault("supersededLists", {})[previous] = True
        if key == PENDING:
            scope["notice"] = "待办标识缺失或重复，请重新查询，未提供办理引用。"
        return
    ref = uuid4().hex
    rows = []
    for index, (item, raw_row) in enumerate(zip(public["items"], items, strict=True), 1):
        if key == PENDING:
            item["workflow"] = pending_workflow(raw_row)
        rows.append(_record(item, raw_row, index))
    view = dict(key=key, scope=scope, collection=public["collection"], rows=rows,
                pin=oa.pin(service, owner, None, state["route"]), expires=time.time() + resume.LIFETIME,
                query=query if key == PENDING else {})
    if "recheckRef" in args and not _recheck(state, args, view, public):
        return
    if not rows:
        return
    if key == PENDING and task and scope["complete"]:
        with store_transaction(service.tasks) as db:
            try:
                op, original = actions._source(db, owner, task["task_id"], operation)
            except actions.ActionableResultError:
                scope["notice"] = "当前来源不能办理，请核对范围和时效。"
            else:
                if original != raw:
                    raise PermissionError
                view.update(task=task["task_id"], operation=operation, authority=pending._authority(service, db, owner),
                            sourceHash=actions._hash(original),
                            until=actions._date(op["finished_at"]).timestamp() + actions.SOURCE_TTL_SECONDS)
                public["listRef"] = ref
                _activate(state, ref, view, original)
    state["private"].setdefault("workflowLists", {})[ref] = view


def begin_refresh(state, args):
    # A failed read must not restore the previous preparation scope. Keep the
    # old rows available to the identity comparison until the response arrives.
    private = state["private"]
    ref = private.get("recheckRefs", {}).get(args.get("recheckRef"))
    stale = private.setdefault("refreshingLists", {})
    for key, view in private.get("workflowLists", {}).items():
        if view["key"] == PENDING and (key == ref if ref else view.get("shown")):
            stale[key] = True


def remember_preview(state, ref, selected):
    private = state["private"]
    view = private.get("workflowLists", {}).get(ref)
    if not view or not selected:
        return
    choice = [ref, [row["resource_ref"] for row in selected]]
    if private.setdefault("pendingPreview", choice) != choice:
        private["pendingPreview"] = None  # Competing previews require a fresh choice.


def _preview_display(view, ids):
    rows = {r["uid"]: r for r in view["rows"]}
    return [dict(rows[uid], displayPosition=i) for i, uid in enumerate(ids, 1)]


_NEXT_HEADING = re.compile(
    r"(?:#{1,6}\s*)?(?:接下来(?:可以|可选|可做的操作)?|后续(?:步骤|操作|可以)|"
    r"下一步(?:可以|操作|建议)?|可选操作|操作建议)\s*[：:]?"
)
_NEXT_ACTION = re.compile(
    r"[1-9]\d{0,2}[、.．)）]\s*(?:(?:查看|看|核对|打开)(?:详情|明细|原单|材料)|"
    r"(?:继续|逐项|批量)?(?:办理|处理|预览)|(?:准备|生成|打开)核对卡|刷新清单)[。；;]?"
)


def _list_text(answer, rows):
    """Ignore only an explicit, action-only footer when reconstructing OA row positions."""
    lines = answer.splitlines(keepends=True)
    has_steps = False
    for index in range(len(lines) - 1, 0, -1):
        text = lines[index].replace("**", "").strip()
        if not text:
            continue
        if _NEXT_ACTION.fullmatch(text):
            has_steps = True
            continue
        if has_steps and _NEXT_HEADING.fullmatch(text):
            footer = "".join(lines[index:]).replace("**", "")
            if not any(row["title"].replace("**", "") in footer for row in rows.values()):
                return "".join(lines[:index])
        break
    return answer


def freeze(state, answer):
    """Never serialize the full actionable list as a previous-turn capability."""
    private = state["private"]
    private.get("resume", {}).get("oa", {}).pop("pending", None)
    lists = private.get("workflowLists", {})
    if not lists:
        return {}
    blocked = private.get("supersededLists", {}) | private.get("refreshingLists", {})
    fresh = private.get("queriedWorkflows", {})
    candidates = {ref: v for ref, v in lists.items() if ref not in blocked
                  and (not v.get("shown") or v["key"] not in fresh) and v["expires"] > time.time()}
    # Consider competing titles across all returned lists, not each list in isolation.
    rows = {(ref, r["rowRef"]): r for ref, v in candidates.items() for r in v["rows"]}
    answer = _list_text(answer, rows)
    positions = targets._positioned(rows, answer, allow_partial=True)
    numbered = targets.ordinals(answer)
    incomplete = bool(numbered) and len(positions) != len(numbered)
    preview = private.get("pendingPreview")
    shown = {}
    for ref, view in candidates.items():
        matches = []
        for item in view["rows"]:
            position = positions.get((ref, item["rowRef"]))
            if position or (not positions and resume._shown_title(answer, item["title"])
                            and sum(r["title"] == item["title"] for r in rows.values()) == 1):
                matches.append(dict(item, displayPosition=position))
        if "pendingPreview" in private and view["key"] == PENDING:
            if not preview or preview[0] != ref:
                continue
            # The delivered preview binds the selected identities, never a
            # newly discovered row. Reject contradictory numbered recaps.
            ids = preview[1]
            if view.get("shown") or view.get("fixed"):
                if positions and any(i > len(ids) or ids[i-1] != r["uid"] for r in matches
                                     if (i := r.get("displayPosition"))):
                    continue
                if any(r["uid"] not in ids for r in matches):
                    continue
                matches = _preview_display(view, ids)
            elif {r["uid"] for r in matches} != set(ids):
                continue
        if matches:
            matches.sort(key=lambda item: item["displayPosition"] or answer.index(item["title"]))
            if (view.get("shown") and not positions and _ordered(view["rows"])
                    and [v["rowRef"] for v in matches] == [v["rowRef"] for v in view["rows"]]):
                # A bullet-list restatement of the *same* known sequence preserves
                # its order. Neither a subset nor a reorder inherits ordinals.
                matches = view["rows"]
            expires = view["expires"] if view.get("shown") else time.time() + resume.LIFETIME
            shown[ref] = dict(view, rows=matches, expires=expires, shown=True, fixed=False,
                              unresolved=incomplete or (not numbered and not preview and
                                  any(answer.count(r["title"]) > 1 for r in view["rows"])))
    if not shown and not fresh and "pendingPreview" not in private and not numbered and not any(item["title"] in answer for item in rows.values()):
        # A count or explanation between a displayed list and its reorder is not
        # a new list. Preserve the previous selection, including its expiry.
        return candidates
    return shown


def _public(view):
    rows = [{k: v for k, v in r.items() if k not in {"uid", "fingerprint"}} for r in view["rows"]]
    return dict(collection=view["collection"], scope=dict(view["scope"], displayed=len(rows)), items=rows)


def _restore_one(db, service, row, state, ref, view):
    from . import conversation_tool_proposal as proposal
    owner = row["subject"]
    hint = _public(view)
    private = state["private"]
    locators = private.setdefault("oa", {})
    for item in view["rows"]:
        locators[item["rowRef"]] = dict(kind="rowRef", collection=view["collection"], affair_id=item["uid"],
                                        displaySource=ref, displayExpires=view["expires"],
                                        **{k: item[k] for k in ("title", "sender", "date") if k in item})
    if view["key"] != PENDING:
        return hint
    if view.get("unresolved"):
        hint["scope"]["notice"] = "有展示项无法唯一核实。只能按明确匹配的原行单项办理，不能按整组准备。"
        if not all(r.get("displayPosition") for r in view["rows"]):
            return hint
    elif PENDING in state["index"]:
        hint["recheckRef"] = catalog.digest(["recheck", ref])[:32]
        private.setdefault("recheckRefs", {})[hint["recheckRef"]] = ref
    if not view.get("task") or not proposal.PENDING.keys() & state["index"].keys():
        return hint
    if view["until"] <= time.time():
        hint["scope"]["notice"] = "原待办已超过办理期限，只能核对摘要。允许后可补查原选择。"
        return hint
    try:
        _, original = actions._source(db, owner, view["task"], view["operation"])
        if (actions._hash(original) != view["sourceHash"]
                or pending._authority(service, db, owner) != view["authority"]):
            return hint
    except (actions.ActionableResultError, pending.PendingError):
        return hint
    _activate(state, ref, view, original)
    hint["listRef"] = ref
    return hint


def _index(state, key, hint, explicit):
    """Page only this live, displayed subset. Ordinary history snapshots have no handles."""
    from . import conversation_tool_resources as resources
    if len(catalog.encode(hint)) <= min(4096, state["budget"] // 8):
        return hint
    ref = uuid4().hex
    raw = catalog.encode(dict(status="succeeded", result=hint)).decode()
    entry = dict(source=key, resultRef=ref, displayedRows=True)
    if explicit:
        # Only private changes survive execution on a copy of the sealed run.
        private = state["private"]
        private.setdefault("historyResults", {})[ref] = raw
        private.setdefault("historyIndex", {})["display/" + ref] = [entry]
    else:
        state["refs"][ref] = raw
        resources.restored(state, [entry])
    return dict({k: v for k, v in hint.items() if k != "items"}, resultRef=ref,
                hint="按 read_result 读取已展示项，可选 fields 缩短结果。")


def restore(db, service, row, state, audience, *, parent=None):
    """Offer this display only for the selected receipt, never a nearest matching older query."""
    from . import conversation_context as context, conversation_tool_continuation as prior
    from . import conversation_tool_oa as oa
    if (not state["route"].get("oa") or not state["route"].get("autonomy") or not state["route"].get("links")
            or state.get("limits", {}).get("noHistory") or not audience):
        return []
    explicit = parent is not None
    if not explicit:
        parent = (context.source(db, row, context.previous_ticket(row))
                  if row["context"].get("selected") else prior.previous(db, row))
        if not parent or parent["ticket"] != context.previous_ticket(row):
            return []
    if not parent or not db.execute(
            "SELECT 1 FROM conversation_dependencies WHERE turn=? AND source=? AND digest=?",
            (row["id"], parent["id"], compact._hash(parent))).fetchone():
        return []
    private = state["private"]
    proofs = private.setdefault("historyProofs", {})
    if parent["id"] not in proofs and len(proofs) >= 8:
        return []
    value = prior.load(db, service, row, parent, audience, historical=True)
    if not value or not value.get("workflowLists"):
        return []
    pin = oa.pin(service, row["subject"], None, state["route"])
    candidates = {ref: v for ref, v in value["workflowLists"].items()
                  if v["expires"] > time.time() and v["key"] in audience["keys"] and v["pin"] == pin}
    if not candidates:
        return []
    proof = dict(prior.proof(db, parent, value), historical=True)
    prior.validate(db, service, row, proof)
    proofs.setdefault(parent["id"], proof)
    private["resumeExpiry"] = min(private.get("resumeExpiry", float("inf")),
                                  *(v["expires"] for v in candidates.values()))
    current = private.setdefault("workflowLists", {})
    hints = []
    for ref, view in candidates.items():
        if ref in private.get("supersededLists", {}) or ref in private.get("refreshingLists", {}):
            continue
        if ref in current and current[ref] != view:
            # Two displays of a single query may have different ordered scopes.
            ref = catalog.digest(["display", ref, parent["id"]])[:32]
        current[ref] = view
        hint = _restore_one(db, service, row, state, ref, view)
        hints.append(_index(state, view["key"], hint, explicit))
    if hints and not explicit:
        state["view"]["system"] += (
            "\n已展示的 OA 清单。按 displayPosition 选择，sourcePosition 仅表示原查询位置。"
            "只使用本人选定的行，不能按后台顺序猜测。无 listRef 只能核对摘要，"
            "本人同意按整个短名单补查时，调用 oa_workflow_pending_list 只传该清单的 recheckRef，"
            "省略 limit、筛选条件和 rowRefs。只选部分时加同一清单的 rowRefs。"
            "核对成功后仅用新 listRef 及本次匹配的行按原顺序预览，禁止改用原行号。\n" + catalog.encode(hints).decode())
    return hints
