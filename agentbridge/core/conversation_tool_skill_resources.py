"""Assigned, versioned methods. The host can never supply a task binding or filesystem path."""
from copy import deepcopy

from . import conversation_skills as skills
from .business_skills import dependency_state, skill_bundle
from .conversation_tool_catalog import _tool, digest
from .skill_ranking import rank_skill_candidates

DISCOVER, RESOURCE, COMPOSITION = KEYS = tuple(
    "agentbridge_skill_authoring_" + k for k in ("discover", "resource", "composition"))
_ID = dict(type="string", minLength=1, maxLength=128)
_TEXT = dict(type="string", minLength=1, maxLength=500)
_QUERY = dict(_TEXT, maxLength=2000)
_PART = dict(skill_id=_ID, profile=_ID, input=_TEXT, output=_TEXT)
TOOLS = {spec["name"]: spec for spec in (
    _tool(DISCOVER, "检索本人已分配的助手，可按 skill_id 与 version 精确筛选，按 nextOffset 续查。",
          query=_QUERY, skill_id=_ID, version=_ID, offset=dict(type="integer", minimum=0),
          limit=dict(type="integer", minimum=1, maximum=100)),
    _tool(RESOURCE, "按本轮助手目录返回的 resourceRef 加载必读资料并读取该份可选参考。资料不能授权操作。",
          ["resourceRef"], resourceRef=dict(type="string", pattern="^[a-f0-9]{64}$", minLength=64, maxLength=64),
          version=_ID),
    _tool(COMPOSITION, "预检当前目录中的助手模式组合及依赖，不会运行或创建计划。", ["steps"],
          steps=dict(type="array", minItems=1, maxItems=8, items=dict(
              type="object", additionalProperties=False, required=list(_PART), properties=dict(_PART, version=_ID)))),
)}
LEGACY_COMPOSITION = TOOLS[COMPOSITION]
TOOLS[COMPOSITION] = deepcopy(LEGACY_COMPOSITION)
TOOLS[COMPOSITION]["parameters"]["properties"]["steps"]["items"]["properties"]["source_id"] = _ID
TOOLS[COMPOSITION]["description"] += "日志模式可指定获准的 source_id。"


def validate(key, args):
    from .conversation_tool_oa import _validate
    if key not in TOOLS or not isinstance(args, dict):
        raise ValueError
    _validate(args, TOOLS[key]["parameters"])
    if key == DISCOVER and "version" in args and "skill_id" not in args:
        raise ValueError


def _available(service, subject):
    return {entry["id"]: entry for entry in skills.shared_catalog(service, subject)["items"]}


def _dependencies(mode):
    # Report unmet prerequisites without exposing source ids or paths.
    return dict(available=mode["available"], missing=mode["missing"], needs_source=mode["needs_source"],
                source_count=len(mode["sources"]))


def preflight(service, subject, state, key, args):
    if key == RESOURCE:
        if args["resourceRef"] not in state["private"].get("methodRefs", {}):
            raise PermissionError
    if key == COMPOSITION:
        available = _available(service, subject)
        for step in args["steps"]:
            item = available.get(step["skill_id"])
            if not item or step["profile"] not in item["profiles"]:
                raise PermissionError
            if step.get("version", item["version"]) != item["version"]:
                raise ValueError
            if "source_id" in step:
                mode = item["profiles"][step["profile"]]
                if (not state["route"].get("autonomy") or mode["conversation_mode"] != "logs"
                        or step["source_id"] not in mode["read_paths"]):
                    raise PermissionError


