"""On-demand context for an authenticated native turn.

Only use the accepted project's current, previously delivered text and opted-in
settings. A short handle stays inside the sealed turn. A search result is itself
an observation, so even the preview must acquire its source dependencies.
"""
import json
import re
from uuid import uuid4

from . import conversation_compaction as compact
from . import conversation_decisions as decisions, conversation_memory as memory
from . import conversation_document_output as output, conversation_documents as documents
from . import conversation_presentation as presentation, conversation_tool_store as receipts
from .conversation_controls import enabled
from .store_transactions import store_transaction

SEARCH = "search_context"
READ = "read_context"
_KINDS = ("history", "document", "memory", "approval", "method")
_PAGE = 8
_FIELDS = ("prompt", "answer", "document", "results")


def definitions(*, no_history=False):
    from .conversation_tool_catalog import _tool
    if no_history:
        return [
            _tool("draft_document", "仅能将本轮最终正文作为新文稿，不能读取或修订原文稿。"),
            _tool(SEARCH, "用助手目录中分配给本人的完整 id 和模式读取方法及必读资料。不能读取历史。",
                  ["kind", "query"], kind=dict(type="string", enum=["method"]),
                  query=dict(type="string", minLength=1, maxLength=128),
                  profile=dict(type="string", minLength=1, maxLength=128),
                  source_id=dict(type="string", minLength=1, maxLength=128),
                  version=dict(type="string", minLength=1, maxLength=128)),
        ]
    return [
        _tool("draft_document", "将本轮最终正文作为会话文稿，不外发。新建不传参数，修订传已查文稿的 contextRef。对读仅用 read_context。",
              contextRef=dict(type="string", pattern="^[0-9a-f]{32}$")),
        _tool("propose_memory", "向本人工作台提议一项记忆，须另行确认。" +
              " ".join(f"{k}({name})={','.join(values)}" for k, (name, values) in memory.FIELDS.items()),
              ["field", "value"], field=dict(type="string", enum=list(memory.FIELDS)), value=dict(type="string")),
        _tool(SEARCH, "检索本人当前话题已展示的问答、文稿版本或已确认的偏好和项目约定。"
              "query 可省略，offset 用返回的 nextOffset。approval 仅读本人原核对卡已有材料。可按 approvalRefs 自选 agentbridge_interaction_get 所列 taskRef，或传 approvalCount 取最近若干张，不回填。"
              "method 用已分配助手 id 作 query，多模式选 profile，来源传 source_id。可用原助手或来源清单 displayPosition。仅作背景，不授权。",
              approvalCount=dict(type="integer", minimum=1),
              approvalRefs=dict(type="array", items=dict(type="string", minLength=32, maxLength=32),
                                minItems=1, maxItems=20),
              version=dict(type="string", minLength=1, maxLength=128),
              profile={"type": "string", "minLength": 1, "maxLength": 128},
              source_id=dict(type="string", minLength=1, maxLength=128),
              displayPosition=dict(type="integer", minimum=1, maximum=100),
              kind={"type": "string", "enum": list(_KINDS)},
              query={"type": "string", "maxLength": 128},
              offset={"type": "integer", "minimum": 0}),
        _tool(READ, "根据 search_context 返回的 contextRef 读取原问答或文稿正文，长内容按结果引用续读。"
              "fields 可选原问、正文、文稿信息和历史只读结果。results 只取仍有效的当时结果引用和已展示的对象引用，空时不重查。"
              "正文可按起止行读取，首行编号 1。历史状态未必仍有效。", ["contextRef"],
              fields=dict(type="array", items=dict(type="string", enum=list(_FIELDS)),
                          minItems=1, maxItems=len(_FIELDS), uniqueItems=True),
              startLine=dict(type="integer", minimum=1), endLine=dict(type="integer", minimum=1),
              contextRef={"type": "string", "pattern": "^[0-9a-f]{32}$"}),
    ]


