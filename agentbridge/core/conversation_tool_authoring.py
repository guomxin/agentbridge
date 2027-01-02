"""Personal drafts for a current, verified shared endpoint. No publishing or business execution."""
import re
from contextlib import closing
from copy import deepcopy

from agentbridge.workspace.skill_model_route import checked_binding, request_evaluation_origin, snapshot
from agentbridge.workspace.telegram_pilot_links import mirror_binding, mirror_pair_proof

from .business_skills import skill_bundle
from . import conversation_tool_skill_choices as choices
from . import conversation_tool_preferences as preferences, conversation_tool_evaluations as evaluations
from . import conversation_tool_drafts as drafts, conversation_tool_skill_resources as resources
from .chat_mirror import public_mirror_text
from .conversation_tasks import _authorize
from .conversation_tool_catalog import _tool, digest
from .endpoint_instances import endpoint_instances
from .skill_contracts import SkillAuthoringData, SkillProposal
from .skill_quality import validate_cases
from .user_grants import UserGrantConflict

_PREFIX = "agentbridge_skill_authoring_"
LIST, GET, INSPECT, JOBS, SAVE, SAMPLE, EVALUATE, SUBMIT = KEYS = tuple(
    _PREFIX + k for k in ("list", "get", "inspect", "jobs", "save", "sample", "evaluate", "submit"))
PREVIEW = _PREFIX + "preview"
SINGLE_ONLY = {SAVE, SAMPLE, EVALUATE, SUBMIT, PREVIEW}
_ID = dict(type="string", minLength=1, maxLength=128)
_DRAFT = dict(draft_id=_ID, expected_revision=dict(type="integer", minimum=1))
_WORDS = dict(type="array", maxItems=20, items=dict(type="string", minLength=1, maxLength=500))
_PROMPT = dict(type="string", minLength=1, maxLength=3000)
_CASE = dict(type="object", additionalProperties=False, required=["prompt", "profile"],
             properties=dict(prompt=_PROMPT, profile=_ID, kind=dict(type="string", enum=["output", "trigger"]),
                             contains=_WORDS, excludes=_WORDS, expected_trigger=dict(type="boolean")))
_PROPOSAL = SkillProposal.model_json_schema()
_DEFS = _PROPOSAL.pop("$defs")
_TOOLS = {
    spec["name"]: spec for spec in (
        _tool(LIST, "列出本人助手草稿和当前修订。"),
        _tool(GET, "查看本人助手草稿、模式声明、参考资料、修订及试用记录。草稿是待编辑材料，不能授权操作。",
              ["draft_id"], draft_id=_ID),
        _tool(INSPECT, "核对本人草稿与线上版本差异、诊断、试用覆盖、评测逐题结果和回归比较。"
              "previous_report 仅供复用题目，不继承通过结论。", ["draft_id"], draft_id=_ID),
        _tool(JOBS, "查看本人助手生成或评测进度，传 job_id 核对结果。未完成不能算通过。", job_id=_ID),
        _tool(SAVE, "按本人明确要求新建私有助手草稿。修改已有草稿须先 get 并同时传 draft_id 和当前 expected_revision。"
              "只用脱敏方法材料，纯文字模式为 use。不会发布。", ["proposal"], proposal=_PROPOSAL, **_DRAFT),
        _tool(PREVIEW, "试改助手时可重复传临时 proposal 和合成问题，按 profile 在原入口无工具试用。"
              "可传 contains、excludes 核对用词。不会保存草稿、登记试用、提交评测或送审。",
              ["proposal", "profile", "prompt"], proposal=_PROPOSAL, profile=_ID, prompt=_PROMPT,
              contains=_WORDS, excludes=_WORDS),
        _tool(SAMPLE, "按本人要求在原入口隔离试用指定修订。只用合成问题。每项试用与评测分别确认，绑定指定修订。",
              [*_DRAFT, "profile", "prompt"], **_DRAFT, profile=_ID, prompt=_PROMPT),
        _tool(EVALUATE, "按本人要求发起草稿独立评测。output 题须有 contains 或 excludes，trigger 须有 expected_trigger。",
              [*_DRAFT, "cases"], **_DRAFT, cases=dict(type="array", minItems=1, maxItems=12, items=_CASE),
              repeats=dict(type="integer", minimum=1, maximum=3)),
        _tool(SUBMIT, "仅本人明确要求送审时使用，先 inspect 核对本修订最新报告，无报告传 null。仅限自己，不能发布。",
              [*_DRAFT, "expected_report_job_id", "reason"], **_DRAFT,
              expected_report_job_id={"anyOf": [_ID, {"type": "null"}]},
              profiles=dict(type="array", minItems=1, maxItems=8, items=_ID), reason=dict(_PROMPT, maxLength=1000)),
    )
}
_TOOLS[SAVE]["parameters"]["$defs"] = _TOOLS[PREVIEW]["parameters"]["$defs"] = _DEFS
_TOOLS.update(resources.TOOLS)
for _key in (GET, INSPECT, JOBS):
    _TOOLS[_key]["parameters"]["properties"]["metadataOnly"] = dict(type="boolean")
    _TOOLS[_key]["description"] += "仅核对版本、状态或准备导出时传 metadataOnly=true。"