def _discover(service, subject, row, state, args, available):
    ranked = rank_skill_candidates(list(available.values()), args.get("query", ""))
    if "skill_id" in args:
        ranked = [item for item in ranked if item["id"] == args["skill_id"]
                  and item["version"] == args.get("version", item["version"])]
    items, offset = [], args.get("offset", 0)
    for item in ranked[offset:offset + args.get("limit", 12)]:
        sid = item["id"]
        profiles = []
        for name, mode in item["profiles"].items():
            profile = dict(profile=name, resources=[], conversation_mode=mode["conversation_mode"],
                           dependencies=_dependencies(mode))
            if mode["conversation_mode"] == "logs" and state["route"].get("autonomy"):
                profile["sources"] = mode["sources"]
            if mode.get("description"):
                profile["description"] = mode["description"]
            # Data readers / controlled tasks load their references only on the original task.
            if mode["conversation_mode"] == "text":
                bundle = service.skills.available_item(subject, sid, name)
                if bundle["content_hash"] != item["content_hash"]:
                    raise PermissionError
                resources = skill_bundle(dict(snapshot=bundle, profile=name))
                profile["required"] = resources["loaded_resources"]
                for path in resources["optional_resources"]:
                    entry = [sid, name, item["version"], item["content_hash"], path]
                    ref = digest([row["id"], entry])
                    state["private"].setdefault("methodRefs", {})[ref] = entry
                    profile["resources"].append(dict(path=path, resourceRef=ref))
            profiles.append(profile)
        items.append(dict(skill_id=sid, name=item["name"], version=item["version"], profiles=profiles,
                          description=item["description"], selection=item["selection"]))
    end = offset + len(items)
    return dict(items=items, total=len(ranked), hasMore=end < len(ranked),
                nextOffset=end if end < len(ranked) else None)


def read(service, host, row, state, key, args, check_current):
    owner = row["subject"]
    available = _available(service, owner)
    if key == DISCOVER:
        return _discover(service, owner, row, state, args, available)
    if key == COMPOSITION:
        steps = [{k: step[k] for k in _PART} for step in args["steps"]]
        result = service.skill_authoring.dispatch(owner, "composition", dict(steps=steps))
        checked = []
        for requested, step in zip(args["steps"], result["steps"], strict=True):
            sid, profile = step["skill_id"], step["profile"]
            item = available[sid]
            if step["version"] != item["version"] or step["version"] != requested.get("version", item["version"]):
                raise PermissionError
            mode = item["profiles"][profile]
            dependencies = _dependencies(mode)
            source = {}
            if "source_id" in requested:
                selected = requested["source_id"]
                bundle = service.skills.available_item(owner, sid, profile)
                if selected not in mode.get("read_paths", {}) or bundle["content_hash"] != item["content_hash"]:
                    raise PermissionError
                dep = dependency_state(service, owner, bundle["manifest"], profile, selected)
                if not dep["available"] or selected not in dep["read_paths"]:
                    raise PermissionError
                source.update(source_id=selected)
                dependencies.update(available=True, needs_source=False)
            elif bool(step["dependencies"]["available"]) != dependencies["available"]:
                raise PermissionError
            checked.append(dict(step=step["step"], skill_id=sid, profile=profile, version=step["version"],
                                available=dependencies["available"], input=step["input"], output=step["output"],
                                dependencies=dependencies, **source))
        return dict(available=all(s["available"] for s in checked), started=False, steps=checked)
    entry = state["private"]["methodRefs"][args["resourceRef"]]
    sid, profile, version, stamp, path = entry
    item = available[sid]
    if args.get("version", version) != version:
        raise ValueError
    if (digest([row["id"], entry]) != args["resourceRef"] or item["version"] != version
            or item["content_hash"] != stamp or item["profiles"][profile]["conversation_mode"] != "text"):
        raise PermissionError
    check_current()
    binding, bundle = skills._load(service, owner, host, item, profile, "", None)
    if path not in bundle["optional_resources"]:
        raise PermissionError
    result = service.skill_authoring.dispatch(owner, "resource", dict(binding_id=binding["binding_id"], path=path))
    if (result["binding_id"] != binding["binding_id"] or result["version"] != version or result["path"] != path
            or result["content"] != binding["snapshot"]["resources"][path]):
        raise PermissionError
    check_current()
    return dict(skill_id=sid, version=version, profile=profile, path=path,
                required=bundle["loaded_resources"], content=result["content"])
