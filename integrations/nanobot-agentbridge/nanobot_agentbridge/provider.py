"""Keep provider diagnostics outside SDK text, history and Workspace events."""
from nanobot.providers.factory import make_provider


class CheckedProvider:
    def __init__(self, config):
        self.provider = make_provider(config)
        self.failed = False
        self.read_task = None
        self.skill_context = ""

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
            response = await self.provider.chat_stream_with_retry(**kwargs)
        except Exception:
            self.failed = True
            raise RuntimeError("Model provider unavailable") from None
        if response.finish_reason == "error":
            self.failed = True
            # The upstream runner otherwise uses response.content as its assistant reply.
            raise RuntimeError("Model provider unavailable")
        return response

    def result(self, run_result):
        if self.failed or run_result.error or run_result.stop_reason=="error":
            raise RuntimeError("Model provider unavailable")
        return run_result.content
