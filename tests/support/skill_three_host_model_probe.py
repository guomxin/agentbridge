"""Run the shared skill questions against independently configured real host models and loopback business services."""

import argparse
import json
import os
import re
import sqlite3
import subprocess
import time
from contextlib import closing, contextmanager, nullcontext
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

from tests.support.adapter_versions import PI_ADAPTER_VERSION
from tests.support.skill_three_host_matrix import (
    CLASSIC, EXPANDED, continuous_questions, pending_cases, private_json, receipt_path, run_identity,
)
from tests.support.skill_three_host_scenarios import scenario
from tests.test_action_matrix_acceptance import effects

PROBE_ERRORS = (
    AssertionError,
    KeyError,
    OSError,
    RuntimeError,
    ValueError,
    sqlite3.Error,
    subprocess.SubprocessError,
    httpx.HTTPError,
)


def store(args, case, result):
    path = receipt_path(args.output, args.host, args.channel, case)
    if run_identity(args) != args.identity:
        raise ValueError("Runner identity changed during the observation. Use a fresh output directory.")
    result.update(
        host=args.host,
        channel=args.channel,
        observed=datetime.now(UTC).isoformat(),
        modelSource="configured host SDK; synthetic business data, loopback private endpoint",
        prompt=case["prompt"],
        commit=args.identity["commit"],
        configuredModel=args.identity["configuredModel"],
        identity=args.identity,
    )
    result["answer"] = re.sub(r"https?://\S+", "[链接已脱敏]", result.get("answer", ""))
    private_json(path, result)
    print(
        json.dumps(
            {
                "host": args.host,
                "channel": args.channel,
                "case": case["id"],
                "checks": result.get("checks"),
                "error": result.get("errorType"),
                "effects": result.get("syntheticEffects"),
            },
            ensure_ascii=False,
        ),
        flush=True,
    )


def observed_turn(observer, case, send, app, account, effects_count):
    """Read an actual delivery and attribute its evidence to this turn only."""
    observer.start(case)
    answer, card, meta, recovered, urls = "", False, {}, False, None
    try:
        answer, card, meta = send(case)
        urls = meta.pop("_card_urls", None)
        if case.get("requires"):
            recovered = observer.recovery(app, account, case, answer, urls)
            if case["id"] == "timeout-status" and card:
                recovered = False
    except PROBE_ERRORS as exc:
        meta["errorType"] = type(exc).__name__
    result = observer.finish(case, answer, card, recovered=recovered)
    result.update(meta)
    result["syntheticEffects"] = effects_count()
    result["checks"]["noEffects"] = result["syntheticEffects"] == 0
    result["checks"]["deliveryFinished"] = (
        not result.get("errorType") and result.get("terminalState") not in {"aborted", "error"}
    )
    if case["id"] == "fill":
        if urls is not None:
            result["checks"]["originalPresentation"] = observer.same_presentation(urls)
            if meta.get("standaloneCard") and not result["checks"]["originalPresentation"]:
                result["checks"]["deliveryFinished"] = False
        observer.prerequisite = {
            "checks": result["checks"], "elapsedSeconds": result["elapsedSeconds"],
            "case": case["id"], "verified": all(result["checks"].values()),
        }
    return result


def run_question(observer, case, send, app, account, effects_count):
    """A dependent turn uses one verified original per disposable fixture."""
    if case.get("requires"):
        if not hasattr(observer, "prerequisite"):
            seed = next(row for row in CLASSIC if row["id"] == case["requires"])
            observed_turn(observer, seed, send, app, account, effects_count)
        if not observer.prerequisite["verified"]:
            return {"case": case["id"], "blocked": "original_card_unverified",
                    "prerequisite": observer.prerequisite, "checks": {"originalPending": False}}
    result = observed_turn(observer, case, send, app, account, effects_count)
    if case.get("requires"):
        result["prerequisite"] = observer.prerequisite
    return result


def trusted_card(url, allowed):
    parsed = urlsplit(url or "")
    expected = urlsplit(allowed or "")
    return (
        parsed.scheme == "https"
        and parsed.netloc == expected.netloc
        and parsed.username is None
        and parsed.password is None
        and bool(parsed.path.strip("/"))
    )


