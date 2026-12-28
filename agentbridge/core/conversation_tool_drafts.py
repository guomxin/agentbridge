"""Verified OpenClaw draft commands. Model-visible receipts never contain exported packages."""
from contextlib import closing
from hashlib import sha256
import json
from pathlib import PurePosixPath
import re
import time

from .conversation_tool_catalog import extended_authoring
from .conversation_tool_catalog import _tool, digest, encode
from .skill_contracts import SkillProposal
from .skill_quality import import_standard
from .user_grants import UserGrantConflict

_PREFIX = "agentbridge_skill_authoring_"
RESTORE, ARCHIVE, EXPORT, EXPORT_STANDARD, IMPORT_STANDARD, ADOPT = KEYS = tuple(
    _PREFIX + name for name in ("restore", "archive", "export", "export_standard", "import_standard", "adopt"))
SINGLE_ONLY = set(KEYS)
_ID = dict(type="string", minLength=1, maxLength=128)
_REV = dict(type="integer", minimum=1, maximum=500)
_DRAFT = dict(draft_id=_ID, expected_revision=_REV)
TOOLS = {spec["name"]: spec for spec in (
    _tool(RESTORE, "把本人指定的旧修订恢复为新草稿修订。须先 inspect 核对当前修订，并明确目标修订号。不会发布。",
          [*_DRAFT, "target_revision"], **_DRAFT, target_revision=_REV),
    _tool(ARCHIVE, "仅按本人明确要求归档指定草稿。须先 inspect 核对当前修订。保留已发布版本。",
          _DRAFT, **_DRAFT),
    _tool(EXPORT, "导出本人指定的助手草稿包。须先 inspect 核对当前修订。原件仅由原入口交付。",
          _DRAFT, **_DRAFT),
    _tool(EXPORT_STANDARD, "导出本人指定的助手草稿为标准 Agent Skills 文件包。须先 inspect 核对当前修订。",
          _DRAFT, **_DRAFT),
    _tool(IMPORT_STANDARD, "仅导入本人在本轮原文提供的标准文件包，保存为新草稿。不要转录文件或自行生成。",
          ["package_name"], package_name=dict(type="string", minLength=1, maxLength=64)),
    _tool(ADOPT, "仅按本人要求采纳指定生成任务的成功候选。若更新原草稿，先 inspect 并同时传入草稿编号与当前修订。",
          ["job_id"], job_id=_ID, **_DRAFT),
)}

_EXPORTS = {EXPORT, EXPORT_STANDARD}
_UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"


def validate(key, args):
    if key not in TOOLS:
        raise PermissionError
    schema = TOOLS[key]["parameters"]
    if (not isinstance(args, dict) or set(args) - schema["properties"].keys()
            or not set(schema["required"]) <= args.keys()
            or ("draft_id" in args) != ("expected_revision" in args)):
        raise ValueError
    for field, value in args.items():
        if field.endswith("revision"):
            if type(value) is not int or not 1 <= value <= 500:
                raise ValueError
        elif field == "package_name":
            if not isinstance(value, str) or not re.fullmatch(r"[a-z0-9-]{1,64}", value):
                raise ValueError
        elif not isinstance(value, str) or not re.fullmatch(_UUID, value):
            raise ValueError


