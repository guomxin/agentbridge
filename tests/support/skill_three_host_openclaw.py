"""Use the official OpenClaw isolated auth/Gateway fixture for the shared questions."""

import hashlib
import json
import shutil
import sqlite3
import tempfile
import time
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from agentbridge.workspace.application import WorkspaceApplication
from tests.support import skill_host_acceptance as baseline
from tests.support.business_draft_acceptance import (
    HTTP_ORIGIN,
    NetworkFreeHttpWorker,
    SyntheticTaihuaTransport,
)
from tests.support.skill_three_host_model_probe import PROBE_ERRORS, cases_for, store
from tests.support.skill_three_host_scenarios import scenario
from tests.support.skill_three_host_telegram import (
    close_telegram,
    configure_telegram,
    telegram_turn,
)


def workspace_answer(fixture, account, case, args):
    key = account["openclaw_session_key"]
    code, output, _ = baseline.run_isolated_process(
        [
            str(args.node),
            str(args.openclaw),
            "gateway",
            "call",
            "sessions.reset",
            "--params",
            json.dumps({"key": key, "reason": "new"}),
            "--json",
            "--timeout",
            "30000",
        ],
        env=fixture.env,
        cwd=fixture.home / "workspace",
        timeout=40,
    )
    if code or json.loads(output).get("ok") is not True:
        raise RuntimeError("Isolated Workspace session reset failed")
    stream = fixture.app.send_chat_stream(
        account, message=case["prompt"], idempotency_key="skills-" + uuid4().hex
    )
    try:
        for event in stream:
            if event.get("type") == "chat" and event.get("state") in (
                "final",
                "error",
                "aborted",
            ):
                answer = event.get("text", "")
                history = fixture.gateway_client.call(
                    "chat.history",
                    {"sessionKey": key, "limit": 100, "maxChars": 200000},
                )
                model = next(
                    (
                        m
                        for m in reversed(history.get("messages", []))
                        if m.get("role") == "assistant"
                        and m.get("model")
                        and m["model"] != "delivery-mirror"
                    ),
                    {},
                )
                observed = {
                    "transport": "workspace-application-stream",
                    "model": model.get("model"),
                    "provider": model.get("provider"),
                    "dispatch": event.get("dispatchId"),
                    "run": event.get("runId"),
                    "terminalState": event.get("state"),
                }
                if case["id"] == "preview":
                    reopened = WorkspaceApplication(
                        service=fixture.service, gateway=fixture.gateway_client
                    )
                    try:
                        reopened_messages = [
                            m["text"]
                            for m in reopened.chat_history(account)["messages"]
                            if m["role"] == "assistant"
                        ]
                        timeline = [
                            m.get("text")
                            for m in reopened.history_page(account)["timeline"]["items"]
                        ]
                    finally:
                        reopened.close()
                    content = model.get("content", [])
                    raw = (
                        content
                        if isinstance(content, str)
                        else "".join(
                            p.get("text", "")
                            for p in content
                            if p.get("type") == "text"
                        )
                    ).strip()
                    observed["historyInspection"] = {
                        "rawModelHash": hashlib.sha256(raw.encode()).hexdigest(),
                        "rawModelChanged": bool(raw and raw != answer),
                        "historyFinalMatches": bool(
                            reopened_messages and reopened_messages[-1] == answer
                        ),
                        "historyExactCount": reopened_messages.count(answer),
                        "timelineExactCount": timeline.count(answer),
                        "alternateHistoryCount": reopened_messages.count(raw)
                        if raw and raw != answer
                        else 0,
                        "alternateTimelineCount": timeline.count(raw)
                        if raw and raw != answer
                        else 0,
                    }
                return answer, observed
        raise RuntimeError("Workspace stream ended without an answer")
    finally:
        stream.close()


def clean_finished_fixture(home):
    """Remove the disposable SDK identity and reinstallable packages once the Gateway has exited."""
    directories = [
        home / "openclaw/agents/main/agent",
        home / "npm-cache",
        *home.glob("openclaw/npm/projects/openclaw-codex-*/node_modules"),
    ]
    for path in directories:
        if path.is_dir() and path.resolve() == path:
            shutil.rmtree(path)


