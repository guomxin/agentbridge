"""Run three durable workers and an independent turn against one Central store."""
from concurrent.futures import ThreadPoolExecutor
import json
from threading import Event
from time import monotonic

from agentbridge.core import conversation_tool_catalog as catalog
from agentbridge.core.conversation_worklog import proposal_for
from agentbridge.core.mcp_identities import McpIdentityTokenStore
from tests.support.native_tool_scenarios import OWNER, mark_rendered
from tests.support.skill_host_acceptance import SyntheticWorker
from tests.support.skill_three_host_scenarios import DAY
from tests.test_business_watch_service import create, snapshot
from tests.test_native_watches import lab  # noqa: F401


def _foreground(client, submitted):
    started = monotonic()
    client.open()
    opened = monotonic()
    result, = client.call((catalog.PROFILE, {}))
    assert "业务助手" in result["domains"]
    usable = monotonic()
    client.finish("已核对服务目录。")
    mark_rendered(client)
    return dict(queue=started-submitted, admission=opened-started, first=usable-submitted,
                complete=monotonic()-submitted)


def _overlap(lab, monkeypatch, *, loaded_first=False):
    service, client = lab.service, lab.client
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(client.rule, autonomy=True)]))
    bench = service.skill_authoring.workbench
    drafts = service.skill_authoring.list(OWNER)["items"]
    job = bench.generate(OWNER, material="整理会议记录", request_key="generate")
    watch = create(lab, subject=OWNER)
    identity = McpIdentityTokenStore(service.db_path).resolve_client(client.token)
    task = service.ensure_host_task(user_subject=OWNER, token_id=client.token, agent_host="acceptance-plan",
        host_task_key="parallel", endpoint_key="parallel-plan", client_type="web", external_subject=OWNER,
        conversation_ref="parallel-plan", title="合成计划")["task"]["taskId"]
    session = service.sessions.find(user_subject=OWNER, system_id="oa")
    service.session_states.save(session["session_id"], {"cookies": []})
    monkeypatch.setitem(service._worker_factories_by_system, "oa", lambda sid, _: SyntheticWorker(sid))
    release = Event()
    entered = {name: Event() for name in ("plan", "author", "watch")}
    events = {}

    def hold(name):
        events[name] = monotonic()
        entered[name].set()
        assert release.wait(12)

    def generate(*args):
        hold("author")
        proposal = dict(name="会议方法", description="根据给定文字整理会议",
                        selection=dict(use_when="整理会议", not_for="查询和提交业务", output="决定与计划"),
                        instructions="输入会议记录。步骤：提取决议和行动，列出依据，材料不足时追问。")
        return {"text": json.dumps(dict(kind="method", proposal=proposal))}

    def observe(*args, **kwargs):
        hold("watch")
        return snapshot(name="已检查")

    lab.observe.side_effect = observe
    read = service.adapter.invoke_capability

    def delayed(*args, **kwargs):
        hold("plan")
        return read(*args, **kwargs)

    monkeypatch.setattr(service.adapter, "invoke_capability", delayed)
    samples = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        def foreground(key):
            samples[key] = pool.submit(_foreground, client, monotonic()).result(timeout=6)

        if not loaded_first:
            foreground("idle")
        try:
            start = monotonic()
            plan = pool.submit(service.prepare_task_plan, user_subject=OWNER, task_id=task,
                               proposal=proposal_for(dict(profile="preview", collections=["done"], log_date=DAY)),
                               granted_scopes=identity["scopes"], authority_identity=identity, idempotency_key="plan")
            author = pool.submit(bench.run_once, generate)
            check = pool.submit(lab.watches.check, OWNER, watch["watch_id"], expected_version=watch["version"])
            for name, future in zip(entered, (plan, author, check)):
                if not entered[name].wait(4):
                    raise AssertionError((name, future.result(timeout=1)))
            foreground("loaded")
            assert not any(f.done() for f in (plan, author, check))
            # Cancel only the outstanding assistant generation. No other worker
            # may consume its cancellation or persist the late completion.
            bench.cancel(OWNER, job["job_id"])
            samples["gates"] = {k: t-start for k, t in events.items()}
        finally:
            release.set()
        assert plan.result()["status"] == "succeeded"
        assert check.result()["watch"]["version"] > watch["version"]
        author.result()
        assert bench.jobs(OWNER, job["job_id"])["state"] == "canceled"
        assert service.skill_authoring.list(OWNER)["items"] == drafts
        if loaded_first:
            foreground("idle")
    return samples


def test_independent_short_turn_completes_before_all_three_receipts(lab, monkeypatch):
    _overlap(lab, monkeypatch)