def _safe(value):
    from .chat_mirror import public_mirror_text
    if isinstance(value, str):
        if value and (not public_mirror_text(value, maximum=65536)
                      or re.search(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}|(?<!\d)1[3-9]\d{9}(?!\d)", value)):
            raise PermissionError
    elif isinstance(value, dict):
        for k, v in value.items():
            _safe(k)
            _safe(v)
    elif isinstance(value, list):
        for item in value:
            _safe(item)


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _package(prompt, name=None):
    # Accept exactly the owner's literal package. Never consume model-generated files,
    # fetched URLs, another turn's text, or instructions following an enclosed package.
    match = re.fullmatch(r"(?:请)?(?:帮我|为我)?导入(?:为)?(?:一个|一份)?标准助手草稿[：:]?\s*"
                         r"```(json|markdown|md)\s*\n(.+?)\n```", prompt.strip(), re.S)
    if not match or "```" in match[2]:
        raise PermissionError
    if match[1] == "json":
        package = json.loads(match[2], object_pairs_hook=_unique)
    else:
        package = {"format": "agentskills.files.v1", "files": {"SKILL.md": match[2]}}
    if not isinstance(package, dict) or set(package) != {"format", "files"}:
        raise ValueError
    proposal = import_standard(package)
    SkillProposal.model_validate(proposal)
    if not proposal["instructions"].strip() or len(proposal["instructions"]) > 40000:
        raise ValueError
    for ref in proposal["references"]:
        path = PurePosixPath(ref)
        if (not ref.startswith("references/") or path.suffix != ".md" or str(path) != ref
                or ".." in path.parts or "\\" in ref or ":" in ref):
            raise ValueError
    if name is not None and proposal["name"] != name:
        raise PermissionError
    _safe(package)
    return package


def explicit(prompt):
    """Recognize isolated restore and literal import syntax before document routing."""
    if not isinstance(prompt, str):
        return None
    if re.fullmatch(r"(?:请)?(?:为我|帮我|给我)?恢复(?:我的)?助手草稿\s*(?:" + _UUID +
                    r'|“[^“”\n]{1,100}”|「[^「」\n]{1,100}」|"[^"\n]{1,100}")\s*'
                    r"(?:到|至|为)\s*(?:第|修订号?|版本)?\s*[1-9]\d{0,2}\s*版?[。！!]?", prompt.strip()):
        return "restore"
    if "导入" not in prompt or "标准助手草稿" not in prompt:
        return None
    try:
        _package(prompt)
        return "import"
    except (PermissionError, ValueError, RecursionError, TypeError):
        return None


def _revision(authoring, owner, draft_id, rev, *, archived=False, target=None):
    from .skill_turn_sources import material

    with closing(authoring.store.connect()) as db:
        db.execute("BEGIN")
        draft = authoring._owned(db, owner, draft_id, rev)
        if (draft["state"] == "archived" and not archived
                or target and (target > rev or target == rev and draft["state"] != "archived")):
            raise PermissionError
        source, bundle = authoring._bundle(db, draft_id, target or rev)
        ref = json.loads(source["provenance_json"]).get("conversation") or {}
        if ref.get("source") == "unified":
            material(db, authoring.service, owner, ref)
        if (source["content_hash"] != bundle["content_hash"]
                or digest({k: bundle[k] for k in ("manifest", "resources")}) != source["content_hash"]):
            raise PermissionError
        return bundle


def _object(authoring, owner, private, args, *, restore=False):
    did, rev = args["draft_id"], args["expected_revision"]
    from .conversation_tool_skill_choices import proof_for
    if proof_for(private, "editing", did) != [did, rev] and proof_for(private, "inspection", did)[:2] != [did, rev]:
        raise PermissionError
    current = _revision(authoring, owner, did, rev, archived=restore)
    title = current["manifest"]["name"]
    choices = [re.escape(did)]
    with closing(authoring.store.connect()) as db:
        # The ordinary owner listing is capped at 100. Include archived names in disambiguation.
        matches = db.execute("""SELECT d.draft_id FROM skill_drafts d JOIN skill_draft_revisions r
                   ON r.draft_id=d.draft_id AND r.revision=d.revision WHERE d.owner_subject=?
                   AND json_extract(r.payload_json,'$.manifest.name')=? LIMIT 2""", (owner, title)).fetchall()
    if [match[0] for match in matches] == [did]:
        choices.extend(re.escape(left + title + right) for left, right in (("“", "”"), ("「", "」"), ('"', '"')))
    return (r"(?:我的)?(?:助手草稿|草稿助手|助手|草稿)\s*(?:" + "|".join(choices)
            + r")(?:\s*(?:当前)?(?:第|修订号?|版本)\s*" + str(rev) + r"\s*版?)?")


def _candidate(authoring, owner, private, args):
    job_id = args["job_id"]
    job = authoring.workbench.jobs(owner, job_id)
    stamp = [job.get(k) for k in ("kind", "state", "draft_id", "revision", "updated_at", "attempts")]
    result = job.get("result") or {}
    if (private.get("jobs", {}).get(job_id) != stamp or stamp[:2] != ["generation", "succeeded"]
            or not isinstance(result.get("candidate"), dict) or result.get("saved")
            or job["draft_id"] and stamp[2:4] != [args.get("draft_id"), args.get("expected_revision")]):
        raise PermissionError
    with closing(authoring.store.connect()) as db:
        db.execute("BEGIN")
        item = db.execute("""SELECT payload_json FROM skill_jobs WHERE owner_subject=? AND job_id=?
                    AND state='succeeded' AND NOT EXISTS (SELECT 1 FROM skill_authoring_events
                    WHERE owner_subject=? AND kind='candidate.adopted' AND object_id=?)""",
                    (owner, job_id, owner, job_id)).fetchone()
        if not item:
            raise PermissionError
        authoring.workbench._shared_material(db, owner, json.loads(item[0]))
    _safe(result["candidate"])


def preflight(service, subject, credential, row, state, key, args):
    try:
        _check(service, subject, row, state, key, args)
    except (KeyError, UserGrantConflict) as exc:
        raise PermissionError from exc


def _check(service, subject, row, state, key, args):
    validate(key, args)
    private, route = state["private"], state["route"]
    prompt = state["view"]["prompt"]
    if (row["subject"] != subject or row["prompt"] != prompt or private.get("draftCommand")
            or route.get("authoring") is not True or route.get("authoringManage") is not True
            or route.get("channel") != row["channel"] or not extended_authoring(route, state["binding"])
            or key in _EXPORTS and route.get("files") is not True):
        raise PermissionError
    authoring = service.skill_authoring
    if key == IMPORT_STANDARD:
        _package(prompt, args["package_name"])
    else:
        target = _object(authoring, subject, private, args, restore=key == RESTORE) if "draft_id" in args else ""
        if key == RESTORE:
            action = r"恢复(?:到|至|为)?\s*(?:第|修订号?|版本)?\s*" + str(args["target_revision"]) + r"\s*版?"
            command = r"(?:恢复\s*" + target + r"\s*(?:到|至|为)\s*(?:第|修订号?|版本)?\s*" + str(
                args["target_revision"]) + r"\s*版?|(?:将|把)?" + target + r"\s*" + action + ")"
        elif key == ADOPT:
            _candidate(authoring, subject, private, args)
            suffix = (r"(?:到|更新到|替换)\s*" + target) if target else r"(?:为|另存为)新(?:助手)?草稿"
            command = r"(?:采纳|采用)(?:助手)?(?:生成)?(?:任务|候选)\s*" + args["job_id"] + r"\s*(?:的候选)?" + suffix
        elif key == ARCHIVE:
            command = r"(?:归档\s*" + target + r"|(?:将|把)" + target + r"\s*归档)"
        else:
            format_name = r"(?:标准|Agent Skills )" if key == EXPORT_STANDARD else r"(?:原生|原格式)?"
            command = r"导出\s*" + format_name + r"\s*" + target + r"(?:包)?"
            if key == EXPORT_STANDARD:
                command = r"(?:" + command + r"|导出\s*" + target + r"(?:为|的)标准(?:格式|包))"
        if not re.fullmatch(r"(?:请)?(?:为我|帮我|给我)?" + command + r"[。！!]?", prompt.strip()):
            raise PermissionError
        if key == RESTORE:
            _revision(authoring, subject, args["draft_id"], args["expected_revision"],
                      archived=True, target=args["target_revision"])


def payload(service, subject, entry):
    """Re-render only a pinned, still-current, owner-readable revision at claim time."""
    authoring, key = service.skill_authoring, entry["key"]
    if key not in _EXPORTS or entry["kind"] != "authoring":
        raise PermissionError
    did, rev = entry["ref"], entry["revision"]
    _revision(authoring, subject, did, rev)
    package = authoring.dispatch(subject, key.removeprefix(_PREFIX), {"draft_id": did})
    _revision(authoring, subject, did, rev)
    _safe(package)
    name = "agent-skills" if key == EXPORT_STANDARD else "agentbridge-draft"
    return dict(filename=f"{name}-r{rev}.json", content_type="application/json", body=encode(package))


def _export(service, owner, row, state, key, args):
    entry = dict(kind="authoring", key=key, ref=args["draft_id"], revision=args["expected_revision"],
                 expires=time.time() + 600)
    raw = payload(service, owner, entry)
    entry.update(filename=raw["filename"], size=len(raw["body"]), digest=sha256(raw["body"]).hexdigest())
    private = state["private"]
    private.setdefault("delivery", {})[digest([key, entry["ref"]])] = entry
    if row["channel"] == "telegram":
        private["telegramFiles"] = True
    return dict(fileCount=1, delivery="pending", revision=entry["revision"],
                message="已备妥本人草稿包，须在原入口核验领取，尚未确认送达。")


def execute(service, host, credential, row, state, key, args, call_id, *, check_current):
    owner = row["subject"]
    if state["binding"] != {k: host[k] for k in state["binding"]}:
        raise PermissionError
    try:
        # The shared adapter verifies the active host/credential. Recheck the
        # original intent and current private object before consuming its version.
        check_current()
        _check(service, owner, row, state, key, args)
        if key in _EXPORTS:
            result = _export(service, owner, row, state, key, args)
        else:
            data = dict(args)
            if key == IMPORT_STANDARD:
                data = dict(package=_package(row["prompt"], args["package_name"]))
            if key != ARCHIVE:
                # Adoption is also idempotent across simultaneous turns and different endpoints.
                source = args["job_id"] if key == ADOPT else row["id"]
                data["request_key"] = "unified:draft:" + digest([owner, key, source])
            receipt = service.skill_authoring.dispatch(owner, key.removeprefix(_PREFIX), data)
            result = {k: receipt[k] for k in ("draft_id", "revision", "status", "published",
                                             "published_versions_unchanged") if k in receipt}
        return {"status": "succeeded", "result": result}
    except KeyError:
        return {"status": "not_found"}
    except UserGrantConflict:
        return {"status": "conflict"}
