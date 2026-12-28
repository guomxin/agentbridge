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
    "alarm_analysis": "smartlight_alarm_analysis",
    "lamp_alarm_analysis": "smartlight_lamp_alarm_analysis",
    "leakage_analysis": "smartlight_lamp_alarm_analysis",
    "asset_inventory": "smartlight_asset_search",
    "inspection_progress": "smartlight_inspection_task_detail",
    "energy_records": "smartlight_energy_record_list",
    "energy_analysis": "smartlight_energy_analysis",
    "lamp_survey_records": "smartlight_lamp_survey_records",
    "rtu_leakage_alarms": "smartlight_rtu_leakage_alarm_list",
    "rtu_leakage_analysis": "smartlight_rtu_leakage_analysis",
    "inspection_logs": "smartlight_inspection_log_list",
    "maintenance_records": "smartlight_maintenance_record_list",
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
        field.validate(_REPORTS[kind], {k: v for k, v in args.items() if k != "report_type"})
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
    if not state.get("confirmed"):
        raise PermissionError
    pin = oa.pin if system == "oa" else field.pin
    before = pin(service, subject, credential, {system: True})
    family = key if key in _CAPABILITIES else "certificates"
    target = data if key in _CAPABILITIES else sorted(s["download_id"] for s in _certificates(state, key, args)[1])
    reference = digest([subject, state["actionId"], row["endpoint"], family, target])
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
    return result
