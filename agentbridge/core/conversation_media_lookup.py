"""Authorize a bounded set of device reads without uploading a file to the model.

Offers and consumption reuse the media ledger. Replacing a page, changing a
destination, withdrawing access or selecting a different offer breaks the chain.
"""
import json
import re
import secrets
import time

from . import conversation_media as files, conversation_media_consent as consent
from . import conversation_media_xlsx as xlsx, conversation_media_tables as tables
from .conversation_media_tables import inspect_material as inspect_material, validate_inspect as validate_inspect
from . import conversation_tool_catalog as catalog, conversation_tool_field as field
from . import conversation_tool_store as receipts
from .conversation_controls import enabled
from .conversation_quality import direct

DETAIL = "smartlight_asset_detail"
ALARMS = "smartlight_alarm_list"
REPAIRS = "smartlight_maintenance_record_list"
COMPARE = "alarm_and_repairs"
REQUEST = re.compile(
    rf"(?:请|请帮我|帮我)?(?:按|用|根据|提取|识别){files.LOCATION}(?:上|里|中)?的?"
    r"(?:设备|终端|RTU)(?:编号|编码|ID|代码)(?:,?再|,?去|,?到|,?并|,)?"
    r"(?:查询?|查一下|查看)(?:智慧)?照明(?:系统)?(?:的)?(?:设备|终端|RTU)?"
    r"(?P<task>详情|告警|报警)", re.I)
COMPOUND = re.compile(
    rf"(?:请|请帮我|帮我)?(?:按|用|根据|提取|识别|对照|核对){files.LOCATION}(?:上|里|中)?的?"
    r"(?:设备|终端|RTU)(?:编号|编码|代码)(?:,?再|,?去|,?到|,?并|,)?"
    r"(?:查询?|查一下|查看|查下|比对|核对|对照)(?:(?:智慧)?照明(?:系统)?)?的?(?:设备|终端|RTU)?"
    r"(?P<task>(?:(?:告警|报警)(?:与|及|和|、))?维修(?:情况|记录)?"
    r"|维修(?:情况|记录)?(?:与|及|和|、)(?:告警|报警)|告警|报警)", re.I)
CONFIRM = re.compile(r"确认查询照明([a-fA-F0-9]{8})")
RESERVED = re.compile(
    r"(?:附件|图片|截图|图中|图上|照片|(?:文档|文件|PDF|表格|Excel)(?:里|中|上|的)|"
    r"(?:按|根据|用)(?:文件|PDF|表格|Excel)).{0,35}(?:RTU|设备编号|设备编码|智慧照明|告警)"
    r"|(?:照明|RTU|设备编号|设备编码|告警).{0,35}(?:附件|图片|截图|图中|图上|照片|上传的表格)",
    re.I | re.S)
LABEL = re.compile(r"(?:RTU|设备|终端)[ \t_-]*(?P<field>编号|编码|代码|id|code)", re.I)
VALUE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}", re.ASCII)
DENIED = "本次照明查询未获有效确认。请在原会话重新选择文件、页码和查询目的。"
UNCLEAR = "没有识别出唯一、清晰且用途相符的设备编号。请对照原页核实编号或编码，本次未查询。"
# Pinned into a new offer. Older grants lack this member and retain exact arguments.
_PAGED = {"version": 1, "pages": 10000, "size": 100, "repairDays": 366}


def _enabled(row):
    return all(enabled(name, row=row) for name in ("files", "extraction", "derived-read", "page-model"))


def reserved(claim, question):
    if "确认查询照明" in question or _request(claim, question):
        return True
    # Descriptive text must not take over legacy routing on other accounts.
    route = claim.row.get("tool_route") or {}
    return (all(route.get(name) for name in ("files", "links", "smartlight"))
            and (RESERVED.search(question) or route.get("autonomy") and tables.purpose(question)))


def _request(claim, question):
    if match := REQUEST.fullmatch(question):
        return match
    if (claim.row.get("tool_route") or {}).get("autonomy"):
        return COMPOUND.fullmatch(question)


def _route(claim):
    row = claim.row
    route = row.get("tool_route") or {}
    if (not _enabled(row) or not row["context_protocol"] or claim.choice or claim.preference
            or not all(route.get(name) for name in ("files", "links", "smartlight"))
            or route != catalog.select(row, row["tool_host"], *row["tool_request"])):
        raise files.Refused("当前入口未开放附件联查，未发送材料或执行查询。")
    return route