# Preserve the original non-autonomous contract, including the old descriptions
# and $defs. Never mutate a shared schema while constructing a user's catalog.
_LEGACY_TOOLS = {key: spec for key, spec in _TOOLS.items() if key != PREVIEW}
_LEGACY_TOOLS[resources.COMPOSITION] = resources.LEGACY_COMPOSITION
_TOOLS = deepcopy(_TOOLS)
_TOOLS[EVALUATE]["parameters"]["properties"]["cases"]["items"]["properties"]["feedback_id"] = evaluations.FEEDBACK
_TOOLS[INSPECT]["description"] += "可核对本人已报告的试用及反馈编号，再关联待评测题。"
_TOOLS[GET]["description"] += "display=list 展示试用记录，按原序号选择。"
for _key, _extras, _description in (
    (LIST, dict(taskCode=choices.CODE, includeSources=dict(type="boolean")),
     "可传 includeSources=true 列出本人已展示、已完成的来源任务及 taskRef，也可传一个 taskCode。"),
    (INSPECT, dict(proposal=_PROPOSAL, expected_revision=_DRAFT["expected_revision"]),
     "附 proposal 与 expected_revision 可对比改稿的实际差异，不保存。"),
    (SAVE, dict(taskRef=choices.REF, taskRefs=choices.TASKS), "用 list 的 taskRefs 关联最多五个来源。确认后保存。"),
    (SUBMIT, dict(audienceRefs=choices.AUDIENCE),
     "本人另行明确共享给指定接收人时，传 recipients 返回的 audienceRefs。不会发布。"),
):
    _TOOLS[_key]["parameters"]["properties"].update(_extras)
    _TOOLS[_key]["description"] = _TOOLS[_key]["description"].replace("仅限自己，不能发布。", "默认仅自己。") + _description
_TOOLS[INSPECT]["parameters"]["$defs"] = _DEFS
KEYS = (*KEYS, *resources.KEYS)
_EXTENSIONS = (drafts, preferences, evaluations)
_BY_KEY = {key: adapter for adapter in _EXTENSIONS for key in adapter.KEYS}
SINGLE_ONLY = SINGLE_ONLY.union(*(adapter.SINGLE_ONLY for adapter in _EXTENSIONS))
OPENCLAW_KEYS = frozenset(_BY_KEY)
# PREVIEW invokes the origin model. INSPECT with a proposed revision is
# the local comparison. A retry can start the same outbound work as a new job.
_MODEL_CALLS = {PREVIEW, SAMPLE, EVALUATE, evaluations.GENERATE, evaluations.RETRY}


def permitted(key, limits):
    if limits.get("noHistory") and key in {JOBS, drafts.ADOPT, evaluations.CANCEL, evaluations.RETRY, evaluations.REGRESSION}:
        return False
    if (limits.get("previewOnly") or limits.get("noFetch")) and key in SINGLE_ONLY:
        return False
    if limits.get("noSend"):
        return key not in _MODEL_CALLS | {SUBMIT, drafts.EXPORT, drafts.EXPORT_STANDARD}
    return True


def topic(message):
    return bool(re.search(r"助手.{0,12}(?:草稿|试用|评测|送审|创作|组合|检索|参考资料|可选资料|待测题|回归|生成|申请|共享|接收人|设置|偏好|沉淀|提炼|反馈|指标|评价)"
                          r"|(?:创作|新建|创建|保存|试用|评测|送审|检索|查找|组合|生成|归档|恢复|撤回|导出|导入|采纳|反馈).{0,12}助手"
                          r"|(?:试跑|测试|评估).{0,6}(?:助手|草稿)|(?:试用|评测|送审).{0,6}草稿"
                          r"|草稿修订|助手后台任务|草稿助手|助手生成进度", message))


