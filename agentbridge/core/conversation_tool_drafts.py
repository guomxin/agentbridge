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
from .skill_quality import export_standard, import_standard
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
    _tool(IMPORT_STANDARD, "按包名选择本轮 JSON 或 Markdown 代码块中的标准文件包，确认后保存为新草稿。不要转录或生成文件。",
          ["package_name"], package_name=dict(type="string", minLength=1, maxLength=64)),
    _tool(ADOPT, "仅按本人要求采纳指定生成任务的成功候选。若更新原草稿，先 inspect 并同时传入草稿编号与当前修订。",
          ["job_id"], job_id=_ID, **_DRAFT),
)}

_EXPORTS = {EXPORT, EXPORT_STANDARD}
_UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
LEGACY_IMPORT = TOOLS[IMPORT_STANDARD]
TOOLS[IMPORT_STANDARD] = _tool(
    IMPORT_STANDARD, "导入为新私有草稿。三选一：package_name 选本轮代码块，package 传标准结构，"
    "或先 get 再传 draft_id 与 expected_revision 取本人原版。仅保存，不运行或发布。",
    package_name=LEGACY_IMPORT["parameters"]["properties"]["package_name"], **_DRAFT,
    package=dict(type="object", required=["format", "files"], additionalProperties=False,
                 properties=dict(format=dict(type="string", enum=["agentskills.files.v1"]),
                                 files=dict(type="object", minProperties=1, maxProperties=16,
                                            additionalProperties=dict(type="string", maxLength=65536)))))


def validate(key, args):
    if key not in TOOLS:
        raise PermissionError
    schema = TOOLS[key]["parameters"]
    if (not isinstance(args, dict) or set(args) - schema["properties"].keys()
            or not set(schema["required"]) <= args.keys()
            or ("draft_id" in args) != ("expected_revision" in args)):
        raise ValueError
    if key == IMPORT_STANDARD and len(args.keys() & {"package", "package_name", "draft_id"}) != 1:
        raise ValueError
    for field, value in args.items():
        if field.endswith("revision"):
            if type(value) is not int or not 1 <= value <= 500:
                raise ValueError
        elif field == "package":
            _checked_package(value)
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


def _package(prompt, name):
    """The literal-block path must still select one exact occurrence."""
    matches = []
    for language, body in re.findall(r"^```(json|markdown|md)[ \t]*\n(.*?)\n```[ \t]*$", prompt, re.M | re.S):
        package = (json.loads(body, object_pairs_hook=_unique) if language == "json"
                   else {"format": "agentskills.files.v1", "files": {"SKILL.md": body}})
        if not isinstance(package, dict) or set(package) != {"format", "files"}:
            continue
        proposal = import_standard(package)
        if proposal["name"] == name:
            matches.append(package)
    if len(matches) != 1:
        raise ValueError
    return _checked_package(matches[0])


def _safe_standard(package, bundle=None):
    # Exempt only the exact system-generated metadata field in a verified
    # revision. Keep checking names supplied by the user and the entire body.
    if bundle and "name" not in bundle["manifest"].get("standard_metadata", {}):
        files = dict(package["files"])
        sid = bundle["manifest"]["id"]
        files["SKILL.md"] = files["SKILL.md"].removeprefix(f'---\nname: "{sid}"\n')
        package = dict(package, files=files)
    _safe(package)


def _checked_package(package, *, bundle=None):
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
    _safe_standard(package, bundle)
    return package


def _standard(authoring, owner, state, args):
    """Convert an inspected revision in memory, without creating a deliverable or granting export."""
    if "package_name" in args:
        return _package(state["view"]["prompt"], args["package_name"])
    if not state["route"].get("autonomy"):
        raise PermissionError
    if "package" in args:
        return _checked_package(args["package"])
    did, revision = args["draft_id"], args["expected_revision"]
    from .conversation_tool_skill_choices import proof_for
    if proof_for(state["private"], "editing", did) != [did, revision]:
        raise PermissionError
    bundle = _revision(authoring, owner, did, revision)
    package = _checked_package(export_standard(bundle), bundle=bundle)
    proof = dict(文件=sorted(package["files"]), 摘要=digest(package))
    if state.get("confirmed"):
        if state["private"].get("importSource") != proof:
            raise PermissionError
    else:
        state["private"]["importSource"] = proof
    return package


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
        if (draft["skill_id"] != bundle["manifest"]["id"] or source["content_hash"] != bundle["content_hash"]
                or digest({k: bundle[k] for k in ("manifest", "resources")}) != source["content_hash"]):
            raise PermissionError
        return bundle


def _object(authoring, owner, private, args, *, restore=False):
    did, rev = args["draft_id"], args["expected_revision"]
    from .conversation_tool_skill_choices import proof_for
    if proof_for(private, "editing", did) != [did, rev] and proof_for(private, "inspection", did)[:2] != [did, rev]:
        raise PermissionError
    _revision(authoring, owner, did, rev, archived=restore,
              target=args["target_revision"] if restore else None)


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
    if (row["subject"] != subject
            or route.get("authoring") is not True or route.get("authoringManage") is not True
            or route.get("channel") != row["channel"] or not extended_authoring(route, state["binding"])
            or key in _EXPORTS and route.get("files") is not True):
        raise PermissionError
    authoring = service.skill_authoring
    if key == IMPORT_STANDARD:
        _standard(authoring, subject, state, args)
    elif "draft_id" in args:
        _object(authoring, subject, private, args, restore=key == RESTORE)
    if key == ADOPT:
        _candidate(authoring, subject, private, args)


def payload(service, subject, entry):
    """Re-render only a pinned, still-current, owner-readable revision at claim time."""
    authoring, key = service.skill_authoring, entry["key"]
    if key not in _EXPORTS or entry["kind"] != "authoring":
        raise PermissionError
    did, rev = entry["ref"], entry["revision"]
    _revision(authoring, subject, did, rev)
    package = authoring.dispatch(subject, key.removeprefix(_PREFIX), {"draft_id": did})
    bundle = _revision(authoring, subject, did, rev)
    # Generated IDs and digests can contain phone-shaped digit runs. Exclude
    # only their verified metadata slots, never a matching string in user text.
    sid = bundle["manifest"]["id"]
    if key == EXPORT:
        source = dict(package["source"])
        if (source.pop("skill_id") != sid or source.pop("content_hash") != bundle["content_hash"]
                or source["manifest"] != bundle["manifest"]):
            raise PermissionError
        source["manifest"] = {k: v for k, v in source["manifest"].items() if k != "id"}
        _safe(dict(package, source=source))
    else:
        _safe_standard(package, bundle)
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
    if not state.get("confirmed") or state["binding"] != {k: host[k] for k in state["binding"]}:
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
                data = dict(package=_standard(service.skill_authoring, owner, state, args))
            if key != ARCHIVE:
                # Adoption is also idempotent across simultaneous turns and different endpoints.
                source = args["job_id"] if key == ADOPT else state["actionId"]
                data["request_key"] = "unified:draft:" + digest([owner, key, source])
            receipt = service.skill_authoring.dispatch(owner, key.removeprefix(_PREFIX), data)
            result = {k: receipt[k] for k in ("draft_id", "revision", "status", "published",
                                             "published_versions_unchanged", "active_jobs") if k in receipt}
        return {"status": "succeeded", "result": result}
    except KeyError:
        return {"status": "not_found"}
    except UserGrantConflict:
        return {"status": "conflict"}
