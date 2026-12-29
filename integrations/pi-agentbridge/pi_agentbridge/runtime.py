import asyncio
import hashlib
import inspect
import json
import logging
import os
from pathlib import Path
import stat
from time import monotonic
from uuid import uuid4

from . import SDK_VERSION


def private_file(filename):
    path = Path(filename)
    if not path.is_absolute():
        raise ValueError("Expected absolute private file")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, encoding="utf-8") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PermissionError("Owner-only material required")
        value = stream.read(1_048_577)
        if len(value) > 1_048_576:
            raise ValueError("Invalid private configuration size")
        return value


def private_dir(path):
    path = Path(path)
    if not path.is_absolute():
        raise ValueError("Expected absolute private directory")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError("Owner-only directory required")
    return path


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate Pi tool argument")
    return result


def _native_calls(event, native):
    """Compare original provider JSON to Pi's decoded arguments. Never accept SDK repairs."""
    allowed = {tool["name"] for tool in native["tools"]}
    seen = {call["nativeId"] for group in native["groups"] for call in group["calls"]}
    calls = event.get("nativeCalls")
    if not isinstance(calls, list) or not calls:
        raise ValueError("Empty Pi tool group")
    result = []
    for call in calls:
        native_id, key = call["nativeId"], call["key"]
        if (not isinstance(native_id, str) or not native_id.strip() or native_id in seen or key not in allowed
                or not isinstance(call["arguments"], str) or not isinstance(call["args"], dict)):
            raise ValueError("Invalid Pi tool call")
        seen.add(native_id)
        args = json.loads(call["arguments"], object_pairs_hook=_unique_fields)
        if not isinstance(args, dict) or args != call["args"]:
            raise ValueError("Altered Pi tool arguments")
        json.dumps(args, allow_nan=False, ensure_ascii=False).encode()
        result.append({"nativeId": native_id, "key": key, "args": args})
    return result


async def _close_worker(proc):
    if proc.returncode is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
    await proc.wait()
    proc.stdin.close()


class TurnWorker:
    """Owned by one invocation of shared_turn. No idle or cross-account pool."""

    def __init__(self, subject, run):
        self.subject, self.run = subject, run
        self.proc = None
        self.busy = False
        self.step = 0

    async def __aenter__(self):
        self.owner = asyncio.current_task()
        return self

    async def __aexit__(self, *_):
        self.owner = None
        if self.proc is not None:
            await _close_worker(self.proc)
            self.proc = None