def definitions(service, subject, credential, route):
    if route.get("authoring") is not True or route.get("host") not in {"nanobot", "pi", "openclaw"}:
        return []
    _authorize(service, subject, credential, set())
    tools = dict(_TOOLS if route.get("autonomy") else _LEGACY_TOOLS)
    if route["host"] == "openclaw" or route.get("autonomy") is True:
        for adapter in _EXTENSIONS:
            tools.update(adapter.TOOLS)
        if not route.get("autonomy"):
            tools[preferences.FEEDBACK] = preferences.LEGACY_FEEDBACK
            tools[evaluations.SAVE] = evaluations.LEGACY_SAVE
            tools[evaluations.GENERATE] = evaluations.LEGACY_GENERATE
            tools[drafts.IMPORT_STANDARD] = drafts.LEGACY_IMPORT
    return [spec for key, spec in tools.items()
            if (key not in SINGLE_ONLY or route.get("authoringManage") is True)
            and (key not in (drafts.EXPORT, drafts.EXPORT_STANDARD) or route.get("files") is True)]


def pin(service, subject, credential, route):
    _authorize(service, subject, credential, set())
    return digest([subject, "personal-drafts-v1"])


def _safe(value):
    if isinstance(value, str):
        if not public_mirror_text(value):
            raise ValueError
    elif isinstance(value, dict):
        for k, v in value.items():
            _safe(k)
            _safe(v)
    elif isinstance(value, list):
        for item in value:
            _safe(item)


def validate(key, args):
    if key in _BY_KEY:
        return _BY_KEY[key].validate(key, args)
    if key in resources.KEYS:
        _safe(args)
        return resources.validate(key, args)
    if key not in _TOOLS:
        raise PermissionError
    schema = _TOOLS[key]["parameters"]
    if (not isinstance(args, dict) or set(args) - schema["properties"].keys()
            or not set(schema["required"]).issubset(args)):
        raise ValueError
    _safe(args)
    if key == PREVIEW:
        SkillProposal.model_validate(args["proposal"])
        for field in ("contains", "excludes"):
            words = args.get(field, [])
            if (not isinstance(words, list) or len(words) > 20
                    or any(not isinstance(w, str) or not w.strip() or len(w) > 500 for w in words)):
                raise ValueError
        if any(not isinstance(args[k], str) or not args[k].strip() for k in ("profile", "prompt")):
            raise ValueError
    else:
        from .conversation_tool_oa import _validate
        if key == EVALUATE:
            # Normalization discards fields that do not apply to the case kind.
            _validate(args["cases"], schema["properties"]["cases"])
        extra = {"metadataOnly", "taskCode", "includeSources", "taskRef", "taskRefs", "audienceRefs"} & args.keys()
        for field in extra:
            _validate(args[field], schema["properties"][field])
        SkillAuthoringData.model_validate({k: v for k, v in args.items() if k not in extra})
        if ("taskCode" in args and "includeSources" in args or "taskRef" in args and "taskRefs" in args
                or args.get("metadataOnly") and "proposal" in args
                or key == INSPECT and ("proposal" in args) != ("expected_revision" in args)):
            raise ValueError
    for field in args:
        value = args[field]
        if value is None and field != "expected_report_job_id":
            raise ValueError
        if isinstance(value, str) and len(value) > schema["properties"][field].get("maxLength", 128):
            raise ValueError
    if ("draft_id" in args) != ("expected_revision" in args) and key in SINGLE_ONLY:
        raise ValueError
    if args.get("expected_revision", 1) < 1:
        raise ValueError
    if key == SUBMIT and "profiles" in args:
        profiles = args["profiles"]
        if not 1 <= len(profiles) <= 8 or any(len(p) > 128 for p in profiles) or len(set(profiles)) != len(profiles):
            raise ValueError
    if key == EVALUATE:
        if not 1 <= args.get("repeats", 1) <= 3:
            raise ValueError
        for case in validate_cases(args["cases"]):
            if not isinstance(case["profile"], str):
                raise ValueError
        if any("profile" not in c or c.get("feedback_id", "") is None for c in args["cases"]):
            raise ValueError