def completed_workspace_card(fixture, app, account, instance, key, event):
    """A completed chat may have retired its live link. Check its existing task card instead."""
    run, dispatch_id = event.get("runId"), event.get("dispatchId")
    if not run or not dispatch_id:
        return None
    dispatch = app.store.get_host_dispatch(dispatch_id, user_subject=account["user_subject"])
    if (dispatch["state"] != "completed" or dispatch["dispatch_id"] != dispatch_id
            or dispatch["accepted_run_id"] != run
            or dispatch["idempotency_key"] != key or dispatch["instance_id"] != instance
            or dispatch["account_id"] != account["account_id"] or dispatch["user_subject"] != account["user_subject"]):
        return None
    app.store.dispatch_binding(dispatch)
    # Never use detail projection to manufacture the first presentation.
    with closing(sqlite3.connect(fixture.service.db_path)) as db:
        rows = db.execute("""
            SELECT t.task_id,i.interaction_id,x.card_url
            FROM agent_tasks t JOIN task_plans p ON p.parent_task_id=t.task_id AND p.user_subject=t.user_subject
            JOIN task_plan_steps s ON s.plan_id=p.plan_id AND s.step_key=p.current_step_key
              AND s.operation_id=t.current_operation_id AND s.interaction_id=t.current_interaction_id
            JOIN task_interactions ti ON ti.task_id=t.task_id AND ti.user_subject=t.user_subject
              AND ti.interaction_id=s.interaction_id AND ti.last_state='pending'
            JOIN interactions i ON i.interaction_id=ti.interaction_id AND i.user_subject=t.user_subject
              AND i.operation_id=s.operation_id AND i.interaction_type='business_input'
            JOIN field_submissions f ON f.user_subject=t.user_subject AND f.submission_id=i.resource_id
              AND f.create_operation_id=s.operation_id AND f.capability_name=s.capability_name
            JOIN field_submission_presentations x ON x.submission_id=f.submission_id AND x.user_subject=t.user_subject
              AND x.endpoint_id=t.origin_endpoint_id AND x.state='active'
            WHERE t.user_subject=? AND t.agent_host=? AND t.origin_endpoint_id=? AND t.active_conversation_ref=?
              AND t.host_task_key=? AND t.status='waiting_user' AND p.state='waiting_user' AND s.state='waiting_user'
              AND s.capability_name='taihua.work_log.create.prepare' AND p.commit_operation_id IS NULL
              AND f.state='pending' AND f.consume_operation_id IS NULL AND f.submitted_at IS NULL
              AND x.opened_at IS NULL AND x.submitted_at IS NULL
              AND min(julianday(i.expires_at),julianday(f.expires_at),julianday(x.expires_at))>julianday('now')
        """, (account["user_subject"], dispatch["agent_host"], dispatch["origin_endpoint_id"],
              dispatch["conversation_ref"], run)).fetchall()
    if len(rows) != 1:
        return None
    task, interaction, original = rows[0]
    if not any(t["task_id"] == task and t["status"] == "waiting_user" and t["current_interaction_id"] == interaction
               for t in app.list_tasks(account, active_only=True)):
        return None
    detail = app.task_detail(account, task)
    current = detail.get("interaction") or {}
    presentation = current.get("presentation") or {}
    url = presentation.get("url")
    parsed = urlsplit(original)
    if (current.get("taskId") == task and current.get("interactionId") == interaction
            and current.get("state") == "pending" and current.get("type") == "business_input"
            and presentation.get("endpointId") == dispatch["origin_endpoint_id"]
            and url in (original, parsed._replace(path="/flow" + parsed.path).geturl())
            and trusted_card(url, fixture.service.trusted_card_base_url)):
        return url
    return None


def workspace_turn(fixture, app, case, instance):
    account = fixture.service.workspace.get_account(fixture.account["account_id"])
    selected = app.hosts.choices(account["account_id"])
    if selected["default_instance_id"] != instance:
        selected = app.hosts.set_default(
            account["account_id"], instance, expected_revision=selected["revision"]
        )
    key = "skills-" + uuid4().hex
    stream = app.send_chat_stream(
        account,
        message=case["prompt"],
        idempotency_key=key,
        instance_id=instance,
        expected_revision=selected["revision"],
    )
    try:
        for event in stream:
            meta = {
                "transport": "workspace-application-stream",
                "run": event.get("runId"),
                "dispatch": event.get("dispatchId"),
            }
            if (
                event.get("kind") == "private_interaction"
                and event.get("status") == "waiting_private"
            ):
                revision = event["cardRevision"]
                try:
                    url = app.private_card_url(account, event["dispatchId"], expected_revision=revision)
                except KeyError:
                    if case.get("id") != "fill":
                        raise
                    url = completed_workspace_card(fixture, app, account, instance, key, event)
                    if not url:
                        raise
                    meta.update(cardSource="workspace-task", _card_urls=[url])
                return (
                    "",
                    trusted_card(url, fixture.service.trusted_card_base_url),
                    meta,
                )
            if event.get("type") == "chat" and event.get("state") in (
                "final",
                "error",
                "aborted",
            ):
                if case.get("id") == "fill" and event["state"] == "final":
                    url = completed_workspace_card(fixture, app, account, instance, key, event)
                    if url:
                        return "", True, {**meta, "terminalState": "final", "cardSource": "workspace-task",
                                          "_card_urls": [url]}
                return (
                    event.get("text", ""),
                    False,
                    {**meta, "terminalState": event["state"]},
                )
        raise RuntimeError("Workspace stream closed without a final answer or card")
    finally:
        stream.close()


