"""Isolated nativeStep orchestration shared by the NanoBot and Pi adapters.

The host never calls business functions. Central supplies a new authorized
view after each complete group. No SDK memory survives the transition.
"""
import asyncio
import base64
from hashlib import sha256
import json
import time
from uuid import uuid4

from .shared_conversation import INPUT_BYTES, NATIVE_PROTOCOL, _call, _history, _text


class StopTurn(Exception):
    """Central explicitly stopped the native turn with a user-facing public reason."""


def _is_transport_error(exc):
    if isinstance(exc, (TimeoutError, ConnectionError, OSError)):
        return True
    name = type(exc).__name__
    module = type(exc).__module__ or ""
    if module.startswith("httpx") and name.endswith(("Timeout", "TimeoutException", "TransportError", "NetworkError", "ProtocolError", "Error")):
        return True
    if module.startswith("anyio") and name in {"EndOfStream", "BrokenResourceError", "ClosedResourceError"}:
        return True
    if name == "McpError":
        err = getattr(exc, "error", None)
        code = getattr(err, "code", None)
        if code in (-32001, -32000) or "timed out" in str(exc).lower() or "timeout" in str(exc).lower():
            return True
    return False


def _require(ok):
    if not ok:
        raise ValueError("Invalid shared native tool protocol")


def route_info(route):
    _require(isinstance(route, dict) and set(route) == {"model", "protocol", "mode"}
             and _text(route["model"], 256) and route["protocol"] in {"chat", "responses"}
             and route["mode"] == "nativeStep")
    return {"toolProtocol": NATIVE_PROTOCOL, "toolRoute": dict(route)}