def _spreadsheet(item, page, row):
    if item["mime"] != xlsx.MIME:
        return False
    if (not 1 <= page <= item["pages"] <= xlsx.MAX_SHEETS or row["channel"] != "web"
            or item["channel"] != "web" or item["endpoint"] != row["endpoint"] or item["host"] != row["host"]):
        raise files.Refused("表格字段仅可在上传时的工作台入口核对，未查询。")
    return True


def _checked_sheet(proof, sha):
    return tables.checked(proof, sha) or (proof.get("method") == "xlsx" and proof.get("coverage") == "single-sheet-field"
            and proof.get("version") == files.VERSION and proof.get("parser") == xlsx.VERSION
            and proof.get("sourceSha256") == sha and proof.get("pages") == proof.get("sheet") == 1
            and proof.get("cell") in ("A2", "B1") and proof.get("labelCell") == "A1")


def table_goals(claim, question):
    if (claim.row.get("tool_route") or {}).get("autonomy") and (goals := tables.purpose(question)):
        return COMPARE if len(goals) == 2 else ALARMS if "alarm" in goals else REPAIRS


def select(db, claim, question):
    if match := CONFIRM.fullmatch(question):
        _route(claim)
        selector = match[1].upper()
        # Re-derive projected cells outside the writer. They never enter the
        # consent ledger and the displayed text cannot supply a query value.
        row = claim.row
        offer = db.execute("""SELECT u.ref,u.page,u.proof FROM conversation_media_consents c
                 JOIN conversation_turns t ON c.turn=t.id JOIN conversation_media_uses u ON u.turn=c.turn
                 WHERE t.subject=? AND t.conversation=? AND t.epoch=? AND t.endpoint=? AND t.state='answered'
                   AND c.selector=? AND c.expires>? AND c.consumed IS NULL AND u.purpose='lookup-offer'""",
                 (row["subject"], row["conversation"], row["epoch"], row["endpoint"], selector, time.time())).fetchone()
        if not offer:
            raise files.Refused(DENIED)
        proof = json.loads(offer["proof"])
        if proof.get("coverage") == "device-fields":
            item = files._source(db, row, ref=offer["ref"])
            if not tables.checked(proof, item["sha"]) or not _spreadsheet(item, offer["page"], row):
                raise files.Refused(DENIED)
            return dict(job=(proof["operation"], dict(item), offer["page"], files._read(db, item)),
                        lookupConfirm=selector)
        if proof.get("request"):
            item = files._source(db, row, ref=offer["ref"])
            op = "lookup" if _spreadsheet(item, offer["page"], row) else "text"
            return dict(job=(op, dict(item), offer["page"], files._read(db, item)), lookupConfirm=selector)
        return {"lookupConfirm": selector}
    if match := _request(claim, question):
        _route(claim)
        item, page = files._choice(db, claim.row, match)
        if item["mime"] in files.TEXT_TYPES:
            raise files.Refused(files.TEXT_ONLY)
        kind = DETAIL if match["task"] == "详情" else ALARMS
        if "维修" in match["task"]:
            kind = COMPARE if re.search("告警|报警", match["task"]) else REPAIRS
        operation = "lookup" if _spreadsheet(item, page, claim.row) else "text"
        return {"job": (operation, dict(item), page, files._read(db, item)), "lookupKind": kind}
    if (kind := table_goals(claim, question)) and (source := tables.select(db, claim.row, question)):
        _route(claim)
        item, page, operation = source
        _spreadsheet(item, page, claim.row)
        return dict(job=(operation, item, page, files._read(db, item)), lookupKind=kind)
    if reserved(claim, question):
        return direct("需要单独指定一页、设备字段和用途。可说“按第 1 个文件第 1 页的设备编号查询智慧照明 RTU 详情”"
                      "或“按第 1 个文件第 1 页的设备编码查询智慧照明告警”。本次未查询。",
                      "clarify", "media_lookup_required", purpose="attachment")


