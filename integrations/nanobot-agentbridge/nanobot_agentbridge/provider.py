"""Keep provider diagnostics outside SDK text, history and Workspace events."""
from dataclasses import replace

from nanobot.providers.factory import make_provider


async def conversation_completion(config, system, history, prompt, check, *, page=None):
    """Run the SDK provider without a local session, agent loop or tool catalog."""
    from nanobot.providers.openai_compat_provider import OpenAICompatProvider

    config.agents.defaults.fallback_models = []
    model = config.resolve_preset().model
    provider = make_provider(config)
    # Generic Responses clients can fall back internally. The dedicated OAuth
    # provider in NanoBot 0.4.2 sends one stateless SSE request per chat_stream
    # when provider_context is absent (no replay, compaction or websocket).
    chat = isinstance(provider, OpenAICompatProvider)
    options = {}
    if not chat:
        from nanobot.providers.openai_codex_provider import OpenAICodexProvider

        if (type(provider) is not OpenAICodexProvider or provider.provider_name != "openai_codex"
                or model != "openai-codex/gpt-5.6-sol" or provider.get_default_model() != model):
            raise ValueError("Unsupported shared conversation provider")
        options["tool_choice"] = "none"
    if provider._extra_body:
        raise ValueError("Unsupported shared conversation provider")
    messages = [{"role": "system", "content": system}]
    for pair in history:
        messages.append({"role": "user", "content": pair["prompt"]})
        messages.append({"role": "assistant", "content": pair["answer"]})
    if page:
        if (history or page["proof"]["model"]!=(model if "/" in model else "custom/"+model)
                or page["proof"]["protocol"]!=("chat" if chat else "responses")):
            raise ValueError("Unapproved media route")
        prompt=page["prompt"]
        if "content" in page:
            prompt=[{"type":"text","text":prompt},
                    {"type":"image_url","image_url":{"url":"data:image/jpeg;base64,"+page["content"]}}]
    messages.append({"role": "user", "content": prompt})
    attempt = provider.chat_stream

    async def checked_attempt(**kwargs):
        if chat:
            api = provider._model_api_capabilities(model, kwargs.get("reasoning_effort"))
            if api.preferred_api != "chat_completions" or provider._hosted_web_search_enabled():
                raise ValueError("Shared conversations require chat completions")
        if (kwargs.get("messages") != messages or kwargs.get("model") != model or kwargs.get("tools")
                or kwargs.get("provider_context") is not None or provider._extra_body
                or kwargs.get("tool_choice") != options.get("tool_choice")):
            raise ValueError("Unexpected shared conversation input")
        await check()
        return await attempt(**kwargs)

    provider.chat_stream = checked_attempt
    from copy import deepcopy
    send = checked_attempt if page else provider.chat_stream_with_retry
    try:
        result = await send(messages=deepcopy(messages), tools=None, model=model, **options)
    finally:
        # A provider retaining the wrapper also retains the selected page.
        provider.chat_stream = attempt
        if callable(close := getattr(provider, "aclose", None)):
            await close()
    if result.finish_reason != "stop" or result.tool_calls:
        raise RuntimeError("Incomplete shared reply")
    return result.content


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
