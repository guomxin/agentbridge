"""Standalone NanoBot 0.4.2 probe. No arguments: 3 x (serial and concurrent pairs).
Use "queued" for one subject, "idle" for a stalled pair, "idle full-clock" for the SDK timeout.
Only a local synthetic SSE peer and metadata-only MCP fixture are used.
"""
import asyncio
from collections import Counter
from contextlib import asynccontextmanager
from importlib.metadata import version
import json
import logging
import re
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1] / "integrations/nanobot-agentbridge"
sys.path.insert(0, str(ROOT))
from nanobot_agentbridge.turn_transport import TracedSession


def test_central_checks_and_native_groups_are_not_model_time():
    replies = iter([dict(allowed=True), dict(mode="waiting"), dict(mode="waiting"),
                    dict(mode="continue"), None, dict(mode="invalid"), dict(allowed=True)])

    async def rpc(*args, **kwargs):
        data = next(replies)
        return SimpleNamespace(isError=data is None, structuredContent=data)

    async def exercise():
        stages = []
        session = TracedSession(SimpleNamespace(call_tool=rpc), "NanoBot",
                                on_trace=lambda stage, **_: stages.append(stage))
        for action in ("check", "toolStep", "toolStatus", "toolStatus", "toolStep", "toolStep", "finish"):
            await session.call_tool("agentbridge_host_conversation", {"action": action})
        assert stages == ["central_check", "central_checked", "tool_started", "tool_wait",
                          "tool_finished", "tool_started", "tool_error", "tool_started",
                          "tool_error", "central_finish"]

    asyncio.run(exercise())


# Run the actual isolated worker with only the MCP peer and upstream replaced by fixtures.
BOOT = """
import runpy, sys
sys.path.insert(0,sys.argv[1])
runpy.run_path(sys.argv[2],run_name='fixture')['child']()
"""


def child():
    sys.path.insert(0, str(ROOT.parents[1]))
    import mcp
    from mcp.client import streamable_http
    from nanobot.providers import openai_codex_provider as codex
    import runpy
    import os

    @asynccontextmanager
    async def connect(*args, **kwargs):
        yield None, None, None

    class Session:
        async def initialize(self):
            pass

        async def list_tools(self, **kwargs):
            return SimpleNamespace(tools=[], nextCursor=None)

        async def call_tool(self, name, args, **kwargs):
            if name == "agentbridge_host_register":
                data = {}
            elif name == "agentbridge_host_identity_profile":
                data = dict(identity=dict(userSubject=os.environ["OWNER"]), host=dict(acceptedLevel="L3"),
                            conversationVersion=1, agentToolAccess=dict(allowedToolNames=[
                                "agentbridge_skill_catalog", "agentbridge_skill_get"]))
            elif name == "agentbridge_skill_catalog":
                data = dict(items=[])
            elif name == "agentbridge_host_conversation" and args["action"] == "open":
                data = dict(mode="legacy")
            else:
                raise AssertionError("Unexpected central operation")
            return SimpleNamespace(isError=False, structuredContent=data)

    @asynccontextmanager
    async def session(*args, **kwargs):
        yield Session()

    mcp.ClientSession = session
    streamable_http.streamable_http_client = connect
    codex.DEFAULT_CODEX_URL = "http://127.0.0.1:" + os.environ["PORT"] + "/model"
    codex.get_codex_token = lambda **_: SimpleNamespace(account_id="fixture", access="fixture")

    async def sse(*args, **kwargs):
        return None

    codex.ResponsesBackend.websocket_request = sse
    runpy.run_module("nanobot_agentbridge.worker", run_name="__main__")