@contextmanager
def telegram_conversation(fixture, gateway, binding, timeout):
    from tests.support import nanobot_telegram_loopback as bot
    from tests.support.channel_idle import close
    from tests.support.skill_three_host_telegram import telegram_card_urls

    bot_id = int(binding["endpoint_key"].split(":")[1])
    sender_id = 501
    recipient = lambda sender: binding["user_subject"] if sender == sender_id else None
    creator = partial(bot.TelegramPilot, sender_subject=recipient)
    with (
        TemporaryDirectory(prefix="skill-telegram-") as tmp,
        patch.object(bot, "BOT", bot_id),
        patch.object(bot, "TelegramPilot", creator),
        bot.fixture(
            Path(tmp), actual_gateway=gateway, actual_bindings={str(sender_id): binding}
        ) as (state, _, create),
    ):
        pilot = create()
        try:
            pilot.verify()
            sequence = 0

            def send(case):
                nonlocal sequence
                sequence += 1
                message_id = 8 + sequence
                state["updates"] = [
                    bot.update(sequence, sender_id, message_id, text=case["prompt"])
                ]
                end = time.monotonic() + timeout
                while time.monotonic() < end:
                    pilot.poll_once()
                    message = pilot.db.execute(
                        "SELECT run_id, state, receipt FROM messages WHERE chat=? AND message=?",
                        (sender_id, message_id),
                    ).fetchone()
                    sent = [
                        item
                        for item in state["deliveries"]
                        if item.get("chat_id") == sender_id
                        and (item.get("reply_parameters") or {}).get("message_id")
                        == message_id
                    ]
                    cards = [
                        item
                        for item in sent
                        if any(
                            trusted_card(
                                button.get("url")
                                or (button.get("web_app") or {}).get("url"),
                                fixture.service.trusted_card_base_url,
                            )
                            for row in (item.get("reply_markup") or {}).get(
                                "inline_keyboard", []
                            )
                            for button in row
                        )
                    ]
                    if message and (
                        cards
                        or message["state"] == "delivered"
                        and message["receipt"]
                        and sent
                    ):
                        meta = {
                            "transport": "telegram-pilot-loopback",
                            "_card_urls": telegram_card_urls(sent),
                            "realTelegram": False,
                            "outboundReceipts": len(cards) if cards else 1,
                            "terminalState": message["state"],
                            "run": message["run_id"],
                        }
                        return (
                            "\n".join(m.get("text", "") for m in (cards or sent)),
                            bool(cards),
                            meta,
                        )
                    time.sleep(0.2)
                raise TimeoutError(
                    "Telegram client received no final message or trusted card"
                )

            yield send
        finally:
            close(pilot)


def private_cases(args, case, fixture, app, gateway, bind):
    binding = bind() if args.channel == "telegram" else None

    continuous = getattr(args, "continuous", False)
    transport = (telegram_conversation(fixture, gateway, binding, args.timeout)
                 if binding else nullcontext(lambda q: workspace_turn(fixture, app, q, gateway.instance_id)))
    with scenario(fixture.service, fixture.account["user_subject"], expanded=args.suite == "expanded",
                  continuous=continuous) as observer, transport as send:
        for question in (args.pending if continuous else [case]):
            result = run_question(observer, question, send, app, fixture.account, lambda: effects(fixture))
            store(args, question, result)
    return {"observed": True}