def _binding(service, subject, credential, host, row):
    """Construct origin from the accepted endpoint, never from model arguments or current defaults."""
    identity = service._task_plan_authority_resolver(credential, set())
    if identity["user_subject"] != subject or identity["token_id"] != credential:
        raise PermissionError
    with service.workspace._connect() as db:
        db.execute("BEGIN")
        ep = db.execute("""SELECT * FROM client_endpoints WHERE endpoint_id=? AND user_subject=?
            AND state='active' AND agent_host=? AND client_type=?""",
            (row["endpoint"], subject, host["agentHost"], row["channel"])).fetchone()
        if not ep:
            raise PermissionError
        channel = "workspace" if row["channel"] == "web" else "telegram"
        source = dict(channel=channel, endpointKey=ep["endpoint_key"], conversationRef=ep["conversation_ref"])
        if channel == "telegram" and host["agentHost"] != "openclaw":
            web = mirror_binding(db, subject, host["hostInstanceId"], endpoint_instances(db, subject))
            if not web:
                raise PermissionError
            source.update(endpointId=row["endpoint"],
                          pairingRef=mirror_pair_proof(db, subject, web, ep["external_subject"]))
        origin = request_evaluation_origin(service, identity, host, {"io.agentbridge/skill-evaluation-origin": source})
        return snapshot(service.workspace, db, subject, telegram_origin=origin)


def preflight(service, subject, credential, row, state, key, args):
    validate(key, args)
    if (not permitted(key, state.get("limits", {}))
            or row["subject"] != subject or state["route"].get("authoring") is not True
            or state["route"].get("channel") != row["channel"] or state["route"].get("host") != state["binding"]["agentHost"]
            or not state["route"].get("autonomy") and not topic(state["view"]["prompt"]) and state.get("domain") != "authoring"):
        raise PermissionError
    if not state["route"].get("autonomy") and ({"taskCode", "includeSources", "taskRef", "taskRefs", "audienceRefs"} & args.keys()
                                               or key == INSPECT and "proposal" in args):
        raise PermissionError
    if key in SINGLE_ONLY:
        if state["route"].get("authoringManage") is not True:
            raise PermissionError
    if key in _BY_KEY:
        if state["route"]["host"] != "openclaw" and not state["route"].get("autonomy"):
            raise PermissionError
        _binding(service, subject, credential, state["binding"], row)
        return _BY_KEY[key].preflight(service, subject, credential, row, state, key, args)
    if key in resources.KEYS:
        resources.preflight(service, subject, state, key, args)
    if key == PREVIEW:
        if not state["route"].get("autonomy"):
            raise PermissionError
    elif key in SINGLE_ONLY:
        if "draft_id" in args:
            draft = service.skill_authoring.get(subject, args["draft_id"])
            if draft["state"] == "archived" or draft["revision"] != args["expected_revision"]:
                raise ValueError
        if key == SAVE and {"taskRef", "taskRefs"} & args.keys():
            choices.provenance(service, row, state, args)
        if key == EVALUATE and any("feedback_id" in c for c in args["cases"]):
            with closing(service.skill_authoring.store.connect()) as db:
                evaluations.check_links(db, subject, state, args["draft_id"], args["cases"])
        if key in (SAMPLE, EVALUATE):
            if not callable(service.skill_authoring.workbench._bound_completion):
                raise PermissionError
            profiles = draft["bundle"]["manifest"]["profiles"]
            if any(case["profile"] not in profiles for case in (args["cases"] if key == EVALUATE else [args])):
                raise ValueError
        if key == SUBMIT:
            choices.audience(service, subject, state, args)
            modes = list(draft["bundle"]["manifest"]["profiles"])
            if not set(args.get("profiles", modes)) <= set(modes):
                raise ValueError
            with closing(service.skill_authoring.store.connect()) as db:
                current = service.skill_authoring.workbench.latest_report(
                    db, subject, args["draft_id"], args["expected_revision"])
            if args["expected_report_job_id"] != (current or {}).get("job_id"):
                raise ValueError
            state["private"]["reviewProfiles"] = args.get("profiles", modes)
        if key == SAVE and "draft_id" in args and choices.proof_for(state["private"], "editing", args["draft_id"]) != [
                args["draft_id"], args["expected_revision"]]:
            raise ValueError
        if key == SUBMIT and choices.proof_for(state["private"], "inspection", args["draft_id"]) != [
                args["draft_id"], args["expected_revision"], args["expected_report_job_id"]]:
            raise ValueError
    return _binding(service, subject, credential, state["binding"], row)