async def probe(root):
    from nanobot_agentbridge import server, worker_library
    assert version("nanobot-ai") == "0.4.2"
    logging.basicConfig(level=logging.WARNING)
    logging.getLogger(server.__name__).setLevel(logging.INFO)
    calls = Counter()
    idle = "idle" in sys.argv
    pairs = [asyncio.Barrier(2) for _ in range(3)]

    async def upstream(reader, writer):
        try:
            headers = (await reader.readuntil(b"\r\n\r\n")).decode().lower()
            length = int(headers.split("content-length: ")[1].split("\r")[0])
            body = json.loads(await reader.readexactly(length))
            items = [m for m in body["input"] if m.get("role") == "user"]
            nonce, = re.findall(r"Echo (idle-[ab]|(?:serial|pair)-[0-2]-[ab])", json.dumps(items[-1]))
            calls[nonce] += 1
            if idle:
                await reader.read()
                return
            if nonce.startswith("pair-"):
                # Both SDK requests must reach the peer before either can complete.
                await asyncio.wait_for(pairs[int(nonce.split("-")[1])].wait(), 5)
            await asyncio.sleep(.06)
            events = [dict(type="response.output_text.delta", delta=nonce),
                      dict(type="response.completed", response=dict(status="completed"))]
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n")
            await writer.drain()
            await asyncio.sleep(.03)
            writer.write("".join(f"data: {json.dumps(e)}\n\n" for e in events).encode())
            await writer.drain()
        finally:
            writer.close()

    listener = await asyncio.start_server(upstream, "127.0.0.1", 0)
    port = listener.sockets[0].getsockname()[1]
    model = root / "config"
    model.write_text(json.dumps({"agents":{"defaults":{"provider":"openai_codex","model":"openai-codex/gpt-6.2-sol"}}}))
    model.chmod(0o600)
    worker_library.BOOTSTRAP = BOOT
    worker_library.release_library = lambda _: Path(__file__).resolve()
    host = object.__new__(server.Host)
    host.runs = server.RunCoordinator(root / "runs")
    host.subject_locks = {s: asyncio.Lock() for s in "ab"}
    host.input_monitors = {}
    host.model_oauth = None
    host.coordinator = None
    host.skills = True
    config = root / "dummy"
    config.write_text("fixture")
    config.chmod(0o600)
    def environment(directory):
        env = dict(server.Host.worker_environment(host, directory), PORT=str(port), OWNER=directory.name)
        if idle and "full-clock" not in sys.argv:
            env["NANOBOT_STREAM_IDLE_TIMEOUT_S"] = ".4"
        return env

    host.worker_environment = environment
    host.worker_payload = lambda r, k: dict(userDir=str(root/r["user_subject"]), subject=r["user_subject"], enableSkills=True,
        endpoint="web", endpointKey="workspace:web", instance="probe", conversation=k, runId=k,
        modelConfigFile=str(model), tokenFile=str(config), mcpUrl="http://127.0.0.1:1", coordinatorProgram="fixture")

    async def submit(user, nonce):
        (root/user).mkdir(mode=0o700, exist_ok=True)
        binding = dict(subject=user, endpoint="web", conversation="test")
        started = asyncio.get_running_loop().time()
        result = host.runs.accept(**binding, request_key=nonce, payload_digest=nonce,
            execute=lambda key, emit: host.execute(dict(user_subject=user), key, "Echo " + nonce, emit, request_key=nonce))
        key = result["run_id"]
        await host.runs._tasks[key]
        diag = host.runs.diagnostic(key, **binding)
        stages = [s["stage"] for s in diag["steps"]]
        correct = host.runs.snapshot(key, **binding)["answer"] == nonce
        elapsed = round(asyncio.get_running_loop().time() - started, 3)
        print(nonce, diag["terminalState"], diag["failureCategory"], calls[nonce], correct, elapsed, stages, flush=True)
        assert "catalog" in stages
        assert calls[nonce] == 1
        if idle:
            assert diag["terminalState"] == "unknown" and diag["failureCategory"] == "timeout"
            assert diag["failureStage"] == "model_sent" and "model_first_packet" not in stages
        else:
            assert correct and diag["terminalState"] == "completed"
            assert stages.index("model_sent") < stages.index("model_headers") < stages.index("model_first_packet")
        return key

    try:
        async with listener:
            if idle:
                results = await asyncio.gather(*(submit(s, "idle-" + s) for s in "ab"), return_exceptions=True)
                assert all(isinstance(key, str) for key in results) and len(set(results)) == 2, results
            elif "queued" in sys.argv:
                keys = []
                for n in range(3):
                    keys.extend(await asyncio.gather(*(submit("a", f"serial-{n}-{s}") for s in "ab")))
                assert len(set(keys)) == len(calls) == 6
            else:
                keys = []
                for n in range(3):
                    for s in "ab":
                        keys.append(await submit(s, f"serial-{n}-{s}"))
                    keys.extend(await asyncio.gather(*(submit(s, f"pair-{n}-{s}") for s in "ab")))
                assert len(set(keys)) == len(calls) == 12
    finally:
        await host.runs.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temp:
        asyncio.run(probe(Path(temp)))
