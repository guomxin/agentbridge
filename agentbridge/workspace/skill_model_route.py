"""Pin a skill job to its creator's Workspace host before saving its material."""

from agentbridge.core.endpoint_instances import endpoint_instances, instance_key

from .host_instances import LEGACY_INSTANCE_ID
from .telegram_pilot_links import mirror_binding, mirror_pair_proof


def request_evaluation_origin(service, identity, host_context, metadata):
    """Only authenticated host metadata can identify an evaluation's entry point."""
    host = host_context["agentHost"]
    if host not in {"openclaw", "nanobot", "pi"}:
        return None
    source = metadata.get("io.agentbridge/skill-evaluation-origin")
    if source is None and host in {"nanobot", "pi"}:
        # Preserve already deployed Pi clients, while NanoBot sends the same proof.
        source = metadata.get("io.agentbridge/skill-telegram-origin")
    if source is None and host == "openclaw":
        # Preserve headless pre-Workspace consumers, but never guess a current
        # chat author's route from their mutable default or a private token.
        with service.workspace._connect() as db:
            account = db.execute("SELECT 1 FROM workspace_accounts WHERE user_subject=?", (identity["user_subject"],)).fetchone()
            private = db.execute("SELECT 1 FROM client_endpoints WHERE user_subject=? AND token_id=? AND client_type='telegram' AND state='active'",
                                 (identity["user_subject"], identity["token_id"])).fetchone()
        if account is None and private is None:
            return None
    if not isinstance(source, dict):
        raise PermissionError("独立评测缺少原入口，请从当前会话重新发起。")
    source = dict(source)
    channel = source.pop("channel", "telegram")
    if channel not in {"telegram", "workspace"}:
        raise PermissionError("当前入口不支持独立评测。")
    return {"host": host, "channel": channel, "instance": host_context["hostInstanceId"],
            "version": host_context["hostVersion"], "token_id": identity["token_id"], "source": source}


def _telegram_route(workspace, db, account_id, owner, origin):
    host, channel = origin.get("host", "pi"), origin.get("channel", "telegram")
    if host not in {"openclaw", "nanobot", "pi"} or channel not in {"telegram", "workspace"}:
        raise PermissionError("评测入口无效。")
    instance, token_id, source = (
        origin["instance"],
        origin["token_id"],
        origin["source"],
    )
    required = {"endpointKey", "conversationRef"}
    if channel == "telegram" and host != "openclaw":
        required |= {"endpointId", "pairingRef"}
    if not isinstance(source, dict) or set(source) != required:
        raise PermissionError("缺少原评测端点。")
    if any(not isinstance(v, str) or not 0 < len(v) <= 1024 for v in source.values()):
        raise PermissionError("原评测入口标识无效。")
    token = db.execute("""SELECT 1 FROM mcp_identity_tokens WHERE token_id=? AND user_subject=?
        AND state='active' AND julianday(expires_at)>julianday('now')""", (token_id, owner)).fetchone()
    if not token:
        raise PermissionError("原评测身份已失效。")
    scope = endpoint_instances(db, owner)
    target = instance_key(host, instance)
    if account_id is None:
        if host != "openclaw" or channel != "telegram" or target[1] != LEGACY_INSTANCE_ID:
            raise PermissionError("无法核验原技能材料所属账号。")
        # An existing private OpenClaw author need not create a Web account.
        # Its text-only Gateway takes no Web credentials or session history.
        binding = {"instance_id": LEGACY_INSTANCE_ID, "host_type": host, "user_subject": owner}
    else:
        binding = workspace.hosts.resolve(db, account_id, existing=True, instance_id=target[1])
    if binding["host_type"] != host:
        raise PermissionError("原评测宿主不匹配。")
    if channel == "workspace":
        if (binding["endpoint_key"], binding["session_key"]) != (source["endpointKey"], source["conversationRef"]):
            raise PermissionError("评测不属于原工作台会话。")
        return {**binding, "telegram_origin": origin}
    if host == "openclaw":
        from agentbridge.core.actionable_results import _telegram_endpoint
        row = db.execute("""SELECT endpoint_id FROM client_endpoints WHERE user_subject=? AND agent_host=?
            AND endpoint_key=? AND conversation_ref=?""", (owner, host, source["endpointKey"], source["conversationRef"])).fetchone()
        if not row or scope.get(row[0]) != target:
            raise PermissionError("当前私聊不属于该主体或 OpenClaw 实例。")
        endpoint = _telegram_endpoint(db, owner, row[0])
        if endpoint["token_id"] != token_id:
            raise PermissionError("原私聊身份已变更。")
        authority = endpoint["_binding_hash"]
        if origin.get("endpoint_binding", authority) != authority:
            raise PermissionError("原私聊授权已变更。")
        return {**binding, "telegram_origin": {**origin, "endpoint_binding": authority}}
    if scope.get(source["endpointId"]) != target:
        raise PermissionError("当前私聊不属于该主体或宿主实例。")
    web = mirror_binding(db, owner, instance, scope)
    if not web or web["host_type"] != host or web["account_id"] != account_id:
        raise PermissionError("此账号未获配原私聊的网页实例。")
    peer = db.execute(
        """SELECT e.external_subject FROM client_endpoints e JOIN mcp_identity_tokens t ON t.token_id=e.token_id
        WHERE e.endpoint_id=? AND e.user_subject=? AND e.agent_host=? AND e.client_type='telegram'
        AND e.state='active' AND e.endpoint_key=? AND e.conversation_ref=? AND e.token_id=?
        AND t.user_subject=e.user_subject AND t.label=? AND t.state='active' AND julianday(t.expires_at)>julianday('now')""",
        (
            source["endpointId"],
            owner,
            host,
            source["endpointKey"],
            source["conversationRef"],
            token_id,
            f"workspace-{host}:{instance}:{web['credential_ref']}",
        ),
    ).fetchone()
    if not peer or mirror_pair_proof(db, owner, web, peer[0]) != source["pairingRef"]:
        raise PermissionError("原私聊与网页的配对、凭据或授权已变更。")
    return {**binding, "telegram_origin": origin}