def validate(key, args):
    if not isinstance(args, dict):
        raise ValueError
    if key == "propose_memory":
        if (set(args) != {"field", "value"} or not all(isinstance(v, str) for v in args.values())
                or args["field"] not in memory.FIELDS or args["value"] not in memory.FIELDS[args["field"]][1]):
            raise ValueError
    elif key == "draft_document":
        if args and (set(args) != {"contextRef"} or not isinstance(args["contextRef"], str)
                     or not re.fullmatch("[0-9a-f]{32}", args["contextRef"])):
            raise ValueError
    elif key == READ:
        fields = args.get("fields", ["prompt", "answer", "document"])
        if (set(args) - {"contextRef", "fields", "startLine", "endLine"}
                or not isinstance(args.get("contextRef"), str) or not re.fullmatch(r"[0-9a-f]{32}", args["contextRef"])
                or not isinstance(fields, list) or not fields or any(f not in _FIELDS for f in fields)
                or len(fields) != len(set(fields))
                or any("answer" not in fields or type(args[k]) is not int or args[k] < 1
                       for k in ("startLine", "endLine") if k in args)
                or "endLine" in args and args["endLine"] < args.get("startLine", 1)):
            raise ValueError
    elif (key != SEARCH or set(args) - {"query", "kind", "offset", "profile", "version", "approvalCount", "approvalRefs",
                                        "source_id", "displayPosition"}
          or "source_id" in args and (args.get("kind") != "method" or not isinstance(args["source_id"], str)
                                      or not 1 <= len(args["source_id"].strip()) <= 128)
          or "displayPosition" in args and (args.get("kind") != "method" or type(args["displayPosition"]) is not int
                                            or not 1 <= args["displayPosition"] <= 100)
          or "approvalRefs" in args and (args.get("kind") != "approval" or "approvalCount" in args
              or not isinstance(args["approvalRefs"], list) or not 1 <= len(args["approvalRefs"]) <= 20
              or not all(isinstance(r, str) and len(r) == 32 for r in args["approvalRefs"])
              or len(set(args["approvalRefs"])) != len(args["approvalRefs"]))
          or "approvalCount" in args and (args.get("kind") != "approval"
                                          or type(args["approvalCount"]) is not int or args["approvalCount"] < 1)
          or "version" in args and (args.get("kind") != "method" or not isinstance(args["version"], str)
                                    or not 1 <= len(args["version"]) <= 128)
          or "profile" in args and (args.get("kind") != "method" or not isinstance(args["profile"], str)
                                    or not 1 <= len(args["profile"]) <= 128)
          or args.get("kind", "history") not in _KINDS
          or not isinstance(args.get("query", ""), str) or len(args.get("query", "")) > 128
          or type(args.get("offset", 0)) is not int or args.get("offset", 0) < 0):
        raise ValueError


def _settings(db, row, cache, query):
    settings = memory.select(db, row, set(memory.FIELDS) - memory.OPINION, cache)
    used, entries = [], []
    for key in sorted(settings):
        item = settings[key]
        name, labels = memory.FIELDS[key]
        value = labels[item["value"]]
        if query in (name + value).casefold():
            used.append(item)
            entries.append(dict(name=name, value=value, scope=item["scope"]))
    memory.record(db, row["id"], used)
    if used:
        db.execute("""UPDATE conversation_turn_contexts SET
                   usage=json_set(COALESCE(usage,'{}'),'$.memoryFields',(
                       SELECT json_group_array(DISTINCT value) FROM (
                           SELECT value FROM json_each(usage,'$.memoryFields')
                           UNION SELECT value FROM json_each(?))))
                   WHERE turn=?""", (json.dumps([e["name"] for e in entries]), row["id"]))
    return entries


def _history(db, service, row, audience, cache, kind, query, source_id):
    # Filtering and offset apply only after all permissions have passed. Never
    # infer identity from a title, an ordinal, or the model's requested offset.
    from .conversation_tool_catalog import statement
    for item in db.execute("""
        SELECT t.* FROM conversation_turns t
        JOIN conversation_turn_contexts c ON c.turn=t.id
        LEFT JOIN conversation_decisions d ON d.turn=t.id
        WHERE t.subject=? AND t.conversation=? AND t.epoch=? AND t.state='answered'
        AND t.ticket<? AND (? IS NULL OR t.id=?) AND d.reply_hash IS NULL
        AND (d.skill IS NULL OR json_extract(d.skill,'$.conversation_mode') IN ('text','logs')) AND c.resolved_task IS NULL
        AND json_type(c.options,'$.project') IS NOT NULL
        AND json_type(c.options,'$.approvalObservation') IS NULL
        AND json_extract(c.options,'$.project') IS ?
        AND NOT EXISTS (SELECT 1 FROM conversation_task_turns a WHERE a.turn=t.id)
        AND NOT EXISTS (SELECT 1 FROM conversation_media_uses u JOIN conversation_media_refs r ON r.id=u.ref
            WHERE u.turn=t.id AND r.state='revoked')
        AND NOT EXISTS (SELECT 1 FROM conversation_media_refs r WHERE r.turn=t.id AND r.state='revoked')
        ORDER BY t.ticket DESC""",
        (row["subject"], row["conversation"], row["epoch"], row["ticket"], source_id,
         source_id, row["context"]["options"].get("project"))):
        if (not item["answer"] or not item["prompt"]
                or statement(item["prompt"]) or statement(item["answer"])
                or query not in (item["prompt"] + "\n" + item["answer"]).casefold()
                or decisions.media.restricted(db, item["id"])
                or not presentation.delivered(db, row, item)
                or not receipts.can_receive(db, item["id"], audience)
                or not decisions.permitted(db, service, item, cache)
                or output.blocked(db, item)):
            continue
        doc = documents.describe(db, item)
        if kind != "document" or doc:
            yield item, doc