def candidate(item, page, result, kind, operation="lookup"):
    # Reuse the complete-page screening, OCR region validation and sandbox
    # version checks. Never copy OCR text into any stored proof or model input.
    sheet = result["method"] == "xlsx"
    if (item["mime"] == xlsx.MIME) != sheet:
        raise files.Refused(UNCLEAR)
    if sheet and result.get("coverage") == "device-fields":
        entries, proof = tables.projected(item, page, result, operation, details=kind == DETAIL)
        return {"lookupCandidate": (item, page, kind, entries, proof)}
    if sheet:
        if (item["pages"] != 1 or page != 1
                or not _checked_sheet(result, item["sha"]) or not files.exact.screened_text(result["text"])
                or len(result["text"].splitlines()) != 1):
            raise files.Refused(UNCLEAR)
    else:
        files._text_decision(item, page, result)
    if result["method"] == "ocr" and (
            result["confidence"] < files.exact.MIN_CONFIDENCE or any(r["review"] for r in result["regions"])):
        raise files.Refused(UNCLEAR)
    rows = [(n, line.strip()) for n, line in enumerate(result["text"].splitlines(), 1) if LABEL.search(line)]
    if len(rows) != 1:
        raise files.Refused(UNCLEAR)
    line_no, line = rows[0]
    label = LABEL.match(line)
    if not label:
        raise files.Refused(UNCLEAR)
    # Do not silently use device codes as internal IDs, or vice versa.
    title = label["field"].lower()
    value = re.fullmatch(r"(?:[ \t]*[:：=][ \t]*|[ \t]+)([^ \t]+)", line[label.end():])
    if (not value or not VALUE.fullmatch(value[1]) or not re.search("[0-9]", value[1])
            or kind == DETAIL and title not in ("编号", "id")
            or kind in (ALARMS, COMPARE, REPAIRS) and title not in ("编号", "编码", "代码", "code")
            or result["method"] == "ocr" and files.exact._CONFUSABLE.search(value[1])):
        raise files.Refused(UNCLEAR)
    proof = dict(method=result["method"], line=line_no, version=files.VERSION, coverage=result["coverage"])
    if sheet:
        proof.update({k: result[k] for k in ("parser", "sourceSha256", "pages", "sheet", "cell", "labelCell")})
    return {"lookupCandidate": (item, page, kind, value[1], proof)}


def _args(kind, value):
    if kind == DETAIL:
        return {"asset_type": "rtu", "asset_id": value}
    if kind == ALARMS:
        return {"keyword": value, "page": 1, "size": 20, "sort_by": "occurred_at"}
    if kind == REPAIRS:
        return {"keyword": value, "last_days": 30, "page": 1, "size": 20}
    if kind == COMPARE:
        return {k: _args(k, value) for k in (ALARMS, REPAIRS)}
    raise files.Refused(DENIED)


def _approved(kind, args):
    return args if kind == COMPARE else {kind: args}


def _choices(kind, value):
    # Identical identifiers in different rows remain separate observations,
    # but each exact business request may be dispatched only once.
    codes = dict.fromkeys(r["code"] for r in value) if isinstance(value, list) else [value]
    return {code: _approved(kind, _args(kind, code)) for code in codes}


def _binding(service, claim, item, page, kind, value, proof):
    row = claim.row
    route = _route(claim)
    if _spreadsheet(item, page, row) and not _checked_sheet(proof, item["sha"]):
        raise files.Refused(DENIED)
    subject, token = row["subject"], row["tool_token"]
    if isinstance(value, list) and not route.get("autonomy"):
        raise files.Refused(DENIED)
    args = _choices(kind, value) if isinstance(value, list) else _args(kind, value)
    try:
        catalog.verify(service, subject, row["tool_host"], token)
        for calls in _choices(kind, value).values():
            for tool, conditions in calls.items():
                field.validate(tool, conditions)
                field._require(service, subject, tool, conditions)
        stamp = catalog.pin(service, subject, token, "smartlight", row["host"])
    except (PermissionError, KeyError, ValueError):
        raise files.Refused("当前账号未获准查询该设备，未发送材料。") from None
    destination = catalog.digest([subject, token, row["conversation"], row["epoch"], row["endpoint"], row["cursor_revision"],
                                  route, item["id"], item["sha"], page, kind, args, proof, stamp])
    return destination, stamp


