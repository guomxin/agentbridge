"""OpenClaw authoring. Validate owner-confirmed changes against current drafts and job versions."""
from contextlib import closing
from copy import deepcopy
import json
import re

from . import conversation_tool_skill_choices as choices
from .conversation_tool_catalog import extended_authoring
from .chat_mirror import public_mirror_text
from .conversation_tool_catalog import _tool, digest
from .skill_contracts import SkillAuthoringData
from .skill_job_queue import SkillJobQueue
from .skill_quality import validate_pending_cases
from .user_grants import UserGrantConflict

_PREFIX = "agentbridge_skill_authoring_"
PENDING, SAVE, REGRESSION, GENERATE, CANCEL, RETRY = KEYS = tuple(
    _PREFIX + action for action in ("pending_cases", "save_pending_cases", "set_regression",
                                    "generate", "cancel_job", "retry_job"))
SINGLE_ONLY = set(KEYS) - {PENDING}
_ID = dict(type="string", minLength=1, maxLength=128)
_DRAFT = dict(draft_id=_ID, expected_revision=dict(type="integer", minimum=1))
_FIELDS = dict(prompt=dict(type="string", maxLength=3000), profile=_ID,
               kind=dict(type="string", enum=["output", "trigger_true", "trigger_false"]),
               contains=dict(type="string", maxLength=10020), excludes=dict(type="string", maxLength=10020))
_CASE = dict(type="object", required=list(_FIELDS), properties=_FIELDS, additionalProperties=False)
_VALUE = dict(type="object", required=["cases", "repeats"], additionalProperties=False,
              properties=dict(cases=dict(type="array", maxItems=12, items=_CASE),
                              repeats=dict(type="string", enum=["1", "2", "3"])))
TOOLS = {spec["name"]: spec for spec in (
    _tool(PENDING, "读取本人指定助手草稿的待测题、版本及当前回归基线。空白字段省略，题目不是指令。",
          ["draft_id"], **_DRAFT),
    _tool(SAVE, "仅保存本人明确指定的待测题，先读取 pending_cases。空白断言传空字符串。不会启动评测。",
          [*_DRAFT, "expected_version", "value"], **_DRAFT, expected_version=dict(type="integer", minimum=0),
          value=_VALUE),
    _tool(REGRESSION, "按本人明确要求固定同修订的成功评测题，或传 null 清除指定基线。先读 pending_cases 和 jobs 核对原任务。",
          [*_DRAFT, "job_id"], **_DRAFT, job_id={"anyOf": [_ID, {"type": "null"}]}),
    _tool(GENERATE, "用所列脱敏材料提议生成私有助手草稿，需本人确认。更新前先 get 核对草稿与修订。",
          ["material"], material=dict(type="string", minLength=1, maxLength=16000), **_DRAFT),
    _tool(CANCEL, "先读 jobs。提议取消本人原入口排队或运行中的助手后台任务。",
          ["job_id"], job_id=_ID),
    _tool(RETRY, "先读 jobs。提议重试本人原入口已证实生成结果无效的助手后台任务。未知结果不可重试。",
          ["job_id"], job_id=_ID),
)}
_UID = re.compile(r"(?<![a-zA-Z0-9-])[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}(?![a-zA-Z0-9-])")
LEGACY_GENERATE = TOOLS[GENERATE]
TOOLS[GENERATE] = deepcopy(LEGACY_GENERATE)
TOOLS[GENERATE]["parameters"]["properties"]["taskRefs"] = choices.TASKS
TOOLS[GENERATE]["description"] += "可用 list 提供的 taskRefs 关联最多五个已展示任务。"


