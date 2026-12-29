"""An isolated SDK worker owns its subject's state and authenticated MCP session."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta
import json
from pathlib import Path
import re
import ssl
import sys
import time

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from nanobot.config.loader import set_config_path
from nanobot.config.schema import Config

from nanobot_agentbridge import COORDINATOR_VERSION, VERSION
from nanobot_agentbridge.cards import RUN_BUDGET_SECONDS, credential_wait_budget, wait_for_credential
from nanobot_agentbridge.private_files import private_text
from nanobot_agentbridge.runtime import Conversation, run_readonly
from nanobot_agentbridge.shared_conversation import VERSION_META, shared_turn
from nanobot_agentbridge.turn_transport import TracedSession, category, phase, transport


def channel_for(endpoint_key: str) -> str:
    return "telegram" if re.fullmatch(r"telegram:[0-9]+:[0-9]+",endpoint_key) else "workspace"


async def verify_subject(session, request) -> tuple[dict,str]:
    instance = request["instance"]
    coordinator = bool(request.get("coordinatorProgram"))
    context = {"version":"1","agentHost":"nanobot","hostInstanceId":instance,"hostVersion":COORDINATOR_VERSION if coordinator else VERSION}
    names = ("mcpApps","privateResultMeta","interactionPollResume","taskTimeline","proactiveDelivery","artifactDelivery",
             "restartRecovery","coordinatorLease","batchTaskTimeline","runtimeSignals","boundedTransportRecovery")
    capabilities = dict.fromkeys(names,False)
    levels = ["L1"]
    if request.get("trustedCardOrigins"):
        levels.append("L2")
        capabilities.update(privateResultMeta=True,interactionPollResume=True)
    if coordinator:
        levels.append("L3")
        capabilities.update(dict.fromkeys(names[3:],True))
    profile = {"schema":"agentbridge.host.v1","hostInstanceId":instance,"levels":levels,
               "implementation":{"name":"nanobot","version":context["hostVersion"]},
               "endpointTypes":["web_private","telegram_private"],"capabilities":capabilities}
    meta = {"io.agentbridge/host-context":context, "io.agentbridge/telegram-pairing-version":2}
    registration = await session.call_tool("agentbridge_host_register",{},meta={**meta,"io.agentbridge/host-profile":profile})
    if registration.isError:
        raise PermissionError("Central host registration failed")
    profile_meta = dict(meta)
    if coordinator:
        profile_meta[VERSION_META] = 1
    tg_match = re.fullmatch(r"telegram:([0-9]+):([0-9]+)", str(request.get("endpointKey") or ""))
    if tg_match:
        profile_meta["io.agentbridge/telegram-identity"] = {
            "botId": tg_match.group(1),
            "senderId": tg_match.group(2),
        }
    result = await session.call_tool("agentbridge_host_identity_profile",{"agent_host":"nanobot"},meta=profile_meta)
    payload = result.structuredContent or {}
    if result.isError or payload.get("identity",{}).get("userSubject") != request["subject"]:
        raise PermissionError("Central token subject does not match the provisioned binding")
    accepted = payload.get("host",{}).get("acceptedLevel")
    request["conversationVersion"] = payload.get("conversationVersion") if accepted == "L3" else None
    request["toolProtocol"] = payload.get("toolProtocol") if accepted == "L3" else None
    request["controlledPrepares"] = payload.get("controlledPrepares",{}) if accepted=="L3" else {}
    access = payload.get("agentToolAccess")
    allowed = access.get("allowedToolNames") if isinstance(access, dict) else None
    if isinstance(allowed, list) and all(isinstance(item, str) for item in allowed):
        request["allowedToolNames"] = allowed
    if tg_match:
        request["telegramIdentityVerified"] = payload.get("telegramIdentityVerified") is True
    if accepted not in levels:
        raise PermissionError("Unexpected central host compatibility level")
    if request["conversationVersion"] == 1:
        meta = {**meta, VERSION_META: 1}
    return meta,accepted


@asynccontextmanager
async def authenticated_session(request):
    token = private_text(Path(request["tokenFile"])).strip()
    tls = ssl.create_default_context(cafile=request.get("caFile"))
    on_trace = request.get("_on_trace")
    async with httpx.AsyncClient(headers={"Authorization":"Bearer "+token},trust_env=False,
                                 transport=transport(tls), follow_redirects=False,
                                 timeout=httpx.Timeout(30, connect=8, read=105 if request.get("dailyWorkSession") else 30)) as http:
        try:
            async with streamable_http_client(request["mcpUrl"],http_client=http) as (read,write,_):
                # The Telegram notification claim can long-poll for 15 seconds. Business workers
                # have their own longer deadlines for interactive operations.
                deadline = timedelta(seconds=30) if request.get("pooledSession") else None
                async with ClientSession(read, write, read_timeout_seconds=deadline) as raw_session:
                    session = TracedSession(raw_session, "NanoBot", on_trace=on_trace)
                    await session.initialize()
                    meta,level = await verify_subject(session,request)
                    yield session,meta,level
        except BaseException as exc:
            if not getattr(exc, "_bridge_phase", None):
                exc._bridge_phase = "mcp_connect"
            raise


_ORIGINAL_AUTHENTICATED_SESSION = authenticated_session


def _observe_model_wire(trace):
    """Process-local timing only. The pinned SDK creates its own HTTP/WS clients.

    Watch only transport completions inside model_attempt, never inspect frame
    contents, headers or identities. MCP and the coordinator use other contexts.
    """
    from .provider import _model_trace, _wire
    _model_trace.set(trace)
    try:
        import h11
        from httpcore._async.http11 import AsyncHTTP11Connection
        from websockets.asyncio.connection import Connection
        phases = {AsyncHTTP11Connection._send_request_body.__code__: "model_sent",
                  AsyncHTTP11Connection._receive_response_headers.__code__: "model_headers",
                  AsyncHTTP11Connection._receive_event.__code__: "model_first_packet",
                  Connection.send.__code__: "model_sent", Connection.recv.__code__: "model_first_packet"}
        monitor = sys.monitoring
        tool = monitor.PROFILER_ID
        monitor.use_tool_id(tool, "nanobot-wire-timing")
    except (ImportError, AttributeError, ValueError):
        # No guessed wire milestones on a different runtime or an occupied slot.
        return

    def completed(code, offset, result):
        seen = _wire.get()
        if seen is None:
            return
        stage = phases[code]
        if code is AsyncHTTP11Connection._receive_event.__code__ and not isinstance(result, h11.Data):
            return
        if stage == "model_sent":
            seen.clear()
        if stage not in seen:
            seen.add(stage)
            trace(stage)

    # The isolated process handles exactly one run and exits.
    monitor.register_callback(tool, monitor.events.PY_RETURN, completed)
    for code in phases:
        monitor.set_local_events(tool, code, monitor.events.PY_RETURN)


async def run(request: dict) -> None:
    run_started = time.monotonic()
    raw_budget = request.get("runBudgetSeconds")
    run_budget = (
        max(0.0, float(raw_budget))
        if isinstance(raw_budget, (int, float)) and not isinstance(raw_budget, bool)
        else RUN_BUDGET_SECONDS
    )
    source = json.loads(private_text(Path(request["modelConfigFile"])))
    directory = Path(request["userDir"])
    config_path = directory/"config.json"
    set_config_path(config_path)
    config = Config.model_validate(source)
    config.bind_source_path(config_path)
    config.agents.defaults.workspace = str(directory/"workspace")
    config.tools.restrict_to_workspace = True
    binding = Conversation(request["subject"],request["endpoint"],request["conversation"])
    channel = channel_for(request["endpointKey"])

    context = None

    def trace(stage: str, *, tool: str | None = None, task_id: str | None = None, reason: str | None = None) -> None:
        from nanobot_agentbridge.turn_transport import sanitize_category, sanitize_stage, sanitize_task_id, sanitize_tool_name
        # run_readonly signals "model" before AgentLoop construction.
        frame = {"kind": "trace", "stage": sanitize_stage("model_prepare" if stage == "model" else stage)}
        safe_tool = sanitize_tool_name(tool)
        safe_task = sanitize_task_id(task_id)
        if safe_tool:
            frame["tool"] = safe_tool
        if safe_task:
            frame["taskId"] = safe_task
        if reason is not None:
            frame["category"] = sanitize_category(reason)
        print(json.dumps(frame, ensure_ascii=False), flush=True)

    async def emit(delta: str) -> None:
        if getattr(context, "input_monitor", None):
            return
        print(json.dumps({"kind":"delta","text":delta},ensure_ascii=False),flush=True)
    if __name__ == "__main__":
        _observe_model_wire(trace)
        trace("mcp_connect")
    session_request = {**request, "_on_trace": trace}
    async with authenticated_session(session_request) as (session,meta,level):
        for copied in ("controlledPrepares", "allowedToolNames", "telegramIdentityVerified"):
            if copied in session_request:
                request[copied] = session_request[copied]
        if channel=="telegram":
            if "telegramIdentityVerified" in request:
                verified = request["telegramIdentityVerified"] is True
            else:
                from nanobot_agentbridge.telegram_identity import verify_telegram_binding
                verified = await verify_telegram_binding(session,request["instance"],binding.subject,meta,request["endpointKey"])
            if not verified:
                raise PermissionError("Telegram identity has no active central binding")

        capability=None
        native_route = None
        if session_request.get("conversationVersion")==1 and hasattr(config,"resolve_preset"):
            chosen=config.resolve_preset().model
            target=chosen if "/" in chosen else "custom/"+chosen
            from .provider import codex_model
            if codex_model(target) or target == "custom/agentbridge-sdk-probe":
                capability={"version":1,"model":target,"images":True,
                            "protocol":"responses" if target.startswith("openai-codex/") else "chat"}
                if type(session_request.get("toolProtocol")) is int and session_request["toolProtocol"] == 1:
                    native_route = {"model": target, "mode": "nativeStep", "protocol": capability["protocol"]}

        streamed_shared = False

        async def emit_shared_delta(chunk: str) -> None:
            nonlocal streamed_shared
            streamed_shared = True
            await emit(chunk)

        async def generate(system, history, check, page=None, *, on_delta=None, proposal_tool=None, native=None):
            from .provider import conversation_completion
            trace("model")
            if native is not None:
                from .native_provider import native_completion
                return await native_completion(config, native_route, native, check, on_delta=on_delta)
            kwargs = {}
            if page is not None:
                kwargs["page"] = page
            if on_delta is not None:
                kwargs["on_delta"] = on_delta
            if proposal_tool is not None:
                kwargs["proposal_tool"] = proposal_tool
            return await conversation_completion(config, system, history, request["message"], check, **kwargs)

        answer = await shared_turn(
            session, meta, level=level, version=session_request.get("conversationVersion"),
            endpoint=request["endpointKey"], key=request.get("requestKey"), run=request["runId"],
            message=request["message"], extras=bool(request.get("media")) or request.get("trial") is not None,
            generate=generate, require_shared=request.get("requireShared", False), media_capability=capability,
            on_delta=emit_shared_delta, native_route=native_route, report_timeout=channel == "workspace",
        )
        if answer is not None:
            if not streamed_shared:
                await emit(answer)
            print(json.dumps({"kind": "final", "text": answer}, ensure_ascii=False), flush=True)
            return

        async def deliver(target, card, *, task_meta=None):
            if target!=binding:
                raise PermissionError("Card binding unavailable")
            wait_seconds = credential_wait_budget(run_started=run_started, run_budget=run_budget)
            return await wait_for_credential(session,request,task_meta or meta,card,timeout_seconds=wait_seconds)
        can_present = level in {"L2","L3"} and channel in {"workspace","telegram"}
        from . import cross_endpoint_reference
        selection = cross_endpoint_reference.parse(request["message"], channel)
        opposite = "workspace" if channel == "telegram" else "telegram"
        wrong_source = selection is None and cross_endpoint_reference.parse(request["message"], opposite) is not None
        if selection is not None or wrong_source:
            if wrong_source:
                answer = "请在另一端引用这条消息。"
            elif request.get("media") or request.get("trial") is not None:
                answer = "请单独发送原消息引用。"
            elif level != "L3":
                answer = "当前宿主无法核对原消息。"
            else:
                from .skill_model import provider_completion
                async def summarize(system, prompt):
                    completion = await provider_completion(config, system, prompt)
                    return completion["text"]
                reference, question = selection
                answer = await cross_endpoint_reference.answer(session, meta, host="nanobot", endpoint=request["endpointKey"],
                    reference=reference, question=question, complete=summarize)
            print(json.dumps({"kind":"final","text":answer},ensure_ascii=False),flush=True)
            return
        if request.get("trial") is not None:
            if channel!="workspace":
                raise PermissionError("Workspace trial binding required")
            from .skills import run_workspace_trial
            answer = await run_workspace_trial(config,session,binding,request,meta,emit)
            print(json.dumps({"kind":"final","text":answer},ensure_ascii=False),flush=True)
            return
        coordinator_tool = None
        skill_args = {}
        if level=="L3" and request.get("coordinatorProgram") and (channel=="workspace" or request.get("workspaceEndpointId")):
            from .task_context import TaskContext
            context = TaskContext(session,request,meta,on_trace=trace)
            skill_args["business_context"] = context.get
            coordinator_tool = (request,context)
            if request.get("enableSkills") and (channel=="workspace" or request.get("workspaceEndpointId")):
                from .skills import SkillRun
                skill_args["skill_run"] = SkillRun(session,context.get)
        message = request["message"]
        media = request.get("media")
        if channel == "telegram" and media:
            from .media import telegram_document_context
            try:
                message, media = telegram_document_context(message, media)
            except Exception:
                # Parser errors can contain filenames or document bytes.
                print(json.dumps({"kind": "final", "text": "无法读取附件正文，请发送含文字的 PDF、UTF-8 文本或清晰截图。"}, ensure_ascii=False), flush=True)
                return
        answer = await run_readonly(config,session,binding,message,emit,user_request=request["message"],
                    channel=channel,media=media,credential_login=can_present,coordinator_tool=coordinator_tool,deliver_private=deliver if can_present else None,
                    trusted_origins=frozenset(request.get("trustedCardOrigins",[])),allowed_tools=request.get("allowedToolNames"),on_trace=trace,**skill_args)
    if getattr(context, "input_monitor", None):
        # The SDK session is now closed. Keep only its original, already
        # admitted coordinator alive, without holding the subject's chat lock.
        job, proof = context.input_monitor
        print(json.dumps({"kind": "pending_input", "proof": proof}), flush=True)
        await asyncio.gather(job, return_exceptions=True)
        return
    trace("answer_generated", task_id=getattr(context, "task_id", None))
    print(json.dumps({"kind":"final","text":answer},ensure_ascii=False),flush=True)


if __name__=="__main__":
    try:
        asyncio.run(run(json.load(sys.stdin)))
    except Exception as exc:
        # Only fixed metadata crosses the worker boundary.
        print(json.dumps({"kind": "failed", "category": category(exc), "stage": phase(exc)}), flush=True)
        raise SystemExit(1) from None