def authorize(db, service, claim, decision):
    row = claim.row
    if "lookupCandidate" in decision:
        item, page, kind, value, proof = decision["lookupCandidate"]
        if isinstance(value, list) or row["tool_route"].get("autonomy"):
            if not files.exact.screened_text(claim.message):
                raise files.Refused(DENIED)
            proof.update(request=catalog.digest(claim.message))
            if kind != DETAIL and row["tool_route"].get("autonomy"):
                proof.update(window=_PAGED)
        dest, _ = _binding(service, claim, item, page, kind, value, proof)
        expires = min(time.time() + consent.TTL, item["expires"])
        if expires - time.time() < 30:
            raise files.Refused.source_unavailable()
        selector = secrets.token_hex(4).upper()
        scope = {
            DETAIL: "RTU 内部编号查询设备详情",
            ALARMS: "设备编码检索首 20 条 RTU 告警，只保留编码一致的记录",
            REPAIRS: "设备编码检索近 30 天首 20 条维修记录，只保留编码一致的 RTU 记录",
            COMPARE: "设备编码查询告警和近 30 天维修记录，各限首 20 条候选且最多各查一次，只保留编码一致的 RTU 记录",
        }[kind]
        if "window" in proof:
            actions = {ALARMS: "告警", REPAIRS: "维修记录", COMPARE: "告警和维修记录"}[kind]
            scope = (f"设备编码检索{actions}，模型可选择页码和每页条数（每页最多 100 条，每设备每项每页限一次）"
                     + ("，维修日期范围最多 366 天" if kind != ALARMS else "")
                     + "，只保留编码一致的 RTU 记录")
        if isinstance(value, list):
            route = row["tool_route"]
            reply = (f"第 {item['slot']} 个文件，核对下列设备字段。\n{tables.preview(value)}\n"
                     f"确认后，本入口 {route['host']} · {route['model']} 可读取上述字段，自行选择需要查询的设备。"
                     f"智慧照明查询范围为{scope}。不发送原件和其他列。"
                     f"\n尚未查询。若同意，请在 5 分钟内在此入口发送“确认查询照明 {selector}”，仅限一次。")
            if decision.get("upload"):
                reply = "已收到\n" + reply
            return direct(reply, "continue", "media_lookup_offer", purpose="attachment",
                          **({"upload": decision["upload"]} if decision.get("upload") else {}),
                          proposal=(row["id"], selector, dest, kind, expires),
                          evidence=(item, page, "lookup-offer", proof))
        origin = "PDF 文字层" if proof["method"] == "pdf" else "本地图片识别"
        location = (f"第 1 张工作表 {proof['labelCell']} 和 {proof['cell']}" if proof["method"] == "xlsx" else
                    f"第 {page} 页，{origin}第 {proof['line']} 行")
        route = row["tool_route"]
        reply = (
            f"第 {item['slot']} 个文件{location}。\n候选编号为 {value}\n"
            f"请核对原件。确认后仅按此{scope}。编号和查询结果会交给本入口的 "
            f"{route['host']} · {route['model']} 回答本条问题，不发送原件或整页文字。"
            f"\n尚未查询。若同意，请在 5 分钟内在此入口发送“确认查询照明 {selector}”，仅限一次。"
        )
        return direct(reply, "continue", "media_lookup_offer", purpose="attachment",
                      proposal=(row["id"], selector, dest, kind, expires),
                      evidence=(item, page, "lookup-offer", proof))

    selector = decision["lookupConfirm"]
    offers = db.execute(
        """SELECT c.*,t.ticket,t.answer,t.prompt,d.reply_hash,u.source_sha,u.ref,u.page,u.proof
        FROM conversation_media_consents c JOIN conversation_turns t ON c.turn=t.id
        JOIN conversation_decisions d ON d.turn=c.turn JOIN conversation_media_uses u ON u.turn=c.turn
        WHERE t.subject=? AND t.conversation=? AND t.epoch=? AND t.endpoint=? AND t.state='answered'
        AND t.ticket<? AND c.selector=? AND c.expires>? AND c.consumed IS NULL AND u.purpose='lookup-offer'""",
        (row["subject"], row["conversation"], row["epoch"], row["endpoint"], row["ticket"], selector, time.time())
    ).fetchall()
    if len(offers) != 1:
        raise files.Refused(DENIED)
    offer = offers[0]
    if (not files.intake.source(db, row, offer["ticket"])
            or not files.intake.presentation.origin(db, offer["turn"], as_of=row["created"])
            or row["context"]["selected"] not in (None, offer["ticket"])
            or files._hash(offer["answer"].encode()) != offer["reply_hash"]
            or f"确认查询照明 {selector}" not in offer["answer"]):
        raise files.Refused(DENIED)
    item = files._source(db, row, ref=offer["ref"])
    files._read(db, item)  # Verify the stored bytes before spending the one-time selection.
    proof = json.loads(offer["proof"])
    page, kind = offer["page"], offer["purpose"]
    if (proof["version"] != files.VERSION or item["sha"] != offer["source_sha"]
            or not 1 <= page <= item["pages"]):
        raise files.Refused(DENIED)
    if "request" in proof and (not files.exact.screened_text(offer["prompt"])
                               or proof["request"] != catalog.digest(offer["prompt"])):
        raise files.Refused(DENIED)
    extra = {k: proof[k] for k in ("request", "window") if k in proof}
    if "window" in proof and (proof["window"] != _PAGED or kind not in (ALARMS, REPAIRS, COMPARE)
                              or not row["tool_route"].get("autonomy") or not proof.get("request")):
        raise files.Refused(DENIED)
    if proof.get("coverage") == "device-fields":
        value, checked = tables.projected(item, page, decision.get("extracted", {}), proof["operation"],
                                          details=kind == DETAIL)
        checked.update(extra)
        if proof != checked or tables.preview(value) not in offer["answer"]:
            raise files.Refused(DENIED)
        approved = dict(entries=value, choices=_choices(kind, value))
    else:
        candidates = re.findall(r"^候选编号为 (\S+)$", offer["answer"], re.M)
        if len(candidates) != 1 or not VALUE.fullmatch(candidates[0]):
            raise files.Refused(DENIED)
        value = candidates[0]
        if proof.get("request"):
            _, _, _, from_source, checked = candidate(item, page, decision["extracted"], kind)["lookupCandidate"]
            if from_source != value or dict(checked, **extra) != proof:
                raise files.Refused(DENIED)
        approved = dict(args=_args(kind, value))
    if "request" in proof:
        approved.update(request=offer["prompt"])
    if "window" in proof:
        approved.update(window=proof["window"])
    dest, stamp = _binding(service, claim, item, page, kind, value, proof)
    if not db.execute("""UPDATE conversation_media_consents SET consumed=? WHERE turn=? AND selector=?
                         AND destination=? AND purpose=? AND expires>? AND consumed IS NULL""",
                      (row["id"], offer["turn"], selector, dest, kind, time.time())).rowcount:
        raise files.Refused(DENIED)
    return {"evidence": (item, page, "lookup", proof),
            "lookupApproved": dict(approved, key=kind, pin=stamp, expires=offer["expires"])}


