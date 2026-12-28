"""Owner-selected OA scans and bounded exports. Only Central sees download handles."""

from copy import deepcopy
import re
import unicodedata

from agentbridge.adapters.seeyon_addressbook import (
    ADDRESSBOOK_EXPORT_CAPABILITY, ADDRESSBOOK_EXPORT_SOURCES, ADDRESSBOOK_GROUP_TYPES, _identifier,
)
from agentbridge.adapters.seeyon_documents import _certificate_title
from agentbridge.adapters.smartlight import SMARTLIGHT_REPORT_EXPORT_CAPABILITY

from . import conversation_tool_field as field, conversation_tool_oa as oa
from .conversation_oa_selection import ordinal
from .conversation_tasks import _authorize
from .conversation_tool_catalog import _tool, digest, domain
from .conversation_tool_oa_results import resolve
from .report_exports import (
    ADDRESSBOOK_REPORT_DOCUMENT_TYPE, SMARTLIGHT_REPORT_DOCUMENT_TYPE,
    addressbook_report_recipe, smartlight_report_recipe,
)

ADDRESS = "oa_addressbook_export"
REPORT = "smartlight_report_export"
ONE = "oa_certificate_prepare_download"
MANY = "oa_certificate_prepare_downloads"
KEYS = SINGLE_ONLY = frozenset({ADDRESS, REPORT, ONE, MANY})
_CAPABILITIES = {ADDRESS: ADDRESSBOOK_EXPORT_CAPABILITY, REPORT: SMARTLIGHT_REPORT_EXPORT_CAPABILITY}
_CERT_TYPES = {"software_copyright_certificate", "patent_certificate"}
_REF = dict(type="string", minLength=32, maxLength=32, pattern="^[a-f0-9]{32}$")
_REPORTS = {
    "alarm_analysis": ("smartlight_alarm_analysis", "告警|报警"),
    "lamp_alarm_analysis": ("smartlight_lamp_alarm_analysis", "单灯"),
    "leakage_analysis": ("smartlight_lamp_alarm_analysis", "单灯"),
    "asset_inventory": ("smartlight_asset_search", "资产|设施|清单|台账"),
    "inspection_progress": ("smartlight_inspection_task_detail", "巡检"),
    "energy_records": ("smartlight_energy_record_list", "能耗|用电"),
    "energy_analysis": ("smartlight_energy_analysis", "能耗|用电"),
    "lamp_survey_records": ("smartlight_lamp_survey_records", "单灯|灯杆"),
    "rtu_leakage_alarms": ("smartlight_rtu_leakage_alarm_list", "漏电"),
    "rtu_leakage_analysis": ("smartlight_rtu_leakage_analysis", "漏电"),
    "inspection_logs": ("smartlight_inspection_log_list", "巡检日志|巡检统计"),
    "maintenance_records": ("smartlight_maintenance_record_list", "检修|维修"),
}
_ADDRESS_FIELDS = {
    "person_search": {"query"},
    "department_members": {"departmentRef", "include_descendants", "query"},
    "group_members": {"group_type", "groupRef", "query"},
    "private_contacts": {"groupRef", "query"},
}


def _require(service, subject, credential, key, args):
    _authorize(service, subject, credential, {oa._scope(key) if key != REPORT else "smartlight:read"})
    service.user_grants.require_tool(subject, key, args)
    if key in _CAPABILITIES:
        capability = _CAPABILITIES[key]
        service.user_grants.require_capability(subject, capability, args)
        registry = field._REGISTERED["smartlight"] if key == REPORT else oa._REGISTERED
        if service.registry.get(capability) != registry.get(capability):
            raise PermissionError


def _schema(key):
    if key in (ONE, MANY):
        refs = dict(type="array", minItems=1, maxItems=20, uniqueItems=True, items=_REF)
        fields = {"candidateRef": _REF} if key == ONE else {"candidateRefs": refs}
        return _tool(key, "", fields, **fields)["parameters"]
    registry = field._REGISTERED["smartlight"] if key == REPORT else oa._REGISTERED
    schema = deepcopy(registry.get(_CAPABILITIES[key]).input_schema)
    fields = schema["properties"]
    for name, rule in fields.items():
        if rule["type"] == "string":
            rule.update(minLength=1, maxLength=200)
    if key == ADDRESS:
        for original, alias in (("department_id", "departmentRef"), ("group_id", "groupRef")):
            fields.pop(original)
            fields[alias] = _REF
    return schema


