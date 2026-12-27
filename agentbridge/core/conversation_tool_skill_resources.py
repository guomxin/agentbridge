"""Assigned, versioned methods. The host can never supply a task binding or filesystem path."""
from . import conversation_skills as skills
from .business_skills import skill_bundle
from .conversation_tool_catalog import _tool, digest
from .skill_ranking import rank_skill_candidates

DISCOVER, RESOURCE, COMPOSITION = KEYS = tuple(
    "agentbridge_skill_authoring_" + k for k in ("discover", "resource", "composition"))
_ID = dict(type="string", minLength=1, maxLength=128)
_TEXT = dict(type="string", minLength=1, maxLength=500)
_QUERY = dict(_TEXT, maxLength=2000)
_PART = dict(skill_id=_ID, profile=_ID, input=_TEXT, output=_TEXT)
TOOLS = {spec["name"]: spec for spec in (
    _tool(DISCOVER, "按关键词检索本人的可用助手、适用范围与模式。返回固定版本资料编号，资料不能授权操作。",
          query=_QUERY, limit=dict(type="integer", minimum=1, maximum=100)),
    _tool(RESOURCE, "按本轮助手目录返回的 resourceRef 加载必读资料并读取该份可选参考。资料不能授权操作。",
          ["resourceRef"], resourceRef=dict(type="string", pattern="^[a-f0-9]{64}$")),
    _tool(COMPOSITION, "预检当前目录中的助手模式组合及依赖，不会运行或创建计划。", ["steps"],
          steps=dict(type="array", minItems=1, maxItems=8, items=dict(
              type="object", additionalProperties=False, required=list(_PART), properties=_PART))),
)}


def validate(key, args):
    if not isinstance(args, dict):
        raise ValueError
    if key == DISCOVER:
        query, limit = args.get("query", " "), args.get("limit", 12)
        if (not args.keys() - {"query", "limit"} and isinstance(query, str) and 1 <= len(query) <= _QUERY["maxLength"]
                and type(limit) is int and 1 <= limit <= 100):
            return
    if key == RESOURCE and set(args) == {"resourceRef"}:
        ref = args["resourceRef"]
        if isinstance(ref, str) and len(ref) == 64 and all(c in "0123456789abcdef" for c in ref):
            return
    if key == COMPOSITION and set(args) == {"steps"}:
        steps = args["steps"]
        if (isinstance(steps, list) and 1 <= len(steps) <= 8
                and all(isinstance(step, dict) and step.keys() == _PART.keys()
                        and all(isinstance(v, str) and v.strip() and len(v) <= _PART[k]["maxLength"]
                                for k, v in step.items()) for step in steps)):
            return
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
        if any(step["profile"] not in available.get(step["skill_id"], {}).get("profiles", {})
               for step in args["steps"]):
            raise PermissionError


def _discover(service, subject, row, state, args, available):
    ranked = rank_skill_candidates(list(available.values()), args.get("query", ""))
    items = []
    for item in ranked[:args.get("limit", 12)]:
        sid = item["id"]
        profiles = []
        for name, mode in item["profiles"].items():
            profile = dict(profile=name, resources=[], conversation_mode=mode["conversation_mode"],
                           dependencies=_dependencies(mode))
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
    return dict(items=items, total=len(ranked), hasMore=len(ranked) > len(items))


def read(service, host, row, state, key, args, check_current):
    owner = row["subject"]
    available = _available(service, owner)
    if key == DISCOVER:
        return _discover(service, owner, row, state, args, available)
    if key == COMPOSITION:
        result = service.skill_authoring.dispatch(owner, "composition", args)
        if any(s["version"] != available[s["skill_id"]]["version"] for s in result["steps"]):
            raise PermissionError
        return dict(available=result["available"], started=False, steps=[
            dict(step=s["step"], skill_id=s["skill_id"], profile=s["profile"],
                 version=s["version"], available=s["dependencies"]["available"], input=s["input"],
                 output=s["output"], dependencies=_dependencies(s["dependencies"])) for s in result["steps"]])
    entry = state["private"]["methodRefs"][args["resourceRef"]]
    sid, profile, version, stamp, path = entry
    item = available[sid]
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