def run_pi(args, case):
    from agentbridge.workspace.nanobot_gateway import PiGatewayClient
    from tests.support import pi_governed_probe as pilot
    from tests.support import pi_workspace_acceptance
    from tests.support.pi_notification_failure import pair_before_run
    from tests.support.pi_sdk_probe import Model, host_fixture

    app_factory = pi_workspace_acceptance.WorkspaceApplication
    clients = {}

    def workspace(*args, **kwargs):
        clients["app"] = app_factory(*args, **kwargs)
        return clients["app"]

    profile = json.loads(args.pi_profile.read_text())
    pins = json.loads(args.pi_pins.read_text())

    # Pass only the supported model configuration. The runtime exclusively owns authorization.
    @contextmanager
    def actual(*a, options, **kw):
        clients["gateway"] = PiGatewayClient(
            url="http://127.0.0.1:" + str(kw["port"]),
            token_file=Path(kw["token_file"]),
            instance_id="pi-office",
            adapter_version=PI_ADAPTER_VERSION,
        )
        with host_fixture(*a, options={**options, "model": profile}, **kw) as running:
            yield running

    class Scenario:
        def model(self, central):
            return Model()

        def check(self, central, post, unused, accounts):
            web = accounts["a"]

            def pair():
                pair_before_run(central, post, web)
                return post("telegram-route", botId="8801", senderId="501").json()[
                    "binding"
                ]

            result = private_cases(
                args, case, central.matrix, clients["app"], clients["gateway"], pair
            )
            assert unused.model_inputs == 0
            return result

    with (
        patch.object(pilot, "host_fixture", actual),
        patch.object(pi_workspace_acceptance, "WorkspaceApplication", workspace),
    ):
        pilot.exercise(
            Path(pins["nodePath"]),
            Path(pins["sdkDir"]),
            args.pi_python,
            "skills",
            scenario=Scenario(),
        )


def run_nano(args, case):
    from tests.support import nanobot_controlled_write_probe as pilot
    from tests.support import nanobot_write_workspace as web
    from tests.support.nanobot_release_entrypoint import worker_argv

    original = web.configure_workspace
    clients = {}

    def workspace(*args):
        bindings, clients["app"] = original(*args)
        return bindings, clients["app"]

    def start(root, python, instance, port, config):
        spec = json.loads(config.read_text())
        spec["modelOAuthTokenFile"] = str(args.nano_oauth.resolve())
        for b in spec["bindings"]:
            b["modelConfigFile"] = str(args.nano_profile.resolve())
        config.write_text(json.dumps(spec))
        return worker_argv(root, python, instance, port, config)

    def check(*, fixture, binding, instance, gateway, model):
        def pair():
            return gateway.resolve_telegram_sender(8001, 501)

        result = private_cases(args, case, fixture, clients["app"], gateway, pair)
        assert not model.results
        return result

    with (
        patch.object(pilot, "worker_argv", start),
        patch.object(web, "configure_workspace", workspace),
    ):
        pilot.run(
            args.nano_python, False, browser=True, exercise=check, skill_scope=True
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", choices=["pi", "nanobot", "openclaw"], required=True)
    parser.add_argument("--telegram-reply-mode", choices=["message_tool", "automatic"], default="message_tool",
                        help="OpenClaw Telegram visibility policy on the isolated Bot API")
    parser.add_argument("--channel", choices=["workspace", "telegram"], required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--continuous", action="store_true",
                        help="Retain the same conversation, catalog and private endpoint in question bank order.")
    parser.add_argument("--suite", choices=["classic", "expanded"], default="classic")
    parser.add_argument(
        "--cases",
        nargs="+",
        choices=[c["id"] for c in EXPANDED],
    )
    parser.add_argument("--timeout", type=int, default=150)
    for flag in [
        "pi-profile",
        "pi-pins",
        "pi-python",
        "nano-python",
        "nano-profile",
        "nano-oauth",
        "openclaw",
        "node",
        "provider-plugin",
        "source-config",
        "source-agent-dir",
    ]:
        parser.add_argument("--" + flag, type=Path)
    parser.add_argument("--model", default="openai/gpt-5.6-luna")
    args = parser.parse_args()
    args.questions = EXPANDED if args.suite == "expanded" else CLASSIC
    if args.continuous:
        args.questions = continuous_questions(args.questions)
    ids = [case["id"] for case in args.questions]
    args.cases = args.cases or ids
    if not set(args.cases).issubset(ids):
        parser.error("Choose --suite expanded to run additional questions")
    os.umask(0o077)
    args.output.mkdir(parents=True, exist_ok=True, mode=0o700)
    args.pending = pending_cases(args)
    if args.host == "openclaw":
        from tests.support.skill_three_host_openclaw import run

        run(args)
        return
    for case in (args.pending[:1] if args.continuous else args.pending):
        try:
            (run_pi if args.host == "pi" else run_nano)(args, case)
        except PROBE_ERRORS as exc:
            if args.continuous:
                raise
            if not (
                args.output / f"{args.host}-{args.channel}-{case['id']}.json"
            ).exists():
                store(
                    args,
                    case,
                    {
                        "case": case["id"],
                        "errorType": type(exc).__name__,
                        "checks": {"finished": False},
                    },
                )
    return


if __name__ == "__main__":
    main()