def definitions(service, subject, credential, route):
    if route.get("files") is not True:
        return []

    def allowed(key, **params):
        if route.get(domain(key)) is not True:
            return False
        try:
            _require(service, subject, credential, key, params)
            return True
        except (KeyError, PermissionError):
            return False

    tools = []
    selection = ("完整标题、文件名或上轮清单中的序号（displayPosition）、唯一版本"
                 if route.get("autonomy") else "完整标题或文件名")
    for key, description in [
        (ONE, f"下载本人按{selection}选定的单份 OA 证照。只用已核验候选的 candidateRef。"),
        (MANY, f"下载本人按{selection}选定的 1–20 份 OA 证照。按本人选择顺序一次提交全部不同 candidateRef，歧义先澄清。"),
    ]:
        if allowed(key):
            tools.append(dict(name=key, description=description, parameters=_schema(key)))
    groups = [g for g in ADDRESSBOOK_GROUP_TYPES if allowed(ADDRESS, source="group_members", group_type=g)]
    sources = [s for s in ADDRESSBOOK_EXPORT_SOURCES
               if (groups if s == "group_members" else allowed(ADDRESS, source=s))]
    if sources:
        schema = _schema(ADDRESS)
        fields = schema["properties"]
        fields["source"]["enum"] = sources
        fields["group_type"]["enum"] = groups
        if "department_members" not in sources:
            fields.pop("departmentRef")
            fields.pop("include_descendants")
        tools.append(dict(name=ADDRESS, parameters=schema, description=(
            "本人明确要求导出 OA 通讯录时生成 CSV，最多 500 行。姓名检索须传 query。"
            "部门和组先查组织树或组列表，再用 departmentRef 或 groupRef，组成员须传 group_type。")))
    types = [kind for kind in _REPORTS if allowed(REPORT, report_type=kind)]
    if types:
        schema = _schema(REPORT)
        schema["properties"]["report_type"]["enum"] = types
        tools.append(dict(name=REPORT, parameters=schema, description=(
            "本人明确指定的智慧照明报表导出 CSV，最多 500 行。设施清单须传 asset_type，巡检进度须传 task_id。"
            "leakage_analysis 是单灯告警旧名，支路漏电用 rtu_leakage_alarms 或 rtu_leakage_analysis。")))
    return tools


def validate(key, args):
    if key not in KEYS or type(args) is not dict:
        raise ValueError
    oa._validate(args, _schema(key))
    for k, value in args.items():
        if isinstance(value, str) and value.strip() != value:
            raise ValueError
    if key in (ONE, MANY):
        refs = [args["candidateRef"]] if key == ONE else args["candidateRefs"]
        if len(set(refs)) != len(refs) or not all(re.fullmatch("[a-f0-9]{32}", ref) for ref in refs):
            raise ValueError
    elif key == REPORT:
        kind = args["report_type"]
        if kind not in _REPORTS:
            raise ValueError
        field.validate(_REPORTS[kind][0], {k: v for k, v in args.items() if k != "report_type"})
        if kind == "inspection_progress" and {"clockin_user", "has_issues"} & args.keys() and not args.get("detail_date"):
            raise ValueError
    else:
        source = args["source"]
        if args.keys() - {"source", "search_type", "limit"} - _ADDRESS_FIELDS[source]:
            raise ValueError
        if (source == "person_search" and "query" not in args
                or source == "department_members" and "departmentRef" not in args
                or source == "group_members" and not {"groupRef", "group_type"} <= args.keys()):
            raise ValueError


def _certificates(state, key, args):
    private = state["private"]
    resumed = private.get("resume", {}).get("oa", {}).get("certificates", {})
    candidates = {**resumed, **{r: v for r, v in private.get("oa", {}).items() if v["kind"] == "candidateRef"}}
    refs = [args["candidateRef"]] if key == ONE else args["candidateRefs"]
    selected = []
    for ref in refs:
        item = candidates.get(ref)
        if (not item or item["kind"] != "candidateRef" or item.get("document_type") not in _CERT_TYPES
                or not item.get("title") or not item.get("filename")
                or not re.fullmatch(r"[a-zA-Z0-9_-]{32,128}", item.get("download_id", ""))):
            raise PermissionError
        selected.append(item)
    if len({s["download_id"] for s in selected}) != len(refs):
        raise ValueError
    return candidates, selected