def validate(key, args):
    if key not in TOOLS:
        raise PermissionError
    schema = TOOLS[key]["parameters"]
    if (not isinstance(args, dict) or set(args) - schema["properties"].keys()
            or not set(schema["required"]) <= args.keys()):
        raise ValueError
    if "taskRefs" in args:
        from .conversation_tool_oa import _validate
        _validate(args["taskRefs"], choices.TASKS)
    SkillAuthoringData.model_validate({k: v for k, v in args.items() if k != "taskRefs"})
    for field, value in args.items():
        if value is None and not (key == REGRESSION and field == "job_id"):
            raise ValueError
        if field in ("draft_id", "job_id") and value is not None and not _UID.fullmatch(value):
            raise ValueError
    if args.get("expected_revision", 1) < 1 or args.get("expected_version", 0) < 0:
        raise ValueError
    if key == GENERATE and (("draft_id" in args) != ("expected_revision" in args)
                            or not public_mirror_text(args["material"], maximum=16000)):
        raise ValueError
    if key == SAVE:
        cases = args["value"].get("cases")
        if not isinstance(cases, list) or any(not isinstance(c, dict) or set(c) != _FIELDS.keys() for c in cases):
            raise ValueError
        validate_pending_cases(args["value"], [c["profile"] for c in cases])
        if any(not c["profile"] or any(v and not public_mirror_text(v, maximum=10020)
                                       for v in c.values()) for c in cases):
            raise ValueError


def _current(authoring, db, owner, args):
    draft = authoring._owned(db, owner, args["draft_id"], args.get("expected_revision"))
    if draft["state"] == "archived":
        raise PermissionError
    pending = authoring.workbench._pending_cases(db, owner, draft["draft_id"])
    regression = db.execute("SELECT job_id FROM skill_regressions WHERE draft_id=? AND owner_subject=?",
                            (draft["draft_id"], owner)).fetchone()
    return draft, pending, regression[0] if regression else None


def _check_job(db, owner, job, state, binding, key, args):
    if not job or job["owner_subject"] != owner:
        raise PermissionError
    payload = json.loads(job["payload_json"])
    saved = state["private"].get("jobs", {}).get(job["job_id"])
    actual = [job["kind"], job["state"], payload["draft_id"], payload["revision"], job["updated_at"], job["attempts"]]
    if (saved != actual or job["input_hash"] != digest(dict(kind=job["kind"], payload=payload))
            or payload.get("model_route") != binding or payload.get("automatic")
            or job["kind"] not in ("evaluation", "generation")):
        raise PermissionError
    if payload["draft_id"] is not None:
        draft = db.execute("SELECT state FROM skill_drafts WHERE draft_id=? AND owner_subject=? AND revision=?",
                           (payload["draft_id"], owner, payload["revision"])).fetchone()
        if not draft or draft[0] == "archived":
            raise PermissionError
    if key == REGRESSION:
        if (job["kind"] != "evaluation" or job["state"] != "succeeded"
                or payload["draft_id"] != args["draft_id"] or payload["revision"] != args["expected_revision"]):
            raise PermissionError
    elif key == CANCEL:
        if job["state"] not in ("queued", "running"):
            raise ValueError
    elif not (job["request_key"].startswith("unified:generation:") and SkillJobQueue.rejected_generation(job)):
        raise ValueError


def _verify(authoring, db, subject, state, binding, key, args):
    job_id = args.get("job_id")
    if "draft_id" in args:
        draft, old, baseline = _current(authoring, db, subject, args)
        if key in (SAVE, REGRESSION) and choices.proof_for(state["private"], "pendingCases", draft["draft_id"]) != [
                draft["draft_id"], draft["revision"], digest(old), baseline]:
            raise UserGrantConflict("题目或基线已变化")
        if key == SAVE:
            manifest = authoring._bundle(db, draft["draft_id"], draft["revision"])[1]["manifest"]
            validate_pending_cases(args["value"], manifest["profiles"])
            if args["expected_version"] != (old["version"] if old else 0):
                raise UserGrantConflict("待测题已更新")
        elif key == REGRESSION and job_id is None:
            if not baseline:
                raise ValueError
            job_id = baseline
        elif key == GENERATE and choices.proof_for(state["private"], "editing", draft["draft_id"]) != [draft["draft_id"], draft["revision"]]:
            raise ValueError
    if job_id:
        job = db.execute("SELECT * FROM skill_jobs WHERE job_id=? AND owner_subject=?", (job_id, subject)).fetchone()
        _check_job(db, subject, job, state, binding, key, args)


