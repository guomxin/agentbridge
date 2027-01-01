"""Direct endpoint fixtures with real isolated owner credentials, no networking."""
from agentbridge.core.mcp_identities import McpIdentityTokenStore


def recipient(service, owner, sender, *, label=None, channel="telegram", token_id=None):
    if token_id is None:
        token_id = McpIdentityTokenStore(service.db_path).issue(user_subject=owner,
            expected_principal_ref=owner)["token_id"]
    return service.tasks.ensure_endpoint(
        user_subject=owner, token_id=token_id, agent_host="openclaw", endpoint_key=f"{channel}:default:{sender}",
        client_type=channel, external_subject=sender, account_id="default", label=label,
        conversation_ref=f"agent:main:{channel}:direct:{sender}", capabilities=["direct_status"],
        route={"channel": channel, "to": sender, "accountId": "default"})[0]