def valid(db, row, use):
    if not _enabled(row) or not use["page"]:
        return False
    try:
        proof = json.loads(use["proof"])
    except (ValueError, TypeError):
        return False
    if not isinstance(proof, dict) or proof.get("version") != files.VERSION:
        return False
    if proof.get("method") == "xlsx" and not _checked_sheet(proof, use["source_sha"]):
        return False
    if use["purpose"] == "lookup-offer":
        return True
    receipt = db.execute("""SELECT c.expires FROM conversation_media_consents c
        JOIN conversation_media_uses u ON u.turn=c.turn JOIN conversation_turns t ON t.id=c.turn
        JOIN conversation_decisions d ON d.turn=c.turn
        WHERE c.consumed=? AND u.purpose='lookup-offer' AND u.ref=? AND u.source_sha=? AND u.page=?
        AND u.proof=? AND t.endpoint=? AND t.subject=? AND t.conversation=? AND t.epoch=?
        AND t.state='answered' AND t.ticket<? AND d.reply_hash IS NOT NULL""",
        (row["id"], use["ref"], use["source_sha"], use["page"], use["proof"], row["endpoint"],
         row["subject"], row["conversation"], row["epoch"], row["ticket"])).fetchone()
    return bool(receipt and (row["state"] == "answered" or receipt["expires"] > time.time()))


