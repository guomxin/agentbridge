"""A single stateless native model decision, using NanoBot's pinned providers."""
from copy import deepcopy
from importlib.metadata import version
import json
import os

from nanobot.providers.factory import make_provider
from nanobot.providers.openai_codex_provider import OpenAICodexProvider
from nanobot.providers.openai_compat_provider import OpenAICompatProvider

from .native_turn import _encoded, _require
from .provider import _wire, codex_model, check_timeout, model_attempt
from .turn_transport import category


def _unique(pairs):
    obj = dict(pairs)
    _require(len(obj) == len(pairs))
    return obj


def _messages(view):
    messages = [{"role": "system", "content": view["system"]}]
    for pair in view["history"]:
        messages.extend([{"role": "user", "content": pair["prompt"]},
                         {"role": "assistant", "content": pair["answer"]}])
    messages.append({"role": "user", "content": view["prompt"]})
    if "materials" in view:
        parts = [dict(type="text", text=view["prompt"])]
        for page in view["materials"]:
            parts.append(dict(type="text", text=page["text"]))
            if page["image"]:
                parts.append(dict(type="image_url", image_url=dict(url="data:image/jpeg;base64," + page["image"])))
        messages[-1]["content"] = parts
    for group in view["groups"]:
        native = [{"type": "function", "id": c["nativeId"], "function": {
            "name": c["key"], "arguments": json.dumps(c["args"], ensure_ascii=False, allow_nan=False)}}
                  for c in group["calls"]]
        messages.append({"role": "assistant", "content": None, "tool_calls": native})
        messages.extend({"role": "tool", "tool_call_id": r["nativeId"], "content": r["content"]}
                        for r in group["results"])
    return messages


def _check_responses(provider, model, messages, tools, choice):
    # 0.4.2 builds one stateless SSE request per attempt with no provider_context.
    # Its converter splits compound IDs and invents defaults, so independently
    # verify each projected item before handing messages to chat_stream.
    request = provider._responses.prepare(
        deepcopy(messages), state=None, provider=provider._responses_state_provider(),
        model=model.removeprefix("openai-codex/"), tools=deepcopy(tools), tool_choice=choice,
    )
    expected = []
    for item in messages[1:]:
        if item["role"] == "user":
            parts = item["content"]
            if isinstance(parts, str):
                parts = [dict(type="text", text=parts)]
            expected.append(dict(role="user", content=[
                dict(type="input_text", text=part["text"]) if part["type"] == "text"
                else dict(type="input_image", image_url=part["image_url"]["url"], detail="auto") for part in parts]))
        elif item["role"] == "tool":
            expected.append({"type": "function_call_output", "call_id": item["tool_call_id"],
                             "output": item["content"]})
        elif item.get("tool_calls"):
            expected.extend({"type": "function_call", "call_id": tc["id"], **tc["function"]}
                            for tc in item["tool_calls"])
        else:
            expected.append({"type": "message", "role": "assistant", "status": "completed",
                             "content": [{"type": "output_text", "text": item["content"]}]})
    body = request.body
    _require(not request.replayed and body.get("input") == expected and body.get("store") is False
             and body.get("instructions") == messages[0]["content"]
             and body.get("model") == model.removeprefix("openai-codex/")
             and body.get("tools", []) == [{"type": "function", **f["function"], "strict": False}
                                            for f in tools or []]
             and not {"previous_response_id", "conversation", "prompt_cache_key"}.intersection(body))


def _read_calls(deltas, parsed, chat):
    """Check pre-repair argument fragments before trusting SDK-normalized calls."""
    raw = {}
    for event in deltas:
        cid = event["call_id"]
        index = event["index"] if chat else cid
        if chat:
            _require(type(index) is int and index >= 0)
        else:
            _require(bool(cid) and "|" not in cid)
        item = raw.setdefault(index, {"parts": []})
        for key in ("call_id", "name"):
            value = event.get(key)
            if value:
                _require(item.setdefault(key, value) == value)
        _require("arguments" not in item)
        if "arguments" in event:
            item["arguments"] = event["arguments"]
        else:
            item["parts"].append(event["arguments_delta"])
    _require(len(raw) == len(parsed) and (not chat or set(raw) == set(range(len(parsed)))))
    output = []
    seen = set()
    items = set()
    for call in parsed:
        cid = call.id
        if not chat:
            cid, sep, item_id = cid.partition("|")
            # The SDK fills a missing Responses item ID with fc_0.
            _require(sep and item_id.strip() and "|" not in item_id and item_id != "fc_0"
                     and item_id not in items)
            items.add(item_id)
        _require(cid and cid not in seen)
        seen.add(cid)
        item = raw[len(output)] if chat else raw[cid]
        _require(item["call_id"] == cid and item["name"] == call.name)
        parts = "".join(item["parts"])
        text = item.get("arguments", parts)
        _require((chat or "arguments" in item) and (not parts or parts == text))
        args = json.loads(text, object_pairs_hook=_unique)
        _require(isinstance(args, dict) and _encoded(args) == _encoded(call.arguments))
        output.append({"nativeId": cid, "key": call.name, "args": args})
    return output