def preflight(service, subject, credential, row, state, key, args):
    validate(key, args)
    if (row["subject"] != subject or state["route"].get("files") is not True
            or state["route"].get(domain(key)) is not True):
        raise PermissionError
    data = dict(args)
    if key == ADDRESS:
        for ref, field_name in (("departmentRef", "department_id"), ("groupRef", "group_id")):
            if ref in args:
                source = resolve(state, data.pop(ref), ref)
                if ref == "groupRef" and source["group_type"] != args.get("group_type", "private"):
                    raise PermissionError
                data[field_name] = _identifier(source[field_name], field_name)
    elif key == REPORT:
        field.validate_source(state, key, args)
    else:
        _certificates(state, key, args)
    _require(service, subject, credential, key, data)
    return data


# A request to explain, quote, defer or forbid delivery is never consent.
_UNCLEAR = re.compile(
    r"不|别|勿|禁止|拒绝|无需|取消|停止|暂缓|只查|仅查|只看|仅看|如果|假如|能否|是否|怎么|如何|"
    r"可否|吗|举例|例如|示例|引用|原话|翻译|复述|提示词|说明一下|解释|为什么|什么是|转发|转交|"
    r"发给(?!我)|发送给(?!我)|[?？“”‘’「」『』`'\"\n]"
)


def _text(value):
    return "".join(unicodedata.normalize("NFKC", value).split()).casefold()


def named_certificates(text, candidates):
    """Only complete, unambiguous names count in the answer and in the user's selection."""
    def literal(value):
        return unicodedata.normalize("NFKC", value).casefold().strip()

    labels = {}
    for ref, source in candidates.items():
        for label in (source.get("title"), source.get("filename")):
            if label and literal(label):
                labels.setdefault(literal(label), set()).add(ref)
    if not labels:
        return set()
    pattern = "|".join(re.escape(label) for label in sorted(labels, key=len, reverse=True))
    text = literal(text)
    named = set()
    for match in re.finditer(pattern, text):
        before, after = text[:match.start()], text[match.end():]
        if before[-1:].isalnum() and not before.endswith((
                "证照", "证书", "专利", "软著", "下载", "取件", "发给我", "发送给我", "选择", "把", "将",
                "为", "是", "有", "可见", "查到", "找到", "和", "及", "与", "或")):
            continue
        if (after[:1].isalnum() and not after.startswith((
                "和", "及", "与", "或", "以及", "的扫描件", "的证照", "的文件", "发给我", "下载", "已找到"))
                or re.match(r"[-_]|\.[a-z0-9]", after)):
            continue
        choices = labels[match[0]]
        if len(choices) != 1:
            return set()
        named.update(choices)
    return named


def certificate_positions(answer, candidates):
    """An ordinal belongs to an actual, contiguous presentation of one list."""
    numbered = re.compile(r"^\s*(?:\*\*)?([1-9][0-9]{0,2})[、.．)）]\s*(.+)$")
    positions = {}
    for line in answer.splitlines():
        match = numbered.fullmatch(line)
        if not match:
            if named_certificates(line, candidates):
                return {}
            continue
        refs = named_certificates(match[2], candidates)
        if len(refs) != 1 or int(match[1]) != len(positions) + 1:
            return {}
        ref, = refs
        if ref in positions:
            return {}
        positions[ref] = int(match[1])
    return positions if positions.keys() == named_certificates(answer, candidates) else {}