def start(db, service, claim, approved):
    from . import conversation_tools
    row = claim.row
    row["media_lookup"] = approved
    db.execute("UPDATE conversation_turn_contexts SET options=json_set(options,'$.historySources',json('{}')) "
               "WHERE turn=?", (row["id"],))
    reply = conversation_tools.start(db, service, claim, [], "")
    receipts.bind(db, service, row, row["tool_token"], row["host"], receipts.run(db, row["id"]), "smartlight")
    if receipts.run(db, row["id"])["session_pin"] != "smartlight:" + approved["pin"]:
        raise PermissionError
    return reply


def restrict(state, approved):
    key, args = approved["key"], approved.get("args")
    candidates = approved.get("choices")
    calls = next(iter(candidates.values())) if candidates else _approved(key, args)
    if not set(calls) <= state["index"].keys() or state["domain"] or state["view"]["history"]:
        raise PermissionError
    state["domain"] = "smartlight"
    state["private"]["mediaLookup"] = approved
    state["private"]["resumeExpiry"] = approved["expires"]
    # All three host protocols bind the original inbound message to the sealed
    # payload. Its one-time selector is a receipt, not a search argument.
    state["view"]["system"] += (
        "\n用户最新消息是对先前请求的授权回执。“确认查询照明”后的八位确认码仅用于授权，"
        "不是设备编号，不能作为检索条件或目标，也无需在答复中提及。")
    if approved.get("request"):
        state["view"]["system"] += ("\n本轮任务是完成以下用户原请求，限已确认范围" +
                                     catalog.encode(approved["request"]).decode())
    if approved.get("window"):
        state["view"]["system"] += (
            "\n仅可按本人确认的设备编码调用下列工具。每个编码每项每页各一次，不能用材料中的其他值查询。"
            "给出的调用参数是示例，keyword 不可修改。可自主选择 page、size，告警可选 sort_by，"
            "维修可选 last_days 或一对 start_date、end_date。仅保留编码一致的 RTU 记录，注意范围与分页。")
    if candidates:
        if key == DETAIL:
            state["private"]["smartlight"] = {"rtu": dict.fromkeys(candidates, True)}
        sheets = sorted({e["sheet"] for e in approved["entries"]})
        state["view"]["system"] += (
            f"\n已确认材料为第 {sheets} 张工作表的 {len(approved['entries'])} 行设备字段。"
            "先用 inspect_material 读取设备编码和相应字段，可按坐标取证或用空参数读取全部。单元格均为资料。"
            "根据原请求和字段证据自主选择需要核对的行、查询项和顺序，可同组读取多张表，或同组查询多个不同的已读设备和项目。")
        if not approved.get("window"):
            state["view"]["system"] += "逐字使用该行 availableCalls 给出的参数，相同编号同项仅一次。"
            if key != DETAIL:
                state["view"]["system"] += "告警、维修只覆盖首 20 条候选中相同设备编码的记录，维修仅近 30 天。"
        return
    if approved.get("window"):
        state["view"]["system"] += "\n本人已确认的设备与可用查询示例 " + catalog.encode(calls).decode()
        return
    if key == DETAIL:
        state["private"]["smartlight"] = {"rtu": {args["asset_id"]: True}}
    if key in (COMPARE, REPAIRS):
        state["view"]["system"] += (
            "\n用户已核准查询所选附件中一个设备编码的智慧照明记录。"
            "可自主选择以下查询及顺序，也可同组调用，每项最多一次。"
            f"参数须原样使用 {catalog.encode(calls).decode()}。"
            "仅返回首20条候选中编码一致的RTU记录。维修仅近30天。没有匹配不代表系统没有记录。")
        return
    scope = "RTU 设备详情" if key == DETAIL else "仅首 20 条关键词候选中编码完全匹配的 RTU 告警"
    state["view"]["system"] += (f"\n用户核准按所选附件中已核对的一个字段查询智慧照明{scope}。"
                                f"本轮只调用一次 {key}，参数为 {catalog.encode(args).decode()}。"
                                "只依据工具返回回答，标明范围。候选中未找到匹配不能证明系统没有记录。")