def dispatch_selected(authoring, owner, body):
    """A web-only routing envelope. The shared MCP argument schema stays unchanged."""
    from agentbridge.core.skill_actions import parse_skill_action

    if set(body) != {"action", "data", "hostSelection"} or body["action"] not in ("generate", "evaluate"):
        raise ValueError("此操作不能选择模型宿主。")
    args = parse_skill_action(body["action"], body["data"]).arguments
    route = body["hostSelection"]
    if not isinstance(route, dict) or args.get("automatic"):
        raise ValueError("请在当前页面手动生成或评测。")
    method = authoring.workbench._generate if body["action"] == "generate" else authoring.workbench._evaluate
    return method(owner, **args, selection=route)


def snapshot(workspace, db, owner, *, source_dispatch=None, telegram_origin=None, selection=None):
    account = db.execute(
        "SELECT account_id FROM workspace_accounts WHERE user_subject=?", (owner,)
    ).fetchone()
    if selection is not None:
        if (not account or source_dispatch or telegram_origin is not None or not isinstance(selection, dict)
                or set(selection) != {"instanceId", "expectedRevision"}
                or type(selection["expectedRevision"]) is not int
                or not isinstance(selection["instanceId"], str) or not selection["instanceId"]):
            raise ValueError("请确认当前页面的工作台宿主。")
        return workspace.hosts.resolve(db, account[0], instance_id=selection["instanceId"],
                                       expected_revision=selection["expectedRevision"], allow_selected=True)
    if account is None:
        if telegram_origin is not None:
            return _telegram_route(workspace, db, None, owner, telegram_origin)
        if source_dispatch or telegram_origin is not None:
            raise PermissionError("无法核验原技能材料所属账号。")
        # Existing non-Workspace authors use the original tool-free gateway.
        return None
    if telegram_origin is not None:
        return _telegram_route(workspace, db, account[0], owner, telegram_origin)
    if source_dispatch:
        original = db.execute(
            "SELECT * FROM agent_host_dispatches WHERE dispatch_id=? AND account_id=? AND user_subject=?",
            (source_dispatch, account[0], owner),
        ).fetchone()
        if not original:
            raise PermissionError("无法核验原技能材料的宿主。")
        # The queue owns a write transaction. Its originating dispatch is already
        # committed and cannot be rebound while this original-task check runs.
        return workspace.dispatch_binding(dict(original))
    return workspace.hosts.resolve(db, account[0])


def checked_binding(workspace, owner, recorded):
    if recorded is not None and (
        not isinstance(recorded, dict)
        or recorded.get("user_subject") != owner
        or not recorded.get("instance_id")
    ):
        raise PermissionError("后台任务的宿主身份不匹配。")
    with workspace._connect() as db:
        db.execute("BEGIN")
        account = db.execute(
            "SELECT account_id FROM workspace_accounts WHERE user_subject=?", (owner,)
        ).fetchone()
        if account is None and recorded is None:
            return None
        if account is None and recorded and "telegram_origin" in recorded:
            current = _telegram_route(workspace, db, None, owner, recorded["telegram_origin"])
        elif account is None:
            raise PermissionError("后台任务的原工作台账号不可用。")
        elif recorded and "telegram_origin" in recorded:
            current = _telegram_route(
                workspace, db, account[0], owner, recorded["telegram_origin"]
            )
        else:
            current = workspace.hosts.resolve(
                db,
                account[0],
                existing=True,
                instance_id=recorded["instance_id"] if recorded else LEGACY_INSTANCE_ID,
            )
    if recorded is not None and current != recorded:
        raise PermissionError("后台任务的原宿主绑定已变更。")
    current.pop("telegram_origin", None)
    return current