class PiRuntime:
    def __init__(self, spec, state):
        self.state = state
        self.node = Path(spec["nodePath"])
        self.sdk = Path(spec["sdkDir"])
        if not self.node.is_absolute() or not self.sdk.is_absolute() or not os.access(self.node, os.X_OK):
            raise ValueError("Expected installed Pi SDK and Node")
        package = json.loads((self.sdk / "package.json").read_text())
        if (package.get("name"), package.get("version")) != ("@earendil-works/pi-coding-agent", SDK_VERSION):
            raise ValueError("Unexpected Pi SDK")
        self.model = {k: spec["model"][k] for k in ("provider", "id", "authFile")}
        if spec["model"].get("modelsFile"):
            self.model["modelsFile"] = spec["model"]["modelsFile"]
        for k in ("authFile", "modelsFile"):
            if k in self.model:
                private_file(self.model[k])
        self.images = False
        self.ready = False
        self.native_protocol = None

    async def invoke(self, mode, *, subject="readiness", run=None, central=None, history=(), emit=None,
                     trace=None, message="", images=(), system=None, conversation_check=None, page=None,
                     streamable=False, proposal_tool=None, native=None, worker=None):
        run = run or str(uuid4())
        directory = private_dir(self.state / "workers" / hashlib.sha256(subject.encode()).hexdigest())
        agent_dir = private_dir(directory / "agent")
        env = {"HOME": str(directory), "PI_CODING_AGENT_DIR": str(agent_dir), "TMPDIR": str(private_dir(directory / "tmp")),
               "LANG": "en_US.UTF-8", "PATH": "/usr/bin:/bin"}
        payload = {"runId": run, "mode": mode, "model": self.model, "system": system, "message": message,
                   "history": history, "images": images, "tools": list(central.definitions.values()) if central else []}
        if page is not None:
            if (not conversation_check or history or page["proof"]["model"]!=self.model["provider"]+"/"+self.model["id"]
                    or "content" in page and not self.images):
                raise ValueError("Invalid shared media")
            payload["page"]=page
        if conversation_check is not None:
            if mode != "chat" or central is not None or images or not system:
                raise ValueError("Invalid shared text request")
            payload["shared"] = True
        if native is not None:
            if (conversation_check is None or page is not None or proposal_tool is not None
                    or self.native_protocol not in ("chat", "responses")
                    or not isinstance(native, dict) or type(native.get("version")) is not int or native["version"] != 1
                    or native.get("system") != system or native.get("prompt") != message
                    or native.get("history") != history):
                raise ValueError("Invalid native Pi snapshot")
            # An old worker must reject this mode, even if replaced after the readiness probe.
            payload["mode"] = "nativeStep"
            payload["native"] = {"protocol": self.native_protocol, "tools": native["tools"], "groups": native["groups"]}
            if "materials" in native:
                payload["native"]["materials"] = native["materials"]
        if streamable:
            if conversation_check is None or page is not None or central is not None or images or mode != "chat":
                raise ValueError("Invalid streamable shared request")
            if native is not None:
                if native["tools"] or emit is None:
                    raise ValueError("Only a tool-free native answer may stream")
                payload["native"]["answerOnly"] = True
            else:
                payload["streamable"] = True
        if proposal_tool is not None:
            if (
                conversation_check is None
                or page is not None
                or central is not None
                or images
                or mode != "chat"
                or not isinstance(proposal_tool, dict)
                or proposal_tool.get("name") != "agentbridge_propose_action"
                or not isinstance(proposal_tool.get("description"), str)
                or not proposal_tool["description"].strip()
                or not isinstance(proposal_tool.get("parameters"), dict)
            ):
                raise ValueError("Invalid proposal shared request")
            payload["proposalTool"] = proposal_tool
        if central and central.skill and central.skill.turn_material:
            # The in-memory model gets this turn's data only. Public history retains the original question.
            from nanobot_agentbridge.skill_turn import with_material
            payload.update(history=[], tools=[], message=with_material(message, central.skill.turn_material))
        elif central and central.skill and central.skill.preloaded:
            payload["tools"] = [central.definitions[name] for name in central.visible_tools()]
        started = monotonic()
        proc = None
        if worker is not None:
            if (native is None or worker.owner is not asyncio.current_task() or worker.busy
                    or (subject, run) != (worker.subject, worker.run) or native.get("step") != worker.step + 1):
                raise ValueError("Invalid native worker scope")
            proc = worker.proc
            payload["workerStep"] = native["step"]
        if proc is None:
            script = Path(__file__).with_name("worker.mjs")
            proc = await asyncio.create_subprocess_exec(str(self.node), str(script), str(self.sdk),
                    cwd=directory, env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL, limit=2_097_152)
        if worker is not None:
            worker.busy = True
            worker.proc = proc
        last_stage = "model" if mode != "ready" else "startup"
        if native is not None and native["groups"]:
            last_stage = "model_after_tool"
        frames = attempts = 0
        first_ms = last_ms = None
        failure = None
        completed = False
        terminal = "missing"
        provider_frames = http_status = None
        try:
            async with asyncio.timeout(100 if mode == "completion" else 10 if mode == "ready" else 240):
                async def write(value):
                    proc.stdin.write(json.dumps(value, ensure_ascii=False).encode() + b"\n")
                    await proc.stdin.drain()
                if trace is not None and mode != "ready":
                    trace(last_stage)
                await write(payload)
                final, total, tool_ids = None, 0, set()
                async for line in proc.stdout:
                    frames += 1
                    if native is not None:
                        last_ms = round((monotonic() - started) * 1000)
                        if frames == 1:
                            first_ms = last_ms
                    event = json.loads(line)
                    if (worker is not None and terminal == "native_calls"
                            and event == {"runId": run, "kind": "idle", "step": payload["workerStep"]}):
                        worker.step = payload["workerStep"]
                        completed = True
                        return final
                    if event.get("runId") != run or final is not None or failure is not None:
                        raise RuntimeError("Invalid Pi worker frame")
                    kind = event.get("kind")
                    if (native is not None and kind not in ("conversation_check", "native_calls", "final", "failed")
                            and not (kind == "delta" and streamable and attempts > 0)):
                        raise RuntimeError("Unexpected native Pi worker frame")
                    if kind == "ready" and mode == "ready":
                        final = event
                    elif kind == "conversation_check" and conversation_check is not None:
                        attempts += 1
                        if native is not None and attempts > 3:
                            raise RuntimeError("Unexpected native Pi retry")
                        if event.get("attempt") != attempts or page and (attempts!=1 or event.get("proof")!=page["proof"]):
                            raise RuntimeError("Invalid Pi conversation attempt")
                        await conversation_check()
                        await write({"runId": run, "kind": "conversation_allowed", "attempt": attempts})
                    elif kind == "native_calls" and native is not None and 1 <= attempts <= 3:
                        final = {"nativeCalls": _native_calls(event, native), "usage": event.get("usage")}
                        terminal = "native_calls"
                    elif kind == "final" and mode != "ready" and isinstance(event.get("text"), str) and len(event["text"]) <= 200_000:
                        if native is not None and (not 1 <= attempts <= 3 or "nativeCalls" in event):
                            raise RuntimeError("Invalid Pi terminal frame")
                        last_stage = "answer_generated"
                        if trace is not None:
                            trace("answer_generated")
                        final = event
                        terminal = "final"
                    elif kind == "proposal" and conversation_check is not None and proposal_tool is not None:
                        prop = event.get("proposal")
                        if (
                            attempts < 1
                            or not isinstance(prop, dict)
                            or not isinstance(prop.get("action"), str)
                            or not prop["action"].strip()
                            or not isinstance(prop.get("arguments"), dict)
                        ):
                            raise RuntimeError("Invalid Pi proposal frame")
                        final = {"proposal": prop, "usage": event.get("usage")}
                    elif kind == "stage" and mode == "chat" and isinstance(event.get("stage"), str):
                        if event["stage"] in ("tool_result_sent", "model_after_tool"):
                            last_stage = event["stage"]
                            if trace is not None:
                                trace(event["stage"])
                    elif kind == "model_error" and mode == "chat" and event.get("reason") in ("overload", "provider"):
                        logging.getLogger(__name__).warning("Pi model run=%s category=%s", run, event["reason"])
                        if trace is not None:
                            trace("model_error", reason="model_overload" if event["reason"] == "overload" else "model_provider")
                    elif kind == "delta" and mode == "chat" and isinstance(event.get("text"), str):
                        total += len(event["text"])
                        if total > 200_000:
                            raise RuntimeError("Pi output limit reached")
                        if conversation_check is None and (not central or not central.governed_result and not (central.repair and central.repair.source)
                                and not (central.skill and (central.skill.work_log_profile or central.skill.exclusive_id))):
                            emit("delta", event["text"])
                        elif conversation_check is not None and streamable and page is None and emit is not None:
                            if attempts < 1:
                                raise RuntimeError("Pi streamed delta before conversation check")
                            res = emit("delta", event["text"])
                            if inspect.isawaitable(res):
                                await res
                    elif kind == "tool" and mode == "chat" and central:
                        call_id, name = event["callId"], event["name"]
                        if not isinstance(call_id, str) or not 0 < len(call_id) < 256 or call_id in tool_ids or len(tool_ids) >= 64:
                            raise RuntimeError("Invalid Pi tool event")
                        tool_ids.add(call_id)
                        if name in central.definitions:
                            last_stage = "tool_started"
                            emit("tool_started", name)
                            if trace is not None:
                                trace("tool_started", tool=name, task_id=getattr(central.task_context, "task_id", None))
                        text = await central.call(name, event["arguments"])
                        await central.require_binding()
                        if name in central.definitions:
                            last_stage = "tool_finished"
                            emit("tool_finished", name)
                            if trace is not None:
                                trace("tool_finished", tool=name, task_id=getattr(central.task_context, "task_id", None))
                        if central.governed_result and central.governed_result[0] == "waiting":
                            # The server emits the authoritative waiting text. A further
                            # model turn cannot complete or authorize the user's card.
                            return {"text": ""}
                        await write({"runId": run, "kind": "result", "callId": call_id, "text": text,
                                     "visibleTools": central.visible_tools()})
                    elif kind == "failed":
                        from nanobot_agentbridge.turn_transport import WorkerFailure
                        # Drain to EOF under the original deadline. Killing on this
                        # frame races Node's exit and discards the real exit code.
                        terminal = "failed"
                        failure = WorkerFailure(event.get("category") or "runtime", event.get("stage") or last_stage,
                                                last_stage=last_stage)
                        if native is None:
                            raise failure
                        if type(event.get("providerFrames")) is int:
                            provider_frames = event["providerFrames"]
                        if type(event.get("httpStatus")) is int:
                            http_status = event["httpStatus"]
                    else:
                        raise RuntimeError("Pi worker failed")
                code = await proc.wait()
                if failure is not None:
                    raise failure
                if code or final is None or (worker is not None and terminal == "native_calls"):
                    from nanobot_agentbridge.turn_transport import WorkerFailure
                    failure = WorkerFailure("model_incomplete" if not code and native is not None else "process_exit",
                                            last_stage)
                    raise failure
                completed = True
                return final
        except TimeoutError:
            from nanobot_agentbridge.turn_transport import WorkerFailure
            failure = WorkerFailure("timeout", last_stage)
            raise failure from None
        finally:
            if worker is not None:
                worker.busy = False
            if worker is None or not completed or terminal != "native_calls":
                if worker is not None:
                    worker.proc = None
                await _close_worker(proc)
            if native is not None:
                category = failure.category if failure else ("ok" if completed else "interrupted")
                logging.getLogger(__name__).log(
                    logging.INFO if completed else logging.WARNING,
                    "Pi native run_hash=%s step=%d attempts=%d stage=%s category=%s frames=%d "
                    "terminal=%s exit=%s provider_frames=%s http=%s first_ms=%s last_ms=%s elapsed_ms=%d",
                    hashlib.sha256(run.encode()).hexdigest()[:16], native.get("step", 0), attempts,
                    failure.stage if failure else last_stage, category, frames, terminal, proc.returncode,
                    provider_frames, http_status, first_ms, last_ms, round((monotonic() - started) * 1000))

    async def check(self):
        checked = await self.invoke("ready")
        self.native_protocol = checked.get("nativeProtocol")
        self.images, self.ready = checked.get("images") is True, True