def _encoded(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


def _validate_calls(calls, seen, names=None):
    _require(isinstance(calls, list) and bool(calls))
    for call in calls:
        _require(isinstance(call, dict) and set(call) == {"nativeId", "key", "args"}
                 and _text(call["nativeId"], 256) and call["nativeId"] not in seen
                 and _text(call["key"], 128) and (names is None or call["key"] in names)
                 and isinstance(call["args"], dict))
        seen.add(call["nativeId"])


def _validate_view(view, message, step, previous_calls, final):
    _require(isinstance(view, dict) and set(view) - {"materials"} == {
        "version", "step", "catalogRevision", "system", "history", "prompt", "tools", "groups"}
        and type(view["version"]) is int and view["version"] == NATIVE_PROTOCOL
        and type(view["step"]) is int and view["step"] == step
        and _text(view["catalogRevision"], 256) and _text(view["system"], INPUT_BYTES)
        and view["prompt"] == message and isinstance(view["tools"], list)
        and bool(view["tools"]) != final and isinstance(view["groups"], list))
    _history(view["history"])
    names = set()
    for tool in view["tools"]:
        _require(isinstance(tool, dict) and set(tool) == {"name", "description", "parameters"}
                 and _text(tool["name"], 128) and tool["name"] not in names
                 and _text(tool["description"], INPUT_BYTES) and isinstance(tool["parameters"], dict)
                 and tool["parameters"].get("type") == "object")
        names.add(tool["name"])
    seen = set()
    for group in view["groups"]:
        _require(isinstance(group, dict) and set(group) == {"calls", "results"})
        _validate_calls(group["calls"], seen)
        _require(isinstance(group["results"], list))
        for call, result in zip(group["calls"], group["results"], strict=True):
            _require(isinstance(result, dict) and set(result) == {"nativeId", "content"}
                     and result["nativeId"] == call["nativeId"] and _text(result["content"], INPUT_BYTES))
    if previous_calls is None:
        _require(not view["groups"])
    else:
        _require(view["groups"] and _encoded(view["groups"][-1]["calls"]) == previous_calls)
    payload = _encoded(view)
    images = 0
    if "materials" in view:
        pages = view["materials"]
        _require(isinstance(pages, list) and 1 <= len(pages) <= 8)
        for page in pages:
            _require(isinstance(page, dict) and set(page) == {"text", "image"} and _text(page["text"], INPUT_BYTES)
                     and isinstance(page["image"], str))
            if image := page["image"]:
                images += len(image)
                _require(images <= 1_400_000 and base64.b64decode(image, validate=True).startswith(b"\xff\xd8\xff"))
    _require(len(payload) - images <= INPUT_BYTES)
    return names, seen, payload


async def native_turn(session, meta, scope, reply, message, generate):
    """Return terminal text and proof. scope always points at the current snapshot."""
    _require(reply.get("history") == [] and reply.get("streamable") is False)
    attempt = 0
    step = 1
    previous_calls = None
    while True:
        _require(not {"proposals", "media", "skillSystem", "directReply"}.intersection(reply))
        view = reply["toolSession"]
        final = reply["mode"] == "final_only" or (
            step == 1 and reply.get("answerOnly") is True and bool(view.get("materials")))
        names, seen, payload = _validate_view(view, message, step, previous_calls, final)
        proof = {
            "step": step, "catalogRevision": view["catalogRevision"],
            "loadedHash": sha256(view["system"].encode()).hexdigest(),
            "payloadDigest": sha256(payload).hexdigest(),
        }
        denied = False
        start = attempt

        async def check():
            nonlocal attempt, denied
            _require(not denied)
            denied = True
            _require(_encoded(view) == payload)
            attempt += 1
            proof["attempt"] = attempt
            decision = await _call(session, meta, "check", {**scope, **proof})
            _require(decision.get("allowed") is True)
            denied = False

        prefix = ""
        last_at = 0.0
        suppressed = False
        in_flight = None

        async def publish(data):
            nonlocal suppressed
            try:
                async with asyncio.timeout(2):
                    ack = await _call(session, meta, "provisional", data)
                if ack.get("allowed") is not True:
                    suppressed = True
            except Exception:
                suppressed = True

        async def preview(chunk):
            nonlocal prefix, last_at, suppressed, in_flight
            if suppressed or attempt <= start or denied or not isinstance(chunk, str):
                return
            prefix += chunk
            if len(prefix) > 40000:
                suppressed = True
                return
            # Coalesce while the last cumulative prefix is on the wire.
            if in_flight is not None and not in_flight.done():
                return
            if not prefix.strip() or time.monotonic() - last_at < 0.2:
                return
            last_at = time.monotonic()
            in_flight = asyncio.create_task(publish({**scope, **proof, "text": prefix}))

        kwargs = {}
        if final and reply.get("answerOnly") is True and not scope["endpointKey"].startswith("telegram:"):
            kwargs["on_delta"] = preview
        try:
            outcome = await generate(view["system"], view["history"], check, native=view, **kwargs)
        except BaseException:
            # On abort, stop the optional prefix transport with the generator.
            # Reap the child without swallowing the caller's cancellation.
            if in_flight is not None:
                in_flight.cancel()
                await asyncio.gather(in_flight, return_exceptions=True)
            raise
        if in_flight is not None:
            await in_flight
        _require(not denied and attempt > start and _encoded(view) == payload)
        if isinstance(outcome, str):
            _require(_text(outcome, 40_000))
            return outcome, proof
        _validate_calls(outcome, seen, names)
        previous_calls = _encoded(outcome)
        _require(len(previous_calls) <= 88_000)
        request = {
            **scope, **proof, "batchId": uuid4().hex,
            "calls": [{**call, "callId": uuid4().hex} for call in outcome],
        }
        # A lost receipt permits status reconciliation only. Never issue a new group.
        try:
            reply = await _call(session, meta, "toolStep", request)
        except Exception as exc:
            if not _is_transport_error(exc):
                raise
            reply = await _call(session, meta, "toolStatus", request)
        while reply.get("mode") == "waiting":
            await asyncio.sleep(0.25)
            reply = await _call(session, meta, "toolStatus", request)
        if reply.get("mode") == "stop":
            reason = reply.get("reason")
            if _text(reason, 512):
                raise StopTurn(reason)
            _require(False)
        new_snapshot = reply.get("snapshotId")
        _require(reply.get("turnId") == scope["turnId"] and _text(new_snapshot, 256)
                 and new_snapshot != scope["snapshotId"])
        scope["snapshotId"] = new_snapshot
        if reply.get("mode") == "direct":
            _require(_text(reply.get("directReply"), 12_000)
                     and not {"proposals", "media", "skillSystem", "toolSession"}.intersection(reply))
            return reply["directReply"], proof
        _require(reply.get("mode") in {"continue", "final_only"})
        step += 1