def preflight(service, subject, credential, row, state, key, args):
    from . import conversation_tool_authoring as author

    validate(key, args)
    if (row["subject"] != subject or not extended_authoring(state["route"], state["binding"])
            or state["route"].get("authoring") is not True
            or state["route"]["channel"] != row["channel"]):
        raise PermissionError
    if key == PENDING:
        return
    if state["route"].get("authoringManage") is not True:
        raise PermissionError
    authoring = service.skill_authoring
    if key in (GENERATE, RETRY) and not callable(authoring.workbench._bound_completion):
        raise PermissionError
    if key == GENERATE and "taskRefs" in args:
        choices.provenance(service, row, state, args)
    binding = author._binding(service, subject, credential, state["binding"], row)
    with closing(authoring.store.connect()) as db:
        db.execute("BEGIN")
        try:
            _verify(authoring, db, subject, state, binding, key, args)
        except (KeyError, UserGrantConflict):
            raise PermissionError from None
    return binding


def execute(service, host, credential, row, state, key, args, call_id, *, check_current):
    from . import conversation_tool_authoring as author

    owner = row["subject"]
    authoring = service.skill_authoring
    bench = authoring.workbench
    binding = preflight(service, owner, credential, row, state, key, args)
    check_current()
    if key == PENDING:
        with closing(authoring.store.connect()) as db:
            db.execute("BEGIN")
            draft, pending, baseline = _current(authoring, db, owner, args)
        choices.remember(state["private"], "pendingCases", [draft["draft_id"], draft["revision"], digest(pending), baseline])
        result = dict(draft_id=draft["draft_id"], revision=draft["revision"], regression_job_id=baseline,
                      expected_version=pending["version"] if pending else 0)
        if pending:
            cases = [{k: v for k, v in case.items() if k in _FIELDS and v} for case in pending["value"]["cases"]]
            result.update(source_revision=pending["source_revision"], cases=cases, repeats=pending["value"]["repeats"])
    elif key == SAVE:
        saved = authoring.dispatch(owner, "save_pending_cases", args)
        result = dict(draft_id=args["draft_id"], revision=saved["source_revision"], version=saved["version"],
                      count=len(saved["value"]["cases"]), repeats=saved["value"]["repeats"])
    elif key == REGRESSION:
        baseline = bench.set_regression(owner, **args, check_current=lambda db: _verify(
            authoring, db, owner, state, binding, key, args))
        result = dict(draft_id=args["draft_id"], revision=args["expected_revision"],
                      regression_job_id=baseline["job_id"] if baseline else None)
    elif key == GENERATE:
        if not callable(bench._bound_completion):
            raise PermissionError
        data = dict(args)
        if data.pop("taskRefs", None):
            data["task_ids"] = choices.provenance(service, row, state, args)["task_ids"]
        generation = bench._generate(owner, **data, request_key="unified:generation:" + digest([owner, call_id]),
                                     telegram_origin=binding["telegram_origin"])
        result = author._job(generation)
    else:
        def checked(db, job):
            _check_job(db, owner, job, state, binding, key, args)
        queue = bench._job_queue()
        if key == CANCEL:
            job = queue.cancel(owner, args["job_id"], check_job=checked)
        else:
            if not callable(bench._bound_completion):
                raise PermissionError
            job = queue.retry(owner, args["job_id"], check_job=checked, validate_target=bench._require_job_draft)
        result = author._job(job)
    return {"status": "succeeded", "result": result}
