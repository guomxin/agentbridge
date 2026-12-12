"""Scope business tools and independent trial runs to verified central skill revisions."""
import json
from pathlib import PurePosixPath
from uuid import UUID


def valid_trial(value, message) -> bool:
    if not isinstance(value,dict) or set(value)!={"dispatch_id","draft_id","expected_revision","profile"}:
        return False
    try:
        return (all(isinstance(value[k],str) and str(UUID(value[k]))==value[k] for k in ("dispatch_id","draft_id"))
                and type(value["expected_revision"]) is int and value["expected_revision"]>0
                and isinstance(value["profile"],str) and 0 < len(value["profile"].strip()) <=128
                and len(message)<=3000)
    except ValueError:
        return False


def sample_resources(bundle, profile):
    manifest = bundle["manifest"]
    if profile not in manifest["profiles"]:
        raise ValueError("草稿模式不匹配")
    resources = bundle["resources"]
    paths = [
        manifest["entrypoint"],
        *manifest.get("required_resources", {}).get(
            profile, manifest.get("resources", [])
        ),
    ]
    if any(
        not isinstance(resources.get(path), str)
        or PurePosixPath(path).is_absolute()
        or ".." in PurePosixPath(path).parts
        for path in paths
    ):
        raise ValueError("草稿必读资料不完整")
    return {path: resources[path] for path in paths}


async def run_trial(session, request, meta, complete):
    trial = request["trial"]
    dispatch = str(UUID(trial["dispatch_id"]))
    model_prompt = request["message"]
    data = {key: trial[key] for key in ("draft_id", "expected_revision", "profile")}
    data.update(prompt=model_prompt, request_key="workspace-sample:" + dispatch)
    origin = {
        "endpointId": request["endpoint"],
        "endpointKey": request["endpointKey"],
        "conversationRef": request["conversation"],
        "requestKey": request["requestKey"],
    }
    stamp = {
        **meta,
        "agentbridge/skill-trial": {"dispatchId": dispatch},
        "io.agentbridge/skill-origin": origin,
    }
    start = await session.call_tool(
        "agentbridge_skill_authoring", {"action": "test", "data": data}, meta=stamp
    )
    receipt = start.structuredContent or {}
    if (
        start.isError
        or receipt.get("mode") != "isolated_sample"
        or receipt.get("prompt") != model_prompt
        or receipt.get("status") != "running"
    ):
        raise PermissionError("中央未核验原试用派发")
    prompt = json.dumps({
        "instruction": receipt["instruction"], "profile": trial["profile"],
        "resources": sample_resources(receipt["bundle"], trial["profile"]), "sample": model_prompt,
    }, ensure_ascii=False)
    answer = await complete(prompt)
    if not isinstance(answer, str) or not answer.strip() or len(answer) > 16000:
        raise ValueError("模型样例缺少可提交的结果")
    finished = await session.call_tool(
        "agentbridge_skill_authoring",
        {
            "action": "test_result",
            "data": {"test_id": receipt["test_id"], "output": answer},
        },
        meta=stamp,
    )
    saved = finished.structuredContent or {}
    if (
        finished.isError
        or saved.get("test_id") != receipt["test_id"]
        or saved.get("status") != "reported"
    ):
        raise ValueError("原样例的中央收据尚未核对")
    return answer