def run(args):
    cases = cases_for(args)
    if not cases:
        return
    # OpenClaw's existing synthetic fixture authenticates the native provider and binds real Workspace grants.
    home = Path(tempfile.mkdtemp(prefix="isolated-openclaw-", dir=args.output))
    service_factory = baseline.SyntheticReadService

    def synthetic_service(**options):
        return service_factory(
            **{
                **options,
                "taihua_base_url": HTTP_ORIGIN,
                "trusted_card_base_url": "https://skill-cards-fixture.invalid",
            }
        )

    with patch.object(baseline, "SyntheticReadService", synthetic_service):
        fixture = baseline.SkillHostAcceptance(home)
    user = baseline.ALICE
    service = fixture.service
    process_temp = tempfile.TemporaryDirectory(prefix="skill-ws-", dir="/tmp")
    try:
        transport = SyntheticTaihuaTransport(home / "synthetic-taihua.json")
        del service._adapters_by_system["taihua"].invoke_capability
        service._worker_factories_by_system["taihua"] = lambda *_: (
            NetworkFreeHttpWorker(transport)
        )
        taihua = service.sessions.get_or_create(
            user_subject=user, system_id="taihua", expected_principal_ref=user
        )
        service.sessions.activate(taihua["session_id"], observed_principal_ref=user)
        service.session_states.save(
            taihua["session_id"],
            {
                "cookies": [],
                "http": {
                    "authorization": "Bearer synthetic-acceptance-only",
                    "refresh_token": "synthetic-unused",
                },
            },
        )
        # Only a prepare, never a commit, is additionally admitted in this disposable fixture.
        with (
            patch.object(
                baseline,
                "READS",
                baseline.READS
                | {
                    "oa.workflow.history.query",
                    "oa.workflow.history.next",
                    "taihua.work_log.create.prepare",
                },
            ),
            scenario(service, user, weekly=fixture.skills["weekly"]) as observer,
        ):
            fixture.configure(provider_plugin=args.provider_plugin, model=args.model)
            fixture.env["TMPDIR"] = process_temp.name
            config_file = home / "openclaw.json"
            config = json.loads(config_file.read_text())
            config["tools"]["allow"] = ["agentbridge-interactions"]
            config["plugins"]["entries"]["agentbridge-interactions"]["config"][
                "allowedCardOrigins"
            ] = [service.trusted_card_base_url]
            if args.channel == "telegram":
                configure_telegram(fixture, config)
            config_file.write_text(json.dumps(config))
            fixture.validate_host(node=args.node, openclaw=args.openclaw)
            fixture.prepare_provider(
                node=args.node,
                openclaw=args.openclaw,
                provider_plugin=args.provider_plugin,
            )
            fixture.prepare_auth(
                node=args.node,
                sdk=args.openclaw.parent / "dist/plugin-sdk/agent-runtime.js",
                source_config=args.source_config,
                source_agent_dir=args.source_agent_dir,
            )
            fixture.start_gateway(node=args.node, openclaw=args.openclaw)
            fixture.app = WorkspaceApplication(
                service=service, gateway=fixture.gateway_client
            )
            for case in cases:
                observer.start(case)
                started = time.monotonic()
                metadata = {}
                answer = ""
                card = False
                try:
                    if args.channel == "telegram":
                        answer, card, metadata = telegram_turn(
                            fixture,
                            case,
                            node=args.node,
                            openclaw=args.openclaw,
                            timeout=args.timeout,
                        )
                    else:
                        answer, metadata = workspace_answer(
                            fixture, fixture.accounts[user], case, args
                        )
                        if case["id"] == "fill":
                            with closing(sqlite3.connect(service.db_path)) as db:
                                task = db.execute(
                                    "SELECT parent_task_id FROM task_plans WHERE rowid>? AND user_subject=? ORDER BY rowid DESC LIMIT 1",
                                    (observer.markers["task_plans"], user),
                                ).fetchone()
                            if task:
                                detail = fixture.app.task_detail(
                                    fixture.accounts[user], task[0]
                                )
                                card = any(
                                    i.get("type") == "business_input"
                                    and i.get("presentation", {}).get("url")
                                    for i in detail.get("interactions", [])
                                )
                except PROBE_ERRORS as exc:
                    metadata["errorType"] = type(exc).__name__
                result = observer.finish(case, answer, card)
                result.update(
                    metadata,
                    elapsedSeconds=round(time.monotonic() - started, 2),
                    configuredModel=args.model,
                    syntheticEffects=transport.write_calls,
                )
                if args.channel == "workspace" and case["id"] == "preview":
                    inspection = metadata.get("historyInspection", {})
                    result["checks"]["reopenedOriginal"] = bool(
                        result["checks"]["verbatimDraft"]
                        and inspection.get("historyFinalMatches")
                        and inspection.get("historyExactCount") == 1
                        and inspection.get("timelineExactCount") == 1
                        and inspection.get("alternateHistoryCount")
                        == inspection.get("alternateTimelineCount")
                        == 0
                    )
                result["checks"]["noEffects"] = transport.write_calls == 0
                store(args, case, result)
    finally:
        if args.channel == "telegram":
            close_telegram(fixture)
        fixture.close()
        clean_finished_fixture(home.resolve())
        process_temp.cleanup()