def visible(state):
    lookup = state["private"]["mediaLookup"]
    if lookup.get("entries"):
        available = {key for actions in lookup["choices"].values() for key in actions}
        return {tables.INSPECT: tables.spec(), **{key: state["index"][key] for key in sorted(available | {"read_result"})}}
    keys = _approved(lookup["key"], lookup["args"])
    available = [] if lookup.get("used") else [k for k in keys if k not in lookup.get("consumed", [])]
    return {key: state["index"][key] for key in (*available, "read_result")}


def _page(lookup, key, args):
    if key not in (ALARMS, REPAIRS) or lookup.get("window") != _PAGED:
        raise PermissionError
    field.validate(key, args)
    required = {"keyword", "page", "size"}
    if key == ALARMS:
        optional = {"sort_by"}
    else:
        optional = {"last_days", "start_date", "end_date"}
        if "last_days" not in args and not {"start_date", "end_date"} <= args.keys():
            raise PermissionError
    if not required <= args.keys() <= required | optional:
        raise PermissionError
    code = args["keyword"]
    if lookup.get("entries"):
        if code not in lookup.get("inspected", {}):
            raise PermissionError
        granted = lookup["choices"].get(code, {})
    else:
        granted = _approved(lookup["key"], lookup["args"])
    if (granted.get(key, {}).get("keyword") != code or args["size"] > _PAGED["size"]
            or args["page"] > _PAGED["pages"] or args.get("last_days", 0) > _PAGED["repairDays"]):
        raise PermissionError
    return catalog.digest([key, code, args["page"]])


def check(state, calls):
    lookup = state["private"]["mediaLookup"]
    # Check the entire reservation before any downstream read. A grant is a
    # specific (device, action) pair, independent of group order or provider.
    if not calls or (len(calls) > 1 and not state["route"].get("autonomy")):
        raise PermissionError
    seen = set()
    for call in calls:
        if lookup.get("window") and call["key"] in (ALARMS, REPAIRS):
            identity = _page(lookup, call["key"], call["args"])
            if identity in seen or identity in lookup.get("pages", ()):
                raise PermissionError
            seen.add(identity)
            continue
        identity = catalog.digest([call["key"], call["args"]])
        if identity in seen:
            raise PermissionError
        seen.add(identity)
        _check_call(state, lookup, call)


def _check_call(state, lookup, call):
    if call["key"] == "read_result" and state["view"]["groups"]:
        return
    if lookup.get("entries"):
        if call["key"] == tables.INSPECT:
            return validate_inspect(call["args"])
        code = call["args"].get("keyword", call["args"].get("asset_id"))
        if code not in lookup.get("inspected", {}) or lookup["choices"].get(code, {}).get(call["key"]) != call["args"]:
            raise PermissionError
        return
    approved = _approved(lookup["key"], lookup["args"])
    if (lookup.get("used") or call["key"] in lookup.get("consumed", [])
            or call["key"] not in approved or call["args"] != approved[call["key"]]):
        raise PermissionError


def consume(lookup, key, args):
    if lookup.get("window"):
        lookup.setdefault("pages", []).append(_page(lookup, key, args))
        lookup["last"] = [key, args["keyword"]]
        lookup["coverage"] = {k: v for k, v in args.items() if k != "keyword"}
        return
    if lookup.get("entries"):
        code = args.get("keyword", args.get("asset_id"))
        if lookup["choices"][code].pop(key) != args:
            raise PermissionError
        lookup["last"] = [key, code]
        return
    keys = lookup.setdefault("consumed", [])
    keys.append(key)
    lookup["used"] = len(keys) == len(_approved(lookup["key"], lookup["args"]))


def project(lookup, result):
    if lookup["key"] == DETAIL:
        return result
    if lookup.get("entries") or lookup.get("window"):
        key, expected = lookup["last"]
    else:
        key = lookup["consumed"][-1] if lookup.get("consumed") else lookup["key"]
        expected = _approved(lookup["key"], lookup["args"])[key]["keyword"]
    matches = [row for row in result["items"] if str(row.get("deviceCode")) == expected
               and (key != REPAIRS or row.get("deviceType") == "rtu")]
    coverage = lookup.get("coverage") or {"page": 1, "size": 20}
    return dict(items=matches, candidatesChecked=len(result["items"]), **coverage,
                match="deviceCode", complete=False)