async def native_completion(config, route, view, check, *, on_delta=None):
    """Do not let SDK fallback, background tools, replay or raw deltas escape."""
    _require(version("nanobot-ai") == "0.4.2" and not os.environ.get("LANGFUSE_SECRET_KEY"))
    config.agents.defaults.fallback_models = []
    model = config.resolve_preset().model
    _require(route["model"] == (model if "/" in model else "custom/" + model))
    messages = _messages(view)
    tools = [{"type": "function", "function": deepcopy(tool)} for tool in view["tools"]] or None
    provider = make_provider(config)
    chat = route["protocol"] == "chat"
    choice = "auto" if tools else (None if chat else "none")
    _require(on_delta is None or not tools)
    deltas = []
    sent = False
    streamed = False

    async def preview(text):
        nonlocal streamed
        _require(sent and not deltas and not tools)
        streamed = True
        token = _wire.set(None)
        try:
            await on_delta(text)
        finally:
            _wire.reset(token)

    content = preview if on_delta is not None else None
    check_timed_out = False

    async def capture(event):
        deltas.append(event)

    async def authorize():
        nonlocal sent, check_timed_out
        token = _wire.set(None)  # A chat request hook can itself make a central RPC.
        try:
            await check()
            sent = True
        except Exception as exc:
            check_timed_out = category(exc) == "timeout"
            raise
        finally:
            _wire.reset(token)

    async def check_wire(request):
        # Also catches unexpected SDK-level retries and redirects.
        _require(not sent and request.method == "POST" and request.url.path.endswith("/chat/completions"))
        body = json.loads(request.content, object_pairs_hook=_unique)
        _require(body.get("model") == provider._request_model_name(model)
                 and body.get("messages") == messages and body.get("tools") == tools
                 and body.get("tool_choice") == choice and not body.get("store")
                 and set(body) <= {"messages", "model", "tools", "tool_choice", "store", "stream",
                                    "temperature", "stream_options", "max_tokens", "max_completion_tokens",
                                    "reasoning_effort", "parallel_tool_calls"})
        await authorize()

    send = provider.chat_stream

    async def send_chat(**kwargs):
        result = await send(**kwargs)
        # OpenAI may have wrapped a failed request hook as a connection error.
        if check_timed_out:
            raise TimeoutError
        return result

    async def checked_attempt(**kwargs):
        nonlocal sent
        _require(not streamed and not deltas and not provider._extra_body
                 and kwargs.get("messages") == messages and kwargs.get("model") == model
                 and kwargs.get("tools") == tools and kwargs.get("tool_choice") == choice
                 and kwargs.get("provider_context") is None and kwargs.get("on_tool_call_delta") is capture
                 and kwargs.get("on_thinking_delta") is None)
        # NanoBot 0.4.2 wraps the content callback to record partial output.
        delta_cb = kwargs.get("on_content_delta")
        _require(delta_cb is None if content is None else callable(delta_cb))
        sent = False
        if chat:
            api = provider._model_api_capabilities(model, kwargs.get("reasoning_effort"))
            _require(api.preferred_api == "chat_completions" and not provider._hosted_web_search_enabled())
            return await model_attempt(send_chat, **kwargs)
        _check_responses(provider, model, messages, tools, choice)
        return await model_attempt(send, before_send=authorize, **kwargs)

    try:
        _require(provider.get_default_model() == model and not provider._extra_body)
        if chat:
            _require(type(provider) is OpenAICompatProvider)
            client = await provider._ensure_client()
            _require(client.max_retries == 0)
            client._client.follow_redirects = False
            client._client.event_hooks["request"].append(check_wire)
        else:
            _require(type(provider) is OpenAICodexProvider and provider.provider_name == "openai_codex"
                     and codex_model(model))
        provider.chat_stream = checked_attempt
        result = await provider.chat_stream_with_retry(
            messages=deepcopy(messages), tools=deepcopy(tools), model=model,
            tool_choice=choice, on_tool_call_delta=capture, on_content_delta=content,
        )
        check_timeout(result)
        _require(sent and result.finish_reason in ("tool_calls", "stop"))
        if result.tool_calls:
            return _read_calls(deltas, result.tool_calls, chat)
        _require(not deltas and result.finish_reason == "stop")
        return result.content
    finally:
        provider.chat_stream = send
        await provider.aclose()