def _shown_selection(prompt, shown):
    """Verify the host's selection against sealed display positions, never search ranks."""
    if not shown or re.search(r"[0-9]\s+[0-9]", prompt):
        return []
    text = _text(prompt).rstrip("。!")
    command = r"(?:请|麻烦)?(?:帮我)?(?:下载|取件|发给我|发送给我)"
    target = r"(?:刚才|上次|上面|上一轮)?的?(?:oa)?(?:证照|专利|软著|证书)?(?:清单|列表)?(?:中|里)?的?"
    match = re.fullmatch(command + target + r"(.+)", text)
    if not match:
        return []
    choice = match[1]
    # Match version tokens as whole tokens, with a single candidate only.
    if re.fullmatch(r"v\d+(?:\.\d+){0,5}", choice):
        version = re.compile(r"(?<![a-z0-9])" + re.escape(choice) + r"(?![a-z0-9]|\.\d)")
        matches = [ref for ref, item in shown.items() if version.search(_text(item["title"]))]
        return matches if len(matches) == 1 else []
    if fragment := re.fullmatch(r"(?:文件名|标题)?(?:包含|含有|含)(.{2,120}?)的(?:那|这)?(?:一)?份", choice):
        matches = [ref for ref, item in shown.items()
                   if any(fragment[1] in _text(item[k]) for k in ("title", "filename"))]
        return matches if len(matches) == 1 else []
    positions = {source.get("displayPosition"): ref for ref, source in shown.items()}
    if len(positions) != len(shown) or positions.keys() != set(range(1, len(shown) + 1)):
        return []
    excepted = re.fullmatch(r"除了?(.+?)以?外,?(?:其余|其他|剩余)?(?:的)?(?:全部|所有|都要)?", choice)
    group = excepted[1] if excepted else choice
    number = r"[0-9一二三四五六七八九十百]+"
    if not re.fullmatch(rf"第{number}(?:[份个项件]?[、,和及]第?{number})*[份个项件]", group):
        return []
    try:
        refs = [positions[ordinal(n)] for n in re.findall(number, group)]
    except (KeyError, ValueError):
        return []
    if len(set(refs)) != len(refs):
        return []
    return ([positions[p] for p in sorted(positions) if positions[p] not in refs] if excepted else refs)


def _named_entry(prompt, state, kind, ref):
    """Only a unique named path in the returned hierarchy can resolve a tie."""
    source = resolve(state, ref, kind)
    name = _text(source.get("name") or "")
    if not name or name not in prompt:
        return False
    entries = state["private"]["oa"]
    candidates = {key: value for key, value in entries.items() if value["kind"] == kind
                  and name == _text(value.get("name") or "")}
    if len(candidates) == 1:
        return True
    scores = {}
    for key, entry in candidates.items():
        depth, seen = 0, {key}
        prefix = prompt[:prompt.find(name)]
        while parent := entry.get("parentRef"):
            if parent in seen:
                return False
            seen.add(parent)
            entry = resolve(state, parent, kind)
            label = _text(entry.get("name") or "")
            if not label:
                break
            match = re.search(re.escape(label) + r"(?:下属|下级|旗下|的|/|>|-|·)*$", prefix)
            if not match:
                break
            depth += 1
            prefix = prefix[:match.start()]
        scores[key] = depth
    return (prompt.count(name) == 1 and scores[ref] > 0
            and all(score < scores[ref] for key, score in scores.items() if key != ref))


def _address_intent(prompt, args, state):
    source = args["source"]
    private = source == "private_contacts" or args.get("group_type") == "private"
    if private != bool(re.search("私人|私有|私密", prompt)):
        return False
    if not re.search("通讯录|联系人|成员|名单", prompt) or _text(args.get("query", "")) not in prompt:
        return False
    if args.get("search_type") == "all" and not re.search("综合|全部字段|全字段", prompt):
        return False
    if args.get("include_descendants") and not re.search("下属|下级|子部门", prompt):
        return False
    if source == "private_contacts" and not args.get("query") and not args.get("groupRef"):
        return bool(re.search("全部|所有|完整", prompt))
    for ref in ("departmentRef", "groupRef"):
        if ref in args and not _named_entry(prompt, state, ref, args[ref]):
            return False
    return True


def _report_intent(prompt, args):
    kind = args["report_type"]
    if kind == "asset_inventory":
        types = {key for key, labels in field.ASSET_LABELS.items() if re.search(labels, prompt, re.I)}
        if (types != {args["asset_type"]} or re.search("告警|报警|漏电|检修|维修|能耗|巡检|电测", prompt)):
            return False
    elif not re.search(_REPORTS[kind][1], prompt, re.I):
        return False
    if kind in ("lamp_alarm_analysis", "leakage_analysis") and (
            not re.search("告警|报警", prompt) or "漏电" in prompt):
        return False
    if kind == "alarm_analysis" and re.search("单灯|漏电", prompt):
        return False
    for name in ("keyword", "group", "overhaul_user", "clockin_user", "alarm_type"):
        if name in args and _text(args[name]) not in prompt:
            return False
    days = re.search(r"(?:最近|近|过去)([0-9一二三四五六七八九十百]+)天", prompt)
    if days:
        try:
            length = int(days[1]) if days[1].isascii() else ordinal(days[1])
        except ValueError:
            return False
        if args.get("last_days") != length:
            return False
    return True


