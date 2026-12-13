"""Keep provider diagnostics outside SDK text, history and Workspace events."""
from dataclasses import replace

from nanobot.providers.factory import make_provider


class CheckedProvider:
    def __init__(self, config):
        self.provider = make_provider(config)
        self.failed = False
        self.read_task = None
        self.skill_context = ""
        self.turn_material = None

    def __getattr__(self, name):
        return getattr(self.provider, name)

    async def chat_stream_with_retry(self, **kwargs):
        if getattr(self.read_task, "input_monitor", None):
            # Close the SDK transcript with the verified pending status.
            # No further model invocation can supply the user's form fields.
            from nanobot.providers.base import LLMResponse
            from .pending_input import PENDING_TEXT
            return LLMResponse(content=PENDING_TEXT)
        try:
            if self.skill_context:
                messages = kwargs["messages"]
                if messages and messages[0]["role"] == "system":
                    first = messages[0]
                    content = first["content"]
                    if isinstance(content, str):
                        content = content + "\n\n" + self.skill_context
                    else:
                        content = [*content, {"type": "text", "text": self.skill_context}]
                    kwargs["messages"] = [{**first, "content": content}, *messages[1:]]
                else:
                    kwargs["messages"] = [{"role": "system", "content": self.skill_context}, *messages]
            if self.turn_material:
                # Keep the receipt out of saved SDK history and do not re-use earlier log answers.
                from .skill_turn import with_material
                messages = kwargs["messages"]
                current = next(m for m in reversed(messages) if m["role"] == "user")
                content = current["content"]
                if isinstance(content, str):
                    content = with_material(content, self.turn_material)
                else:
                    content = [*content, {"type": "text", "text": with_material("", self.turn_material)}]
                kwargs["messages"] = [messages[0], {**current, "content": content}]
                # Responses replay rebuilds user input from pending_messages and
                # ignores the replacement above. Use a fresh request for this turn.
                context = kwargs.get("provider_context")
                if context is not None:
                    kwargs["provider_context"] = replace(
                        context, conversation_state=None, compaction=None, on_native_compaction=None
                    )
            response = await self.provider.chat_stream_with_retry(**kwargs)
            if self.turn_material:
                # Do not checkpoint the injected source body into future model turns.
                response = replace(response, provider_state=None, provider_compaction_state=None)
        except Exception as exc:
            from .turn_transport import WorkerFailure, classify_model_error
            self.failed = True
            self.failure_category = classify_model_error(exc)
            raise WorkerFailure(self.failure_category, "model") from None
        if response.finish_reason == "error":
            from .turn_transport import WorkerFailure, classify_model_error
            self.failed = True
            self.failure_category = classify_model_error(text=getattr(response, "content", None))
            # The upstream runner otherwise uses response.content as its assistant reply.
            raise WorkerFailure(self.failure_category, "model")
        return response

    def result(self, run_result):
        if self.failed or run_result.error or run_result.stop_reason=="error":
            from .turn_transport import WorkerFailure, classify_model_error
            reason = getattr(self, "failure_category", None) or classify_model_error(
                text=getattr(run_result, "error", None)
            )
            raise WorkerFailure(reason, "model")
        return run_result.content
