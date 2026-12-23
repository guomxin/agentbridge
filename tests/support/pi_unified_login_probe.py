"""Current Pi private intake, four explicit logins and separate authorised reads.

The OA list is a unified conversation request. The other three reads verify the
central capability boundary after login, not conversation model tool access.
"""

import argparse
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import time

from agentbridge.core import conversations, conversation_login, telegram_notification_delivery as delivery
from agentbridge.core.workspace_oa_login import reconcile
from tests.authorization_fixtures import grant_permissions
from tests.support.pi_governed_probe import exercise
from tests.support.pi_result_view_probe import enable_result_skill
from tests.support.pi_system_read_probe import Systems, SYSTEMS


class Unified(Systems):
    def check(self, central, post, model, accounts):
        service, owner = central.service, central.subjects["a"]
        tg, reads = self.configure(central, post, accounts)
        enable_result_skill(central)
        endpoint = tg["endpoint_id"]
        oa = service._adapters_by_system["oa"]
        synthetic = oa.invoke_capability

        def complete_list(*args, **kwargs):
            result = synthetic(*args, **kwargs)
            result["items"][0].update(affair_id="login-fixture", title="【HR】月度考勤确认单-合成申请人")
            return {**result, "coverage":{"status":"complete"}}

        oa.invoke_capability = complete_list

        def send(mid, text, *, denied=False):
            intake = post("telegram-received-source", binding=tg, messageId=mid,
                          receivedAt=datetime.fromtimestamp(int(time.time()), timezone.utc).isoformat(),
                          conversation=dict(kind="text", inputHash=sha256(text.encode()).hexdigest()))
            result = intake.raise_for_status().json()
            assert result["accepted"] and result["conversation"]["mode"] == ("stop" if denied else "shared")
            if denied:
                assert "私聊已获准" in result["conversation"]["reason"] and not reads
                return
            key = f"tg:8801:501:{mid}"
            request = dict(binding=tg, requestKey=key)
            run = post("accept", **request, requireShared=True, message=text).raise_for_status().json()["runId"]
            for _ in range(300):
                row = post("lookup", **request).raise_for_status().json()
                if row["state"] != "accepted":
                    break
                time.sleep(.1)
            assert row["runId"] == run and row["state"] == "completed" and not model.replies and not model.failures
            assert post("events", binding=accounts["b"], requestKey=key, runId=run).status_code == 403
            receipt = dict(runId=run, answerHash=sha256(row["answer"].encode()).hexdigest(), presentationVersion=2, partCount=1)
            for kind, extra in (("deliver", {}), ("present", dict(messageIds=[mid + 1], complete=True))):
                assert post("telegram-received-source", binding=tg, messageId=mid,
                            conversation=dict(kind=kind, **receipt, **extra)).raise_for_status().json()["allowed"]
            with service.tasks._connect() as db:
                turn = db.execute("""SELECT t.answer,l.task_id FROM conversation_turns t
                    LEFT JOIN conversation_task_turns l ON l.turn=t.id
                    WHERE t.subject=? AND t.endpoint=? AND t.request_key=? AND t.run=? AND t.state='answered'""",
                    (owner, endpoint, key, run)).fetchone()
                assert turn and turn["answer"] == row["answer"]
                return turn["answer"], turn["task_id"]

        send(201, "登录 OA", denied=True)
        with service.tasks._connect() as db:
            account = db.execute("SELECT * FROM workspace_accounts WHERE user_subject=?", (owner,)).fetchone()
            token = conversations.endpoints(db, owner)[endpoint]["credential"]
        conversations.workspace(service.workspace, dict(account), dict(desktop=1, action="template", mode="off",
            endpointIds=[accounts["a"]["endpoint_id"], endpoint]), service=service)
        route = (service, owner, "pi", "pi-office", tg["endpoint_key"], token)
        delivery.activate(*route)
        verified = []
        for n, (system, label) in enumerate(conversation_login.SYSTEMS.items()):
            session = service.sessions.find(user_subject=owner, system_id=system) or service.sessions.get_or_create(
                user_subject=owner, system_id=system, expected_principal_ref=owner)
            sid, principal = session["session_id"], session["expected_principal_ref"]
            service.sessions.mark_expired(sid)
            before = len(reads)
            text, task_id = send(205 + 10*n, "登录" + label)
            assert task_id and "登录" in text and "http" not in text
            task = service.tasks.get_task(task_id, user_subject=owner)
            assert task["status"] == "waiting_user" and task["origin_endpoint_id"] == endpoint
            card, = [x for x in delivery.claim(*route, 10, 30) if x["notificationKind"] == "trusted_interaction"]
            args = dict(subject=owner, host="pi", instance="pi-office", endpoint_key=tg["endpoint_key"],
                        token_id=token, pairing_ref=card["pairingRef"], delivery_id=card["deliveryId"],
                        attempt_count=card["attemptCount"])
            issued = delivery.handle(service, action="issue", **args)
            assert issued["sourceTaskId"] == task_id
            presentation = issued["interaction"]["presentation"]
            assert presentation["url"] and presentation["endpointId"] == endpoint
            assert delivery.handle(service, action="begin", **args)["allowed"]
            record = service.interactions.get(task["current_interaction_id"], user_subject=owner)
            assert record["system_id"] == system and not record["resume_spec"]["workspaceLogin"]["pendingRead"]
            challenge = record["resume_spec"]["challengeId"]
            csrf = service.challenges.issue_csrf(challenge)
            service.challenges.claim(challenge, csrf_token=csrf, csrf_cookie=csrf)
            service.sessions.activate(sid, observed_principal_ref=principal)
            service.session_states.save(sid, {"cookies":[]})
            service.challenges.complete(challenge, result={"observed_principal_ref":principal})
            reconcile(service, None)
            assert service.tasks.get_task(task_id, user_subject=owner)["status"] == "succeeded"
            assert len(reads) == before
            verified.append(system)
            capability = SYSTEMS[system][2]
            if system == "oa":
                answer, query = send(207, "查询我的 OA 待办")
                assert query and query != task_id and "第 1 项" in answer
            else:
                result = service.invoke(user_subject=owner, capability_name=capability, arguments={},
                                        idempotency_key="unified-probe-" + system)
                assert result["status"] == "succeeded" and "synthetic-proof-" + system in str(result["result"])
            assert reads[before:] == [(system, capability)]
        grant_permissions(service.user_grants, owner, [])
        denied, task = send(250, "登录 OA")
        assert not task and "登录" in denied and len(reads) == len(verified)
        assert not central.matrix.matrix["effects"] and not central.matrix.oa.writes and not central.matrix.smartlight.data["writes"]
        return dict(unifiedPrivateLogins=verified, authorisedReads=[name for _, name in reads],
                    messageQueries=["oa"], centralOnlyReads=list(SYSTEMS)[1:], modelCalls=model.replies)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("node", "sdk-dir", "engine-python"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(exercise(args.node, args.sdk_dir, args.engine_python, "unified", scenario=Unified("L3"))))
