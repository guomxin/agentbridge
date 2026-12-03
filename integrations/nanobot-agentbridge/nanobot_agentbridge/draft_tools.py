"""Expose the shared draft protocol through NanoBot SDK tools."""
from nanobot.agent.tools.base import Tool, ToolResult
from .draft_actions import ACTIONS, AUTHORING, DESCRIPTION, DraftActions
from .skill_model import provider_completion


class DraftTool(DraftActions, Tool):
    def __init__(self, config, request, context, skill_run, *, registry=None, allow_drafts=True):
        async def complete(system, prompt):
            return await provider_completion(config.model_copy(deep=True), system, prompt)
        super().__init__(request, context, skill_run, registry=registry, complete=complete, error=ToolResult.error,
                         host_type="nanobot", allow_drafts=allow_drafts)
        self.description = (DESCRIPTION + " 加载助手后仅可用 resource(binding_id,path) 读取本轮固定版本可选资料。"
                            if allow_drafts else "用 resource(binding_id,path) 读取已加载助手返回的固定版本可选资料。")
