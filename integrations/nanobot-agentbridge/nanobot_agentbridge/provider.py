"""Keep provider diagnostics outside SDK text, history and Workspace events."""
from nanobot.providers.factory import make_provider


class CheckedProvider:
    def __init__(self, config):
        self.provider = make_provider(config)
        self.failed = False
        self.skill_context = ""

    def __getattr__(self, name):
        return getattr(self.provider, name)

    async def chat_stream_with_retry(self, **kwargs):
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