def summary(state, key, args):
    """Resolve this proposal's private references for its signed confirmation."""
    data, private = dict(args), state["private"]
    if key == SUBMIT:
        people = data.pop("audienceRefs", [])
        data["共享范围"] = ["本人"] + [private["reviewChoices"][r]["name"] for r in people]
        if "reviewProfiles" in private:
            data["profiles"] = private["reviewProfiles"]
            if args.get("expected_report_job_id") is None:
                data["本修订评测"] = "无报告"
    if task := data.pop("taskRef", None):
        data["taskRefs"] = [task]
    if refs := data.pop("taskRefs", []):
        data["来源任务"] = [_pick(private["taskChoices"][r], "code", "skill_id", "version", "profile") for r in refs]
    if ref := data.pop("sampleRef", None):
        data["来源试用"] = private["sampleChoices"][ref]
    if key == drafts.IMPORT_STANDARD:
        if "draft_id" in args:
            data.update(private["importSource"])
        else:
            package = args["package"] if "package" in args else drafts._package(state["view"]["prompt"], args["package_name"])
            data.update(文件=sorted(package["files"]), 摘要=digest(package))
    return data


def _pick(value, *fields):
    return {k: value[k] for k in fields if k in value}


def _report(report):
    # Only assertion outcomes are evidence. Do not forward raw model replies or routing and usage data.
    result = _pick(report, "job_id", "revision", "repeats", "passed", "display_scores", "limitations",
                   "verification", "semantic_review_required")
    if isinstance(report.get("rows"), list):
        result["rows"] = [
            {**_pick(row, "variant", "case", "repeat", "passed", "skipped"),
             "checks": [_pick(check, "rule", "value", "passed") for check in row.get("checks") or []]}
            for row in report["rows"]]
    return result


def _job(job, *, detail=False):
    result = job.get("result") or {}
    item = {**_pick(job, "job_id", "kind", "state", "draft_id", "revision", "name", "attempts",
                    "progress", "created_at", "updated_at"),
            **_pick(result, "passed", "saved", "classification"),
            "progress_stats": _pick(job.get("progress_stats") or {}, "completed", "total", "model_calls",
                                    "elapsed_ms", "unrecorded_calls_possible")}
    if job["kind"] == "generation" and result:
        # draft_id on the queue row is the input (often null), not the newly saved revision.
        item["generated"] = _pick(result, "draft_id", "revision", "skill_id")
        item["has_candidate"] = isinstance(result.get("candidate"), dict)
    if detail and job["kind"] == "evaluation" and result:
        item["evaluation"] = {**_report(result), **_pick(result, "cases")}
    return item