class SkillRun:
    """Bind tool calls in one host run to the current central task and lease."""

    def __init__(self, session, get_task_context):
        import asyncio

        self.session = session
        self.task = get_task_context
        self.lock = asyncio.Lock()
        self.selection = None
        self.binding = None
        self.allowed = None
        self.pending = False
        self.capabilities = set()
        self.effects = set()
        self.allow_batch = False
        self.source = None
        self.optional_resources = set()
        self.load_unknown = False
        self.work_log_receipt = None
        self.pending_check = False
        self.exclusive_id = None
        self.exclusive_version = None
        self.exclusive_stop = None
        self.exclusive_profile = None
        self.exclusive_source = None
        self.without_skills = False
        self.preloaded = False
        self.turn_material = None

    @property
    def work_log_profile(self):
        if self.binding and self.selection[0] == "oa-work-log" and self.selection[1] in {"preview", "fill"}:
            return self.selection[1]
        return None

    def work_log_answer(self):
        if self.work_log_receipt:
            return self.work_log_receipt
        if self.work_log_profile == "preview":
            return "尚未取得原任务的工作日志草稿。请核对日期、OA 来源和原任务进度。"
        if self.work_log_profile == "fill":
            return "尚未确认原任务已生成填写卡。请在原任务中核对办理进度。"
        return None

    def private_prepare_scope(self, capability):
        if (
            not self.binding
            or self.pending
            or capability not in self.capabilities
            or "controlled_write" not in self.effects
            and "reversible_write" not in self.effects
            or ".batch." in capability
            and not self.allow_batch
        ):
            return None
        skill, profile, version, _ = self.selection
        return {
            "skill_id": skill,
            "profile": profile,
            "expected_version": version,
            "source_id": self.source,
            "binding_id": self.binding,
            "prepare": capability,
        }

    def permits(self, name):
        if self.turn_material or (self.preloaded and name == "agentbridge_skill_get"):
            return False
        if self.pending_check and name not in {"agentbridge_skill_get", "agentbridge_skill_catalog", "oa_workflow_pending_list"}:
            return False
        if self.without_skills and name.startswith("agentbridge_skill_"):
            return False
        if self.exclusive_stop:
            return False
        if self.exclusive_id and not self.binding and name not in {"agentbridge_skill_catalog", "agentbridge_skill_get"}:
            return False
        if self.pending or self.selection is not None:
            if name == "agentbridge_task_plan_prepare":
                return bool(
                    self.binding
                    and not self.pending
                    and self.capabilities
                    and "read" in self.effects
                )
            if name in {
                "agentbridge_server_profile",
                "agentbridge_skill_catalog",
                "agentbridge_skill_get",
                "agentbridge_task_plan_catalog",
            }:
                return True
            if name == "agentbridge_skill_authoring":
                return bool(self.binding and not self.pending)
            return (
                not self.pending and self.allowed is not None and name in self.allowed
            )
        return True

    async def call(self, name, arguments):
        from mcp.types import CallToolResult, TextContent

        def reject():
            return CallToolResult(
                isError=True,
                content=[TextContent(type="text", text="此次技能模式未开放该调用。")],
            )

        def load_error(code, message, *, unknown=False):
            value = {"status": "unconfirmed" if unknown else "rejected",
                     "error": {"code": code, "message": message}}
            return CallToolResult(content=[TextContent(type="text", text=json.dumps(value, ensure_ascii=False))],
                                  structuredContent=value)

        async with self.lock:
            if not self.permits(name):
                return reject()
            if name in {"agentbridge_skill_catalog", "agentbridge_server_profile", "agentbridge_task_plan_catalog"}:
                # Provisioned Workspace identities require their original registered
                # host context even for read-only catalogs after skill binding.
                if self.selection or name == "agentbridge_task_plan_catalog":
                    return await self.session.call_tool(name, arguments, meta=await self.task())
                return await self.session.call_tool(name, arguments)
            if name == "agentbridge_skill_authoring" and not self.binding:
                return reject()
            if name != "agentbridge_skill_get" and not self.selection:
                return await self.session.call_tool(name, arguments)
            if name == "agentbridge_skill_get":
                if self.load_unknown:
                    return load_error("SKILL_LOAD_UNCONFIRMED", "首次加载结果尚未核对。本轮停止加载与业务调用，请先核对原任务和助手使用记录。", unknown=True)
                requested = tuple(
                    arguments.get(field)
                    for field in (
                        "skill_id",
                        "profile",
                        "expected_version",
                        "source_id",
                    )
                )
                if (
                    (self.exclusive_id is not None and (requested[0], requested[2]) != (self.exclusive_id, self.exclusive_version))
                    or (self.exclusive_profile and requested[1] != self.exclusive_profile)
                    or (self.exclusive_source and requested[3] != self.exclusive_source)
                    or not all(isinstance(v, str) and v for v in requested[:3])
                    or self.selection
                    and self.selection != requested
                ):
                    return reject()
                self.selection = requested
                self.pending = True
            try:
                meta = await self.task()
            except Exception:
                if name == "agentbridge_skill_get":
                    if not self.binding:
                        self.selection = None
                    self.pending = False
                raise
            if not meta.get("io.agentbridge/task", {}).get("coordinatorLeaseVersion"):
                if name == "agentbridge_skill_get":
                    if not self.binding:
                        self.selection = None
                    self.pending = False
                return reject()
            if self.binding:
                meta = {**meta, "agentbridge/skill": {"bindingId": self.binding}}
            if name == "agentbridge_skill_authoring":
                data = arguments.get("data")
                if (set(arguments) != {"action", "data"} or arguments.get("action") != "resource"
                        or not isinstance(data, dict) or set(data) != {"binding_id", "path"}
                        or data.get("binding_id") != self.binding or data.get("path") not in self.optional_resources):
                    return reject()
                result = await self.session.call_tool(name, arguments, meta=meta)
                fields = result.structuredContent or {}
                if (result.isError or fields.get("binding_id") != self.binding
                        or fields.get("version") != self.selection[2] or fields.get("path") != data["path"]
                        or (self.exclusive_source and (fields.get("settings") or {}).get("source_id") != self.exclusive_source)
                or not isinstance(fields.get("content"), str) or result.meta):
                    return reject()
                public = {key: fields[key] for key in ("binding_id", "version", "path", "content")}
                return CallToolResult(content=[TextContent(type="text", text=json.dumps(public, ensure_ascii=False))],
                                      structuredContent=public)
            if name in {"database_execute", "database_capabilities"}:
                capability = arguments.get("capability")
                if (
                    not self.source
                    or arguments.get("source_id") not in {None, self.source}
                    or (capability is not None and capability not in self.capabilities)
                    or arguments.get("after_source_id") is not None
                ):
                    return reject()
                if name == "database_execute":
                    if capability not in self.capabilities:
                        return reject()
                    if (
                        capability == "database.report.export"
                        and (arguments.get("arguments") or {}).get("query_capability")
                        not in self.capabilities
                    ):
                        return reject()
                arguments = {**arguments, "source_id": self.source}
                result = await self.session.call_tool(name, arguments, meta=meta)
                if (
                    name == "database_capabilities"
                    and not capability
                    and not result.isError
                ):
                    fields = result.structuredContent or {}
                    public = {
                        "sources": [
                            {
                                "source_id": self.source,
                                "capabilities": [
                                    c
                                    for c in src.get("capabilities", [])
                                    if c.get("name") in self.capabilities
                                ],
                            }
                            for src in fields.get("sources", [])
                            if src.get("source_id") == self.source
                        ]
                    }
                    return CallToolResult(
                        content=[
                            TextContent(
                                type="text", text=json.dumps(public, ensure_ascii=False)
                            )
                        ],
                        structuredContent=public,
                    )
                return result
            try:
                result = await self.session.call_tool(name, arguments, meta=meta)
            except BaseException as exc:
                if name == "agentbridge_skill_get" and not self.binding:
                    self.load_unknown = True
                    if isinstance(exc, Exception):
                        return load_error("SKILL_LOAD_UNCONFIRMED", "首次加载未收到完整回执。本轮停止处理，请先核对原任务和助手使用记录。", unknown=True)
                elif name == "agentbridge_skill_get":
                    self.pending = False
                raise
            if name != "agentbridge_skill_get":
                return result
            fields = result.structuredContent or {}
            error = fields.get("error")
            code = error.get("code") if isinstance(error, dict) else None
            if not result.isError and fields.get("status") == "rejected" and isinstance(code, str) and code.startswith("SKILL_"):
                if not self.binding:
                    self.selection = None
                self.pending = False
                messages = {
                    "SKILL_VERSION_CHANGED": "助手版本已变化，请刷新目录；已有绑定须沿用原版本。",
                    "SKILL_DEPENDENCY_UNAVAILABLE": "请从当前目录选择获准的数据源，并核对该模式所需权限。",
                    "SKILL_TASK_CONFLICT": "原任务已有助手绑定，请核对原任务，不要更换技能或范围。",
                }
                return load_error(code, messages.get(code, "中央已明确拒绝此次加载，请刷新本人目录并核对助手及模式。"))
            execution = fields.get("execution")
            capabilities = execution.get("capabilities") if isinstance(execution, dict) else None
            effects = execution.get("effects") if isinstance(execution, dict) else None
            if (
                result.isError
                or fields.get("status") != "succeeded"
                or (
                    fields.get("skill_id"),
                    fields.get("profile"),
                    fields.get("version"),
                )
                != self.selection[:3]
                or not isinstance(fields.get("binding_id"), str) or not fields.get("binding_id")
                or self.binding
                and fields["binding_id"] != self.binding
                or not isinstance(execution, dict)
                or not isinstance(effects, list) or any(not isinstance(effect, str) for effect in effects)
                or capabilities is not None and (not isinstance(capabilities, list) or any(not isinstance(capability, str) for capability in capabilities))
                or not isinstance(fields.get("settings") or {}, dict)
                or (self.exclusive_source and (fields.get("settings") or {}).get("source_id") != self.exclusive_source)
                or not isinstance(fields.get("content"), str)
                or not isinstance(fields.get("loaded_resources"), list)
                or any(not isinstance(path, str) for path in fields.get("loaded_resources", []))
                or not isinstance(fields.get("optional_resources", []), list)
                or any(not isinstance(path, str) for path in fields.get("optional_resources", []))
                or result.meta
            ):
                if not self.binding:
                    self.load_unknown = True
                else:
                    self.pending = False
                return load_error("SKILL_LOAD_UNCONFIRMED", "未收到与原请求一致的完整加载回执，请先核对原任务和助手使用记录。", unknown=True)
            self.binding = fields["binding_id"]
            self.allowed = set()
            self.source = (fields.get("settings") or {}).get("source_id") or None
            self.effects = set(effects)
            self.allow_batch = execution.get("allow_batch") is True
            self.optional_resources = set(fields.get("optional_resources") or [])
            if isinstance(capabilities, list):
                self.capabilities = {c for c in capabilities if isinstance(c, str)}
                if "database.report.export" in self.capabilities:
                    self.capabilities.add("database.report.download")
                if self.source and any(
                    c.startswith("database.") for c in self.capabilities
                ):
                    self.allowed.update({"database_capabilities", "database_execute"})
                self.allowed.update(
                    c.replace(".", "_") for c in capabilities if isinstance(c, str)
                )
                self.allowed.update(
                    c.split(".")[0] + "_session_status"
                    for c in capabilities
                    if isinstance(c, str)
                )
            self.pending = False
            public = {
                k: fields[k]
                for k in (
                    "skill_id",
                    "version",
                    "profile",
                    "loaded_resources",
                    "content",
                    "execution",
                    "status",
                )
            }
            public.update(binding_id=self.binding, optional_resources=sorted(self.optional_resources))
            return CallToolResult(
                content=[
                    TextContent(
                        type="text", text=json.dumps(public, ensure_ascii=False)
                    )
                ],
                structuredContent=public,
            )
