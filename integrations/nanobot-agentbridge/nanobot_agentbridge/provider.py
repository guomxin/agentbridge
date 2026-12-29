"""Keep provider diagnostics outside SDK text, history and Workspace events."""
import asyncio
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import replace
import inspect
import json
import re
import time

import httpx
from nanobot.providers.factory import make_provider


def codex_model(name):
    return isinstance(name, str) and re.fullmatch(r"openai-codex/[A-Za-z0-9][A-Za-z0-9._-]{0,95}", name) is not None


# Only the isolated worker installs an observer. Never forward packets or SDK error text.
_wire = ContextVar("nanobot_model_attempt", default=None)
_model_trace = ContextVar("nanobot_model_trace", default=None)


async def model_attempt(send, *, before_send=None, **kwargs):
    trace = _model_trace.get()
    token = _wire.set(None)
    try:
        if before_send is not None:
            await before_send()
        if trace:
            trace("model_request")
        _wire.set(set())
        result = await send(**kwargs)
    except (TimeoutError, httpx.TimeoutException):
        # Otherwise the SDK converts a raised timeout (including check) to a retry.
        from nanobot.providers.base import LLMResponse
        return LLMResponse(content=None, finish_reason="error", error_kind="timeout", error_should_retry=False)
    finally:
        _wire.reset(token)
    # NanoBot 0.4.2 otherwise retries idle timeouts (up to four 90s waits under
    # a single 300s parent deadline). Preserve the first failure and its phase.
    if getattr(result, "error_kind", None) == "timeout":
        result.error_should_retry = False
    elif trace and getattr(result, "finish_reason", None) != "error":
        trace("model_finished")
    return result


def check_timeout(response):
    if getattr(response, "error_kind", None) == "timeout":
        raise TimeoutError("Model stream timeout")


_STREAM_FLUSH_INTERVAL = 0.065
_STREAM_FLUSH_CHARS = 256


class _DeltaCoalescer:
    """Emit the first visible token immediately, then coalesce subsequent chunks."""

    def __init__(self, emit, *, interval: float = _STREAM_FLUSH_INTERVAL, max_chars: int = _STREAM_FLUSH_CHARS):
        self._emit = emit
        self._interval = interval
        self._max_chars = max_chars
        self._buf: list[str] = []
        self._buf_len = 0
        self._last_flush = 0.0
        self._emitted_any = False
        self._has_visible = False
        self._timer: asyncio.Task | None = None
        self._wake = asyncio.Event()
        self._lock = asyncio.Lock()
        self._closed = False

    @property
    def emitted(self) -> bool:
        return self._emitted_any

    async def _send(self, text: str) -> None:
        if not text:
            return
        self._emitted_any = True
        self._last_flush = time.monotonic()
        res = self._emit(text)
        if inspect.isawaitable(res):
            await res

    async def push(self, text: str) -> None:
        if not isinstance(text, str) or not text or self._closed:
            return
        if not self._has_visible:
            if text.strip():
                self._has_visible = True
            async with self._lock:
                if self._closed:
                    return
                await self._send(text)
            return
        self._buf.append(text)
        self._buf_len += len(text)
        now = time.monotonic()
        if now - self._last_flush >= self._interval or self._buf_len >= self._max_chars:
            self._wake.set()
            await self.flush()
        elif self._timer is None or self._timer.done():
            self._wake.clear()
            self._timer = asyncio.create_task(self._delayed_flush())

    async def _delayed_flush(self) -> None:
        delay = max(0.0, self._interval - (time.monotonic() - self._last_flush))
        if delay > 0:
            with suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=delay)
        if not self._closed:
            await self.flush()

    async def flush(self) -> None:
        async with self._lock:
            if self._closed or not self._buf:
                return
            chunk = "".join(self._buf)
            self._buf.clear()
            self._buf_len = 0
            await self._send(chunk)

    async def close(self, *, flush: bool) -> None:
        if not flush:
            self._closed = True
        self._wake.set()
        timer = self._timer
        self._timer = None
        if timer is not None and not timer.done():
            with suppress(asyncio.CancelledError):
                await timer
        if flush:
            await self.flush()
        self._closed = True
        self._buf.clear()
        self._buf_len = 0


def _proposal_types():
    try:
        from .shared_conversation import PROPOSAL_TOOL_NAME, ProposalCall
        return PROPOSAL_TOOL_NAME, ProposalCall
    except ImportError:
        try:
            from nanobot_agentbridge.shared_conversation import PROPOSAL_TOOL_NAME, ProposalCall
            return PROPOSAL_TOOL_NAME, ProposalCall
        except ImportError:
            from importlib.util import module_from_spec, spec_from_file_location
            from pathlib import Path

            spec = spec_from_file_location("_nanobot_shared_conversation", Path(__file__).with_name("shared_conversation.py"))
            mod = module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod.PROPOSAL_TOOL_NAME, mod.ProposalCall