def _requested(text, state, key, args):
    prompt = _text(text)
    if _UNCLEAR.search(text) or _UNCLEAR.search(prompt) or len(prompt) > 4096:
        return False
    command = r"(?:^|请|帮我|麻烦|我要|我想|需要|直接|并|然后|顺便|同时|准备|[,。!])"
    if key in (ONE, MANY):
        if not re.search(command + r"(?:下载|取件|发给我|发送给我|(?:把|将).+(?:下载|发给我|发送给我))", prompt):
            return False
        candidates, _ = _certificates(state, key, args)
        refs = [args["candidateRef"]] if key == ONE else args["candidateRefs"]
        if state["route"].get("autonomy"):
            shown = state["private"].get("resume", {}).get("oa", {}).get("certificates", {})
            if selected := _shown_selection(text, shown):
                return refs == selected
        return set(refs) == named_certificates(text, candidates)
    if not re.search(command + r"(?:导出|(?:把|将).+导出)", prompt):
        return False
    return _address_intent(prompt, args, state) if key == ADDRESS else _report_intent(prompt, args)


def _effect_slot(row, state, key, args):
    """A separate effect needs a separate request. Filters cannot mint extra files."""
    text = row["prompt"]
    if not state["route"].get("autonomy") or key in (ONE, MANY):
        return 0 if _requested(text, state, key, args) else None
    if (_UNCLEAR.search(text) or _UNCLEAR.search(_text(text)) or len(text) > 4096
            or re.search(r"取消|或者|还是|改为|作废|假设|以下|如下|示范|二选一|转述", text)):
        return None
    # Keep each request's parameters together. Never pair the subject of
    # the first export with e.g. the date of a second export.
    parts = re.split(r"[。;；]|(?:[,，]?(?:然后|同时|顺便|再|另|并)|[,，])(?=(?:请)?导出)", text)
    for slot, part in enumerate(parts):
        if _requested(part.strip(), state, key, args):
            return slot
    return None


def _prepare(service, subject, key, state, args):
    _, selected = _certificates(state, key, args)
    session = service.sessions.find(user_subject=subject, system_id="oa")
    if not session or session["state"] != "active":
        return {"status": "login_required"}
    ids = []
    for source in selected:
        item = service.document_downloads.get(source["download_id"], include_document=True)
        if (item["user_subject"] != subject or item["system_id"] != "oa"
                or item["session_id"] != session["session_id"] or item["filename"] != source["filename"]
                or item["document_type"] != source["document_type"] or _certificate_title(item["filename"]) != source["title"]):
            raise PermissionError
        if item["state"] not in ("pending", "ready"):
            return {"status": "unavailable"}
        service.document_downloads.require_access(item)
        ids.append(item["download_id"])
    if key == ONE:
        payload = service.prepare_document_download(user_subject=subject, download_id=ids[0])
    else:
        payload = service.prepare_document_downloads(user_subject=subject, download_ids=ids)
    if payload["status"] in ("succeeded", "partial") or key == MANY and payload["status"] == "failed":
        files = [payload["file"]] if key == ONE else payload["files"]
        ready = [item["downloadId"] for item in files]
        failed = [item["downloadId"] for item in payload.get("errors", [])]
        status = "succeeded" if not failed else "partial" if ready else "failed"
        if (sorted(ready + failed) != sorted(ids) or status != payload["status"]
                or key == MANY and (payload["requestedCount"], payload["preparedCount"], payload["failedCount"])
                != (len(ids), len(ready), len(failed))):
            raise PermissionError
    return payload