def execute(service, row, state, key, args, *, token=None):
    validate(key, args)
    no_history = bool(state.get("limits", {}).get("noHistory"))
    if (not state["route"].get("autonomy") or not enabled("derived-read")
            or no_history and not (key == SEARCH and args.get("kind") == "method" or key == "draft_document" and not args)):
        raise ValueError
    private = state["private"].setdefault("contexts", {})
    query = args.get("query", "").strip().casefold()
    kind = args.get("kind", "history")
    offset = args.get("offset", 0)
    binding = None
    if key == READ:
        binding = private.get(args["contextRef"])
        if not binding:
            raise ValueError
    if kind == "method":
        from . import conversation_skills as skills
        if "displayPosition" in args:
            sources = state["private"].get("methodSources")
            selected = next((r for r in sources or state["private"].get("displayedMethods", [])
                             if r["displayPosition"] == args["displayPosition"]), None)
            if no_history or not selected:
                raise ValueError
            if sources:
                resolved = dict(query=selected["skill_id"], profile=selected["profile"],
                                version=selected["version"], source_id=selected["source_id"])
            else:
                resolved = dict(query=selected["id"], version=selected["version"])
                if len(selected["profiles"]) == 1:
                    resolved["profile"], = selected["profiles"]
                elif args.get("profile") not in selected["profiles"]:
                    raise ValueError
            if any(k in args and args[k] != v for k, v in resolved.items()):
                raise ValueError
            args = {**args, **resolved}
        if not args.get("query", "").strip() or offset:
            raise ValueError
        try:
            method, guide = skills.method_reference(
                service, row["subject"], state["route"]["host"], row["id"], args["query"],
                profile=args.get("profile"), version=args.get("version"), source_id=args.get("source_id"))
        except skills.SkillRejected as exc:
            if exc.code != "SKILL_LOG_SOURCE":
                raise
            return dict(status="needs_source", skill_id=args["query"], profile=args.get("profile"),
                        message="需指定来源。用 agentbridge_skill_get 查看该助手的可选来源，保留原问题。")
    with store_transaction(service.workspace) as db:
        event = db.execute("""SELECT c.options,c.sources,c.selected,c.selection FROM conversation_turn_contexts c
            JOIN conversation_turns t ON t.id=c.turn WHERE t.id=? AND t.state='running'
            AND t.snapshot=? AND t.subject=?""", (row["id"], row["snapshot"], row["subject"])).fetchone()
        if not event:
            raise PermissionError
        options = json.loads(event["options"])
        decision = options.get("decision") or {}
        if bool(options.get("turnLimits", {}).get("noHistory")) != no_history:
            raise PermissionError
        current = (dict(projectRevision=memory.scope_revision(db, row["conversation"])) if no_history
                   else memory.capture_project(db, row["subject"], row["conversation"]))
        if any(options.get(k) != value for k, value in current.items()):
            raise ValueError
        row = dict(row, tool_route=state["route"], context=dict(
            seen=dict(json.loads(event["sources"])), options=options,
            selected=event["selected"], selection=event["selection"]))
        if key in ("draft_document", "propose_memory"):
            if options.get("turnLimits", {}).get("previewOnly"):
                raise PermissionError
            if key == "propose_memory":
                if state["private"].get("memoryProposed"):
                    raise ValueError
                decision = memory.propose(db, row, row["prompt"], **args)
                state["private"]["memoryProposed"] = decision["reason"] == "memory_proposed"
                return dict(status="succeeded", result=dict(saved=False, notice=decision["reply"]))
            if not enabled("document-edit"):
                raise PermissionError
            parent = private[args["contextRef"]][0] if args else None
            if parent and not any(v["id"] == parent for v in documents._versions(db, service, row)):
                raise ValueError
            state["private"]["draftParent"] = parent
            return dict(status="succeeded", result=dict(pendingFinalText=True, published=False))
        if kind == "method":
            if not skills.revalidate(service, row["subject"], method, db=db):
                raise PermissionError
            db.execute("""UPDATE conversation_turn_contexts SET
                       options=json_insert(options,'$.methodBindings',json('[]'),'$.methodBindings[#]',json(?))
                       WHERE turn=?""", (json.dumps(method), row["id"]))
            return dict(status="succeeded", result=dict(items=[guide]))
        if kind == "approval":
            from . import conversation_opinions
            if (not token or "oa_workflow_pending_list" not in state["index"]
                    or not state["route"].get("oa")
                    or query or offset):
                raise ValueError
            refs = args.get("approvalRefs", [])
            handles = state["private"].get("taskRefs", {})
            if any(ref not in handles for ref in refs):
                raise ValueError
            data = conversation_opinions.inspect(db, service, row, token, args.get("approvalCount", 0),
                                                 [handles[ref] for ref in refs])
            for item, ref in zip(data, refs):
                item["taskRef"] = ref
            return dict(status="succeeded", result=dict(items=data))
        cache = memory.scope(row)
        cache["skipMemory"] |= bool(decision.get("skipMemory"))
        if kind == "memory":
            return dict(status="succeeded", result=dict(items=_settings(db, row, cache, query)[offset:]))
        from . import conversation_tool_catalog as catalog
        route = dict(state["route"], subject=row["subject"])
        allowed = catalog.definitions(service, row["subject"], token, route)
        audience = catalog.audience(service, token, allowed, route)
        history = _history(db, service, row, audience, cache, kind, query, binding and binding[0])
        seen = options.get("historySources", {})
        items = []
        result = {"items": items}
        for index, (item, doc) in enumerate(history):
            if index < offset:
                continue
            if len(items) == _PAGE:
                result["nextOffset"] = index
                break
            digest = compact._hash(item)
            if binding and digest != binding[1]:
                raise ValueError
            compact.inherit(db, row["id"], item, exact=True)
            seen[item["id"]] = digest
            if binding:
                fields = args.get("fields", ("prompt", "answer", "document"))
                selected = {k: v for k, v in dict(prompt=item["prompt"], answer=item["answer"], document=doc).items()
                            if k in fields}
                if "startLine" in args or "endLine" in args:
                    lines = item["answer"].splitlines(keepends=True)
                    start = args.get("startLine", 1)
                    if start > len(lines):
                        raise ValueError
                    end = min(args.get("endLine", len(lines)), len(lines))
                    selected.update(answer="".join(lines[start-1:end]), startLine=start, endLine=end,
                                    totalLines=len(lines))
                if "results" in fields:
                    from . import conversation_tool_resume, conversation_tool_targets
                    selected["results"] = conversation_tool_resume._snapshots(
                        db, service, row, state, item, audience, historical=True) or []
                    if state["route"].get("reports") and "database_execute" in state["index"]:
                        from . import conversation_actions
                        reports = conversation_actions.restore(db, service, row, state, item, reports_only=True)
                        if reports:
                            selected["reports"] = reports
                    targets = conversation_tool_targets.historical(db, service, row, state, item, audience)
                    from . import conversation_workflow_lists
                    targets.extend(conversation_workflow_lists.restore(db, service, row, state, audience, parent=item))
                    if targets:
                        selected["displayedTargets"] = targets
                return dict(status="succeeded", result=selected)
            ref = uuid4().hex
            private[ref] = [item["id"], digest]
            items.append(dict(contextRef=ref, prompt=item["prompt"][:96], excerpt=item["answer"][:160],
                              document=doc, truncated=len(item["answer"]) > 160 or len(item["prompt"]) > 96))
        if binding:
            raise ValueError
        db.execute("""UPDATE conversation_turn_contexts SET options=json_set(options,'$.historySources',json(?))
                      WHERE turn=?""", (json.dumps(seen), row["id"]))
        return dict(status="succeeded", result=result)