async def conversation_completion(
    config, system, history, prompt, check, *, page=None, on_delta=None, proposal_tool=None
):
    """Run the SDK provider without a local session, agent loop or arbitrary tool catalog."""
    from nanobot.providers.openai_compat_provider import OpenAICompatProvider

    PROPOSAL_TOOL_NAME, ProposalCall = _proposal_types()

    if page is not None and on_delta is not None:
        raise ValueError("Shared media pages cannot stream deltas")
    if page is not None and proposal_tool is not None:
        raise ValueError("Shared media pages cannot propose actions")

    expected_tools = None
    if proposal_tool is not None:
        if (
            not isinstance(proposal_tool, dict)
            or proposal_tool.get("name") != PROPOSAL_TOOL_NAME
            or not isinstance(proposal_tool.get("description"), str)
            or not proposal_tool["description"].strip()
            or not isinstance(proposal_tool.get("parameters"), dict)
        ):
            raise ValueError("Invalid shared proposal tool")
        expected_tools = [{
            "type": "function",
            "function": {
                "name": proposal_tool["name"],
                "description": proposal_tool["description"],
                "parameters": proposal_tool["parameters"],
            },
        }]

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
                or not codex_model(model) or provider.get_default_model() != model):
            raise ValueError("Unsupported shared conversation provider")
        options["tool_choice"] = "auto" if expected_tools is not None else "none"
    elif expected_tools is not None:
        options["tool_choice"] = "auto"
    if provider._extra_body:
        raise ValueError("Unsupported shared conversation provider")
    coalescer = _DeltaCoalescer(on_delta) if on_delta is not None else None
    if coalescer is not None:
        options["on_content_delta"] = coalescer.push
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
        if coalescer is not None and coalescer.emitted:
            raise RuntimeError("Cannot retry after streaming shared delta")
        if chat:
            api = provider._model_api_capabilities(model, kwargs.get("reasoning_effort"))
            if api.preferred_api != "chat_completions" or provider._hosted_web_search_enabled():
                raise ValueError("Shared conversations require chat completions")
        delta_cb = kwargs.get("on_content_delta")
        bad_delta = (delta_cb is not None) if coalescer is None else (not callable(delta_cb))
        if (kwargs.get("messages") != messages or kwargs.get("model") != model
                or kwargs.get("tools") != expected_tools
                or kwargs.get("provider_context") is not None or provider._extra_body
                or kwargs.get("tool_choice") != options.get("tool_choice")
                or bad_delta
                or kwargs.get("on_thinking_delta") is not None
                or kwargs.get("on_tool_call_delta") is not None):
            raise ValueError("Unexpected shared conversation input")
        return await model_attempt(attempt, before_send=check, **kwargs)

    provider.chat_stream = checked_attempt
    from copy import deepcopy
    send = checked_attempt if page else provider.chat_stream_with_retry
    try:
        result = await send(messages=deepcopy(messages), tools=deepcopy(expected_tools), model=model, **options)
        check_timeout(result)
    except BaseException:
        if coalescer is not None:
            await coalescer.close(flush=False)
        raise
    finally:
        # A provider retaining the wrapper also retains the selected page.
        provider.chat_stream = attempt
        if callable(close := getattr(provider, "aclose", None)):
            await close()
    if expected_tools is not None and result.tool_calls:
        if coalescer is not None:
            await coalescer.close(flush=False)
        if result.finish_reason not in ("tool_calls", "stop") or len(result.tool_calls) != 1:
            raise RuntimeError("Invalid shared proposal response")
        call = result.tool_calls[0]
        if getattr(call, "name", None) != PROPOSAL_TOOL_NAME:
            raise RuntimeError("Unexpected shared proposal tool")
        raw_args = getattr(call, "arguments", None)
        if isinstance(raw_args, str):
            try:
                raw_args = json.loads(raw_args)
            except ValueError as exc:
                raise RuntimeError("Malformed shared proposal arguments") from exc
        if (
            not isinstance(raw_args, dict)
            or not isinstance(raw_args.get("action"), str)
            or not raw_args["action"].strip()
        ):
            raise RuntimeError("Invalid shared proposal payload")
        proposal_args = raw_args.get("arguments")
        if proposal_args is None:
            proposal_args = {}
        if not isinstance(proposal_args, dict):
            raise RuntimeError("Invalid shared proposal arguments")
        return ProposalCall(action=raw_args["action"], arguments=proposal_args)
    if result.finish_reason != "stop" or result.tool_calls:
        if coalescer is not None:
            await coalescer.close(flush=False)
        raise RuntimeError("Incomplete shared reply")
    if coalescer is not None:
        await coalescer.close(flush=True)
    return result.content


class CheckedProvider:
    def __init__(self, config):
        self.provider = make_provider(config)
        send = self.provider.chat_stream

        async def attempt(**kwargs):
            return await model_attempt(send, **kwargs)

        self.provider.chat_stream = attempt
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
            check_timeout(response)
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