def _export(service, host, row, key, data, reference):
    response = service.invoke(
        user_subject=row["subject"], capability_name=_CAPABILITIES[key], arguments=data,
        request_id=reference, idempotency_key=reference, host_type=host["agentHost"],
        host_instance_id=host["hostInstanceId"], host_run_id=row["run"], origin_endpoint_id=row["endpoint"])
    if response.get("status") in ("failed", "rejected"):
        return {"status": "login_required" if (response.get("error") or {}).get("code") == "LOGIN_REQUIRED"
                else "unavailable"}
    if response.get("status") != "succeeded":
        raise RuntimeError("Unknown export outcome")
    payload = response["result"]
    report = payload["report"]
    if (payload["status"] != "succeeded" or report["reportType"] != data.get("source", data.get("report_type"))
            or type(report["rowCount"]) is not int or not 0 <= report["rowCount"] <= data.get("limit", 500)):
        raise PermissionError
    system = domain(key)
    session = service.sessions.find(user_subject=row["subject"], system_id=system)
    item = service.document_downloads.get(payload["file"]["downloadId"], include_document=True)
    expected = (addressbook_report_recipe(arguments=data) if key == ADDRESS else
                smartlight_report_recipe(report_type=data["report_type"], arguments=data))
    kind = ADDRESSBOOK_REPORT_DOCUMENT_TYPE if key == ADDRESS else SMARTLIGHT_REPORT_DOCUMENT_TYPE
    if (not session or session["state"] != "active" or item["user_subject"] != row["subject"]
            or item["system_id"] != system or item["session_id"] != session["session_id"]
            or item["state"] != "ready" or item["document_type"] != kind or item["document"] != expected):
        raise PermissionError
    return payload


def execute(service, host, credential, row, state, key, args, call_id):
    subject, route, system = row["subject"], state["route"], domain(key)
    if route["host"] != host["agentHost"]:
        raise PermissionError
    data = preflight(service, subject, credential, row, state, key, args)
    slot = _effect_slot(row, state, key, args)
    if slot is None:
        return {"status": "confirmation_required",
                "nextStep": "请本人明确要求导出并指定来源和筛选条件，或从已显示的清单中明确选择证照。"}
    pin = oa.pin if system == "oa" else field.pin
    before = pin(service, subject, credential, {system: True})
    family = key if key in _CAPABILITIES else "certificates"
    target = data if key in _CAPABILITIES else sorted(s["download_id"] for s in _certificates(state, key, args)[1])
    reference = digest([row["subject"], row["id"], row["endpoint"], family, target])
    receipts = state["private"].setdefault("fileReceipts", {})
    # Older in-flight turns used one slot per family. Keep those frozen.
    receipt_key = family if not route.get("autonomy") or family in receipts else f"{family}/{slot}"
    previous = next((r for r in receipts.values() if r["reference"] == reference), None)
    if previous:
        if previous["authority"] != before:
            raise PermissionError
        return previous["result"]
    if receipt_key in receipts:
        if not route.get("autonomy"):
            raise PermissionError
        return {"status": "confirmation_required", "nextStep": "该项已按原条件处理。请明确另一份文件的条件。"}
    try:
        payload = (_export(service, host, row, key, data, reference) if key in _CAPABILITIES
                   else _prepare(service, subject, key, state, args))
        _require(service, subject, credential, key, data)
        if pin(service, subject, credential, {system: True}) != before:
            raise PermissionError
        if payload["status"] in ("succeeded", "partial"):
            from .conversation_tool_delivery import stage
            details = stage(service, row, state, kind=system, payload=payload, reference=reference)
            if key in _CAPABILITIES:
                report = payload["report"]
                details.update(reportType=report["reportType"], rowCount=report["rowCount"],
                               truncated=report.get("metadata", {}).get("truncated") is True)
            result = dict(status=payload["status"], result=details)
        elif payload["status"] in ("failed", "unavailable", "login_required"):
            result = {"status": "login_required" if payload["status"] == "login_required" else "unavailable"}
        else:
            raise RuntimeError("Unknown file preparation outcome")
        if key == MANY and payload["status"] in ("succeeded", "partial", "failed"):
            failed = {item["downloadId"] for item in payload["errors"]}
            selected = _certificates(state, key, args)[1]
            details = result.setdefault("result", {"fileCount": 0})
            details.update(failedCount=len(failed), items=[
                dict(candidateRef=ref, prepared=item["download_id"] not in failed)
                for ref, item in zip(args["candidateRefs"], selected, strict=True)])
    except ValueError as exc:
        # Once the call has started a validation error can no longer be treated
        # as a correctable model argument that invites another execution.
        raise RuntimeError("Unconfirmed file preparation outcome") from exc
    receipts[receipt_key] = dict(reference=reference, authority=before, result=result)
    return result