def _read(authoring, owner, key, args, state):
    private = state["private"]
    args = dict(args)
    metadata_only = args.pop("metadataOnly", False)
    if key == LIST:
        return {"items": [_pick(item, "draft_id", "skill_id", "revision", "state", "name", "review_state",
                                "published_version", "updated_at")
                          for item in authoring.list(owner)["items"]]}
    if key == JOBS:
        result = authoring.dispatch(owner, "jobs", args)
        for job in ([result] if "job_id" in args else result["items"]):
            private.setdefault("jobs", {})[job["job_id"]] = [
                job.get(k) for k in ("kind", "state", "draft_id", "revision", "updated_at", "attempts")]
        if "job_id" in args:
            return _job(result, detail=not metadata_only)
        return {"items": [_job(item) for item in result["items"]]}
    draft = authoring.get(owner, args["draft_id"])
    bundle = drafts._revision(authoring, owner, draft["draft_id"], draft["revision"], archived=True)
    if metadata_only:
        # Only the original endpoint can claim a package. This revision check cannot authorize submission.
        choices.remember(private, "inspection", [draft["draft_id"], draft["revision"]])
        return {**_pick(draft, "draft_id", "revision", "state"), "name": bundle["manifest"]["name"]}
    result = {**_pick(draft, "draft_id", "revision", "state", "tested_profiles"),
              **_pick(bundle["manifest"], "name", "description", "selection", "executionMode"),
              "profiles": list(bundle["manifest"]["profiles"])}
    if key == GET:
        choices.remember(private, "editing", [draft["draft_id"], draft["revision"]])
        return {**result, "skill_id": draft["skill_id"], "instructions": bundle["resources"]["SKILL.md"],
                "profile_details": bundle["manifest"]["profiles"],
                **_pick(bundle["manifest"], "required_resources", "standard_metadata"),
                "references": {k: v for k, v in bundle["resources"].items() if k != "SKILL.md"},
                "revisions": [_pick(r, "revision", "created_at", "published") for r in draft["revisions"]],
                "tests": [choices.sample(private, draft, {**item, **_pick(t, "prompt")})
                          if state["route"].get("autonomy") and not state.get("limits", {}).get("noHistory") else item
                          for t in draft["tests"]
                          if (item := _pick(t, "test_id", "revision", "profile", "status", "finished_at"))]}
    if "proposal" in args:
        result["candidate"] = choices.compare(authoring, draft, bundle, args)
    inspection = authoring.dispatch(owner, "inspect", {"draft_id": args["draft_id"]})
    if feedback := evaluations.reviewed_feedback(authoring, owner, state, draft, inspection):
        result["feedback"] = feedback
    report = inspection["evaluation"] or {}
    if authoring.get(owner, draft["draft_id"])["revision"] != draft["revision"]:
        raise ValueError
    choices.remember(private, "inspection", [draft["draft_id"], draft["revision"], report.get("job_id")])
    return {**result, **_pick(inspection, "diagnostics", "diff", "published_version", "conversation_modes",
                              "previous_report", "comparison", "publication_evidence"),
            "changed": [v["field"] for v in inspection["diff"]],
            "expected_report_job_id": report.get("job_id"), "evaluation": _report(report)}


def history_source(state, key, result):
    """Freeze identifiers, never draft material, job outputs or shared links."""
    if key == LIST:
        return [[i["draft_id"], i["revision"]] for i in result["items"]]
    if key in (GET, INSPECT, evaluations.PENDING):
        return [[result["draft_id"], result["revision"]]]
    if key == JOBS:
        return [j["job_id"] for j in (result["items"] if "items" in result else [result])]
    if key == preferences.REQUESTS:
        return [[r["request_id"], r["draft_id"], r["draft_revision"]] for r in result["items"]]
    if key == preferences.RECIPIENTS:
        return [digest(state["private"]["reviewChoices"][r["recipientRef"]]) for r in result["items"]]
    if key in (preferences.PREFERENCES_GET, preferences.SCOPES_GET, preferences.METRICS):
        return []
    raise PermissionError


def history_authority(db, service, owner, key, source):
    if key in (LIST, GET, INSPECT, evaluations.PENDING):
        records = [db.execute("""SELECT d.skill_id,r.content_hash FROM skill_drafts d
            JOIN skill_draft_revisions r USING(draft_id)
            WHERE d.owner_subject=? AND d.draft_id=? AND r.revision=?""",
                              (owner, draft, revision)).fetchone() for draft, revision in source]
    elif key == JOBS:
        records = [db.execute("SELECT input_hash FROM skill_jobs WHERE owner_subject=? AND job_id=?",
                              (owner, job)).fetchone() for job in source]
    elif key == preferences.REQUESTS:
        records = [db.execute("""SELECT content_hash FROM skill_review_requests WHERE owner_subject=?
            AND request_id=? AND draft_id=? AND draft_revision=?""",
                              (owner, *request)).fetchone() for request in source]
    elif key == preferences.RECIPIENTS:
        if not set(source) <= {digest(item) for item in choices._directory(service, owner)}:
            raise PermissionError
        return source
    elif key == preferences.SCOPES_GET:
        return [preferences._scope(db, owner)[0]]
    elif key in (preferences.PREFERENCES_GET, preferences.METRICS):
        return [owner]
    else:
        raise PermissionError
    if not all(records):
        raise PermissionError
    return [list(record) for record in records]


def _save(authoring, owner, data):
    if "draft_id" in data:
        # Never erase them as a side effect of a simple instruction edit.
        bundle = authoring.get(owner, data["draft_id"])["bundle"]
        data["proposal"] = choices.merged(bundle, data["proposal"])
    return authoring.dispatch(owner, "save", data)


def _sample(service, owner, data, binding, check_current):
    authoring = service.skill_authoring
    complete = authoring.workbench._bound_completion
    if not callable(complete) or authoring.workspace_trial_receipt(owner, data):
        raise PermissionError
    start = authoring.dispatch(owner, "test", data)
    row = authoring.workspace_trial_receipt(owner, data)
    if (not row or row["status"] != "running" or row["test_id"] != start["test_id"]
            or start["mode"] != "isolated_sample" or start["prompt"] != data["prompt"]):
        raise PermissionError
    output = _complete(service, owner, data, start["bundle"], binding, check_current)
    current = authoring.get(owner, data["draft_id"])
    if current["revision"] != data["expected_revision"] or current["state"] == "archived":
        raise PermissionError
    result = authoring.dispatch(owner, "test_result", {"test_id": row["test_id"], "output": output})
    return {**result, "output": output}


def _complete(service, owner, data, candidate, binding, check_current):
    complete = service.skill_authoring.workbench._bound_completion
    if not callable(complete) or data["profile"] not in candidate["manifest"]["profiles"]:
        raise ValueError
    bundle = skill_bundle({"snapshot": candidate, "profile": data["profile"]})
    _safe(bundle["content"])
    system = "仅按给定模式输出合成样例及不足。不能调用工具，不能执行真实业务。\n" + data["profile"] + "\n" + bundle["content"]
    check_current()
    checked_binding(service.workspace, owner, binding)
    reply = complete(owner, binding, system, data["prompt"])
    output = public_mirror_text(reply.get("text"), maximum=16000)
    if reply.get("execution") != "tool_free_completion" or not output:
        raise PermissionError
    check_current()
    checked_binding(service.workspace, owner, binding)
    return output


def _preview(service, owner, args, binding, check_current):
    # The candidate is normalized exactly like a new draft, but never enters
    # the authoring ledger. A transient test cannot satisfy publication gates.
    candidate = service.skill_authoring.normalize("transient-preview", args["proposal"])
    output = _complete(service, owner, args, candidate, binding, check_current)
    return dict(output=output, saved=False, recorded=False, candidateHash=candidate["content_hash"],
                missing=[w for w in args.get("contains", []) if w not in output],
                unexpected=[w for w in args.get("excludes", []) if w in output])


def execute(service, host, credential, row, state, key, args, call_id, *, check_current):
    owner, authoring = row["subject"], service.skill_authoring
    if state["binding"] != {k: host[k] for k in state["binding"]}:
        raise PermissionError
    if key in SINGLE_ONLY and key != PREVIEW and not state.get("confirmed"):
        raise PermissionError
    try:
        binding = preflight(service, owner, credential, row, state, key, args)
        if key in _BY_KEY:
            if key in SINGLE_ONLY:
                check_current()
            reply = _BY_KEY[key].execute(service, host, credential, row, state, key, args, call_id,
                                         check_current=check_current)
            _safe(reply)
            return reply
        if key == PREVIEW:
            result = _preview(service, owner, args, binding, check_current)
        elif key in resources.KEYS:
            result = resources.read(service, host, row, state, key, args, check_current)
        elif key not in SINGLE_ONLY:
            result = _read(authoring, owner, key, args, state)
            if key == LIST and "taskCode" in args:
                result["source"], = choices.sources(service, row, state, args["taskCode"])
            elif key == LIST and args.get("includeSources"):
                result["sources"] = choices.sources(service, row, state)
        else:
            check_current()
            identity = [owner, state["actionId"], key]
            data = {**args, "request_key": "unified:draft:" + digest(identity)}
            if key == SAMPLE:
                result = _sample(service, owner, data, binding, check_current)
            elif key == SAVE:
                if state["route"].get("autonomy"):
                    data["provenance"] = choices.provenance(service, row, state, args)
                    data.pop("taskRef", None)
                    data.pop("taskRefs", None)
                result = _save(authoring, owner, data)
            elif key == EVALUATE:
                if not callable(authoring.workbench._bound_completion):
                    raise PermissionError
                result = _job(authoring.dispatch(owner, "evaluate", data, telegram_origin=binding["telegram_origin"]))
            else:
                if data.pop("audienceRefs", None):
                    data["audience"] = choices.audience(service, owner, state, args)
                result = authoring.dispatch(owner, "submit", data)
        _safe(result)
        return {"status": "succeeded", "result": result}
    except KeyError:
        return {"status": "not_found"}
    except UserGrantConflict:
        return {"status": "conflict"}
