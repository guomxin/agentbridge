from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
from typing import Any, Callable, Iterator, Mapping
from uuid import uuid4
from agentbridge.core.store_transactions import store_transaction


HOST_CONTRACT_SCHEMA = "agentbridge.host.v1"
HOST_CONTEXT_META_KEY = "io.agentbridge/host-context"
LEGACY_HOST_CONTEXT_META_KEY = "io.agentbridge/host"
HOST_PROFILE_META_KEY = "io.agentbridge/host-profile"
TASK_CONTEXT_META_KEY = "io.agentbridge/task"
LAST_SEEN_TOUCH_INTERVAL_SECONDS = 60

HOST_LEVELS = ("L1", "L2", "L3")
HOST_CAPABILITIES = (
    "mcpApps",
    "privateResultMeta",
    "interactionPollResume",
    "taskTimeline",
    "proactiveDelivery",
    "artifactDelivery",
    "restartRecovery",
    "coordinatorLease",
    "batchTaskTimeline",
    "runtimeSignals",
    "boundedTransportRecovery",
)
LEVEL_REQUIREMENTS = {
    "L1": frozenset(),
    "L2": frozenset({"privateResultMeta", "interactionPollResume"}),
    "L3": frozenset(
        {
            "privateResultMeta",
            "interactionPollResume",
            "taskTimeline",
            "proactiveDelivery",
            "artifactDelivery",
            "restartRecovery",
            "coordinatorLease",
            "batchTaskTimeline",
            "runtimeSignals",
            "boundedTransportRecovery",
        }
    ),
}


class HostContractError(ValueError):
    code = "HOST_CONTRACT_INVALID"


class HostRegistrationRequired(PermissionError):
    code = "HOST_REGISTRATION_REQUIRED"


class HostLeaseConflict(PermissionError):
    code = "HOST_COORDINATOR_LEASE_CONFLICT"


def _check_pi_deployment(connection, instance, implementation):
    if connection.execute("SELECT 1 FROM sqlite_master WHERE name='workspace_host_instances' AND type='table'").fetchone():
        assigned = connection.execute("SELECT host_type FROM workspace_host_instances WHERE instance_id=?", (instance,)).fetchone()
        if assigned and "pi" in (assigned[0], implementation) and assigned[0] != implementation:
            raise HostRegistrationRequired("Host implementation differs from the assigned Pi deployment")


def host_transport_recovery_strategy(call_class: str) -> str:
    """Public host policy; it does not grant permission to retry a business call.

    Hosts still apply their own classification, idempotency and transport budget.
    Unknown classes share the conservative commit/resume policy.
    """
    if call_class == "read":
        return "bounded_retry"
    if call_class == "prepare":
        return "bounded_retry_with_stable_idempotency_key"
    return "query_operation_then_stop_if_unknown"


def normalize_host_profile(value: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise HostContractError("host capability profile must be an object")
    allowed = {
        "schema",
        "hostInstanceId",
        "implementation",
        "levels",
        "capabilities",
        "endpointTypes",
    }
    unknown = set(value) - allowed
    if unknown:
        raise HostContractError(
            f"host capability profile contains unsupported fields: {sorted(unknown)}"
        )
    if value.get("schema") != HOST_CONTRACT_SCHEMA:
        raise HostContractError("host capability profile schema is invalid")
    host_instance_id = _required_text(
        value.get("hostInstanceId"), "hostInstanceId", 160
    )
    implementation = value.get("implementation")
    if not isinstance(implementation, Mapping):
        raise HostContractError("host implementation is required")
    if set(implementation) - {"name", "version"}:
        raise HostContractError("host implementation contains unsupported fields")
    implementation_name = _required_text(
        implementation.get("name"), "implementation.name", 80
    )
    implementation_version = _required_text(
        implementation.get("version"), "implementation.version", 80
    )

    raw_levels = value.get("levels")
    if not isinstance(raw_levels, list) or not raw_levels:
        raise HostContractError("host levels are required")
    levels: list[str] = []
    for item in raw_levels:
        level = str(item or "").strip().upper()
        if level not in HOST_LEVELS:
            raise HostContractError(f"unsupported host level: {level or item}")
        if level not in levels:
            levels.append(level)
    if "L1" not in levels:
        raise HostContractError("every host must declare L1")
    highest = max(HOST_LEVELS.index(level) for level in levels)
    expected = list(HOST_LEVELS[: highest + 1])
    if sorted(levels, key=HOST_LEVELS.index) != expected:
        raise HostContractError("host levels must be contiguous from L1")

    raw_capabilities = value.get("capabilities")
    if not isinstance(raw_capabilities, Mapping):
        raise HostContractError("host capabilities are required")
    unknown_capabilities = set(raw_capabilities) - set(HOST_CAPABILITIES)
    if unknown_capabilities:
        raise HostContractError(
            "host profile contains unsupported capabilities: "
            f"{sorted(unknown_capabilities)}"
        )
    capabilities = {
        name: _required_bool(raw_capabilities.get(name), f"capabilities.{name}")
        for name in HOST_CAPABILITIES
    }
    missing = sorted(
        name
        for name in LEVEL_REQUIREMENTS[expected[-1]]
        if capabilities.get(name) is not True
    )
    if missing:
        raise HostContractError(
            f"declared {expected[-1]} host is missing capabilities: {missing}"
        )

    raw_endpoint_types = value.get("endpointTypes")
    if not isinstance(raw_endpoint_types, list) or not raw_endpoint_types:
        raise HostContractError("host endpointTypes are required")
    endpoint_types: list[str] = []
    for item in raw_endpoint_types:
        endpoint_type = _required_text(item, "endpointType", 80)
        if endpoint_type not in endpoint_types:
            endpoint_types.append(endpoint_type)

    return {
        "schema": HOST_CONTRACT_SCHEMA,
        "hostInstanceId": host_instance_id,
        "implementation": {
            "name": implementation_name,
            "version": implementation_version,
        },
        "levels": expected,
        "capabilities": capabilities,
        "endpointTypes": endpoint_types,
    }


def normalize_host_runtime_context(value: Mapping[str, Any]) -> dict[str, str]:
    if not isinstance(value, Mapping):
        raise HostContractError("host runtime context must be an object")
    if value.get("version") != "1":
        raise HostContractError("host runtime context version is invalid")
    return {
        "version": "1",
        "agentHost": _required_text(value.get("agentHost"), "agentHost", 80),
        "hostInstanceId": _required_text(
            value.get("hostInstanceId"), "hostInstanceId", 160
        ),
        "hostVersion": _required_text(
            value.get("hostVersion"), "hostVersion", 80
        ),
    }


def normalize_host_call_context(value: Mapping[str, Any] | None) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise HostContractError("host call context must be an object")
    allowed = {
        "taskId",
        "hostRunId",
        "toolCallId",
        "endpointId",
        "conversationRef",
        "clientMessageRef",
        "coordinatorLeaseVersion",
    }
    unknown = set(value) - allowed
    if unknown:
        raise HostContractError(
            f"host call context contains unsupported fields: {sorted(unknown)}"
        )
    limits = {
        "taskId": 128,
        "hostRunId": 256,
        "toolCallId": 256,
        "endpointId": 128,
        "conversationRef": 1024,
        "clientMessageRef": 256,
        "coordinatorLeaseVersion": 32,
    }
    normalized: dict[str, str] = {}
    for name, maximum in limits.items():
        if value.get(name) is not None:
            normalized[name] = _required_text(value.get(name), name, maximum)
    return normalized


def highest_accepted_level(profile: Mapping[str, Any], approved_level: str) -> str:
    normalized = normalize_host_profile(profile)
    approved = str(approved_level or "L1").upper()
    if approved not in HOST_LEVELS:
        approved = "L1"
    declared_index = max(HOST_LEVELS.index(level) for level in normalized["levels"])
    approved_index = HOST_LEVELS.index(approved)
    accepted_index = min(declared_index, approved_index)
    while accepted_index > 0:
        level = HOST_LEVELS[accepted_index]
        if all(
            normalized["capabilities"].get(name) is True
            for name in LEVEL_REQUIREMENTS[level]
        ):
            break
        accepted_index -= 1
    return HOST_LEVELS[accepted_index]


class HostContractStore:
    """Persistent host compatibility, registration, runtime, and lease ledger."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        clock: Callable[[], datetime] | None = None,
        last_seen_touch_interval_seconds: int = LAST_SEEN_TOUCH_INTERVAL_SECONDS,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self.last_seen_touch_interval_seconds = max(int(last_seen_touch_interval_seconds), 0)
        self._initialize()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        from agentbridge.core.sqlite_pool import sqlite_connection

        with sqlite_connection(self.db_path, timeout=30, foreign_keys=True) as connection:
            yield connection

    def _initialize(self) -> None:
        with self._connect() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS agent_host_compatibility (
                    implementation_name TEXT NOT NULL,
                    implementation_version TEXT NOT NULL,
                    accepted_level TEXT NOT NULL,
                    evidence_digest TEXT NOT NULL,
                    approved_by TEXT NOT NULL,
                    approved_at TEXT NOT NULL,
                    PRIMARY KEY (implementation_name, implementation_version)
                );

                CREATE TABLE IF NOT EXISTS agent_host_registrations (
                    registration_id TEXT PRIMARY KEY,
                    user_subject TEXT NOT NULL,
                    token_id TEXT NOT NULL,
                    host_instance_id TEXT NOT NULL,
                    agent_host TEXT NOT NULL,
                    host_version TEXT NOT NULL,
                    declared_profile_json TEXT NOT NULL,
                    accepted_level TEXT NOT NULL,
                    compatibility_status TEXT NOT NULL,
                    registered_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    UNIQUE (user_subject, host_instance_id)
                );

                CREATE INDEX IF NOT EXISTS agent_host_registrations_subject
                ON agent_host_registrations (user_subject, accepted_level, last_seen_at);

                CREATE TABLE IF NOT EXISTS agent_host_runtime_snapshots (
                    snapshot_id TEXT PRIMARY KEY,
                    user_subject TEXT NOT NULL,
                    host_instance_id TEXT NOT NULL,
                    host_type TEXT NOT NULL,
                    host_version TEXT NOT NULL,
                    status TEXT NOT NULL,
                    snapshot_json TEXT NOT NULL,
                    observed_at TEXT NOT NULL,
                    recorded_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS agent_host_runtime_snapshots_host
                ON agent_host_runtime_snapshots (
                    user_subject, host_instance_id, observed_at
                );

                CREATE TABLE IF NOT EXISTS agent_task_coordinator_leases (
                    task_id TEXT PRIMARY KEY,
                    user_subject TEXT NOT NULL,
                    host_instance_id TEXT NOT NULL,
                    agent_host TEXT NOT NULL,
                    lease_id TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    state TEXT NOT NULL,
                    acquired_at TEXT NOT NULL,
                    renewed_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    released_at TEXT
                );

                CREATE INDEX IF NOT EXISTS agent_task_coordinator_leases_owner
                ON agent_task_coordinator_leases (
                    user_subject, host_instance_id, state, expires_at
                );
                """
            )
            self._bootstrap_compatibility(connection)

    BUILTIN_COMPATIBILITY = (
            ("pi", "0.1.0", "L3", "sha256:3221655a79a9254a93e2735121780fb019ecd659bb05e1f639dd1c3020de7a9b"),
            ("pi", "0.1.1", "L3", "sha256:8c88d47782d3284755f7155b54b4474852d36691ad57acefe9bd1b5e597d3224"),
            ("pi", "0.1.2", "L3", "sha256:b25a4b3481c3eecde28380b1b7af26830415c43d754b7c9d93b1e23979ae095c"),
            ("pi", "0.1.3", "L3", "sha256:11bb55eb6357f30b6cc78977677bc727232d708c7606f9bc15ec243fb52d82f6"),
            ("pi", "0.1.4", "L3", "sha256:a9c4775f0f2d23052b831c18c66bf8de633b61583576df32029c3b81a59baeb5"),
            ("pi", "0.1.5", "L3", "sha256:b83707ad1dfe04f636d79bfa6ac43348c84e6d805e9c68b1f090b4093635d2e9"),
            ("pi", "0.1.6", "L3", "sha256:cb2c90bb19fcd1e85f707feed99f6ce6a4737250988c2a3e64bc68e43557b28d"),
            ("pi", "0.1.7", "L3", "sha256:7ce89797fea1904dd53e9e8c40d57686b4fe2fa1d23eeefb21b4e65de3039a48"),
            ("pi", "0.1.8", "L3", "sha256:9424fb322b69f67fda40eec125150d70095af3d7b7439e2ffef187551a44ac35"),
            ("pi", "0.1.9", "L3", "sha256:53ab4e3e393c2609539cb803a0267fb7b651c90cd646b05512be9bd2c2691814"),
            ("pi", "0.1.10", "L3", "sha256:8c1e3c5fc00eb5a60414733380ed51c4df29d519087dae3f11c923d598364019"),
            ("pi", "0.1.11", "L3", "sha256:bdd1592847a4d8c7bf404b269433ea647a7479141f0de1cb9278eed009499112"),
            ("pi", "0.1.12", "L3", "sha256:3c1372d573da378f7617a83f9138943827b3ee52e427ab50918553129dd68ea4"),
            ("pi", "0.1.13", "L3", "sha256:84e4d15b033f7563dfbf4e8cc963a98af9a42ec9a7783ee7b5dd95531b68928a"),
            ("pi", "0.1.14", "L3", "sha256:ca2e0bfa3a52cb37586595ac60cbe1937203e72c488efbf94cf35578da95a862"),
            ("pi", "0.1.15", "L3", "sha256:0c1444a3f6619ce39871b5339f00da5673cef323c153217b45221d5e29fcb77a"),
            ("pi", "0.1.16", "L3", "sha256:e80d05353b087f79e7579ab85a21d9b37dca843b54e0e174a80942ce293058a0"),
            ("nanobot", "0.2.0", "L2", "nanobot-private-credential-poll-resume-v1"),
            ("nanobot", "0.3.0", "L3", "sha256:9046f611fd05c7a8ebafb4a3af979c77cdf12019d1309ca2be0c0e6b6d8beb34"),
            ("nanobot", "0.3.1", "L3", "sha256:561700f14fccd1b8e8d13f61919a83bf8094ef91a3a2592f4b760d99678c20aa"),
            ("nanobot", "0.3.2", "L3", "sha256:d09e6f356685f3aad7916be90190d4cb4ca8581f2bd32c48966ebda852e00a89"),
            ("nanobot", "0.3.3", "L3", "sha256:be12c960b039dfbc0fa98cc414b98a2962b415827b993cf03ab8563571c06a20"),
            ("nanobot", "0.3.4", "L3", "sha256:d42993e153b1d85fe89711f9f4a7e380f2b868a7267f428032581237f5811b3d"),
            ("nanobot", "0.3.5", "L3", "sha256:660005673630c82d9a3adcb82b4432b7b847508c5bec2957c5e5b7dfa153dc27"),
            ("nanobot", "0.3.6", "L3", "sha256:832ff7a11aea436d87519b3a7189a6303acce9195136a383bf18c0ac100731b5"),
            ("nanobot", "0.3.7", "L3", "sha256:f9e29ff541ec0f0d61dd3e84ddb53daac2ad25c856c72602e77b6cc873388ce9"),
            ("nanobot", "0.3.8", "L3", "sha256:4250dc6f8bef5ede6189e56785306d7acf933ac396024737c60e53de2d70f021"),
            ("nanobot", "0.3.9", "L3", "sha256:6285300f2f8b6a450d1991a8bffe74e7acd70ade80e57e751e1f2328c8931235"),
            ("openclaw", "0.4.71", "L3", "shared-contract-h01-h29-task-plan-v1"),
            (
                "openclaw",
                "0.4.72",
                "L3",
                "shared-contract-h01-h29-task-plan-terminal-v1",
            ),
            (
                "openclaw",
                "0.4.73",
                "L3",
                "shared-contract-h01-h29-task-plan-v2",
            ),
            (
                "openclaw",
                "0.4.74",
                "L3",
                "shared-contract-h01-h29-task-plan-repair-v1",
            ),
            (
                "openclaw",
                "0.4.75",
                "L3",
                "shared-contract-h01-h29-task-plan-guidance-v1",
            ),
            (
                "openclaw",
                "0.4.76",
                "L3",
                "shared-contract-h01-h29-task-plan-partial-preview-v1",
            ),
            (
                "openclaw",
                "0.4.77",
                "L3",
                "shared-contract-h01-h29-task-plan-query-contract-v1",
            ),
            (
                "openclaw",
                "0.4.78",
                "L3",
                "shared-contract-h01-h29-task-plan-workspace-repair-v1",
            ),
            (
                "openclaw",
                "0.4.79",
                "L3",
                "shared-contract-h01-h29-persistent-login-read-resume-v1",
            ),
            (
                "openclaw",
                "0.4.80",
                "L3",
                "shared-contract-h01-h29-native-card-origin-recovery-v1",
            ),
            (
                "openclaw",
                "0.4.81",
                "L3",
                "shared-contract-h01-h29-oa-meeting-room-read-v1",
            ),
            (
                "openclaw",
                "0.4.82",
                "L3",
                "shared-contract-h01-h29-oa-meeting-room-application-v1",
            ),
            (
                "openclaw",
                "0.4.83",
                "L3",
                "shared-contract-h01-h29-oa-meeting-room-owner-cancel-verification-v1",
            ),
            (
                "openclaw",
                "0.4.84",
                "L3",
                "shared-contract-h01-h29-oa-meeting-intent-routing-guard-v1",
            ),
            (
                "openclaw",
                "0.4.85",
                "L3",
                "shared-contract-h01-h29-governed-write-task-boundary-v1",
            ),
            (
                "openclaw",
                "0.4.86",
                "L3",
                "shared-contract-h01-h29-generic-pending-batch-v1",
            ),
            (
                "openclaw",
                "0.4.87",
                "L3",
                "shared-contract-h01-h29-composed-task-preflight-cancel-v1",
            ),
            ("reference-host", "0.1.0", "L3", "shared-contract-h01-h25"),
            (
                "openclaw", "0.4.88", "L3",
                "shared-contract-h01-h29-current-turn-continuation-v1",
            ),
            (
                "openclaw", "0.4.89", "L3",
                "shared-contract-h01-h29-shared-planning-policy-v1",
            ),
            (
                "openclaw", "0.4.90", "L3",
                "shared-contract-h01-h29-cancel-target-verification-v1",
            ),
            (
                "openclaw", "0.4.91", "L3",
                "shared-contract-h01-h29-work-handover-approval-v1",
            ),
            (
                "openclaw", "0.4.92", "L3",
                "shared-contract-h01-h29-independent-database-v1",
            ),
            (
                "openclaw", "0.4.93", "L3",
                "shared-contract-h01-h29-database-content-v1",
            ),
            (
                "openclaw", "0.4.94", "L3",
                "shared-contract-h01-h29-multisource-database-v1",
            ),
            (
                "openclaw", "0.4.95", "L3",
                "shared-contract-h01-h29-atomic-read-task-isolation-v1",
            ),
            (
                "openclaw", "0.4.96", "L3",
                "shared-contract-h01-h29-native-login-read-continuation-v1",
            ),
            (
                "openclaw", "0.4.100", "L3",
                "shared-contract-h01-h29-modular-read-continuation-v1",
            ),
            (
                "openclaw", "0.4.101", "L3",
                "shared-contract-h01-h29-business-skills-v1",
            ),
            (
                "openclaw", "0.4.102", "L3",
                "shared-contract-h01-h29-skill-workspace-turn-v1",
            ),
            (
                "openclaw", "0.4.103", "L3",
                "shared-contract-h01-h29-skill-bundle-selection-v1",
            ),
            (
                "openclaw", "0.4.104", "L3",
                "shared-contract-h01-h29-skill-selection-explanation-v1",
            ),
            (
                "openclaw", "0.4.105", "L3",
                "shared-contract-h01-h29-wechat-delivery-recovery-v1",
            ),
            (
                "openclaw", "0.4.106", "L3",
                "shared-contract-h01-h29-wechat-platform-receipt-deduplication-v1",
            ),
            (
                "openclaw", "0.4.107", "L3",
                "shared-contract-h01-h29-skill-authoring-sample-isolation-v1",
            ),
            (
                "openclaw", "0.4.108", "L3",
                "shared-contract-h01-h29-skill-authoring-private-metadata-v1",
            ),
            (
                "openclaw", "0.4.109", "L3",
                "shared-contract-h01-h29-skill-quality-durable-workbench-v1",
            ),
            (
                "openclaw", "0.4.112", "L3",
                "shared-contract-h01-h29-host-recovery-decisions-v1",
            ),
            (
                "openclaw", "0.4.113", "L3",
                "shared-contract-h01-h29-skill-candidate-ranking-v1",
            ),
            (
                "openclaw", "0.4.114", "L3",
                "shared-contract-h01-h29-workspace-bound-skill-trial-v1",
            ),
            (
                "openclaw", "0.4.115", "L3",
                "shared-contract-h01-h29-latency-wake-and-exact-preparation-v1",
            ),
            (
                "openclaw", "0.4.116", "L3",
                "shared-contract-h01-h29-quarterly-performance-inform-v1",
            ),
            (
                "openclaw", "0.4.117", "L3",
                "shared-contract-h01-h29-telegram-bound-result-selection-v1",
            ),
            (
                "openclaw", "0.4.118", "L3",
                "shared-contract-h01-h29-telegram-default-route-command-recovery-v1",
            ),
            (
                "openclaw", "0.4.119", "L3",
                "shared-contract-h01-h29-intellectual-property-reward-inform-v1",
            ),
            (
                "openclaw", "0.4.120", "L3",
                "shared-contract-h01-h29-current-meeting-reply-v1",
            ),
            (
                "openclaw", "0.4.121", "L3",
                "shared-contract-h01-h29-business-settlement-approval-v1",
            ),
            (
                "openclaw", "0.4.122", "L3",
                "shared-contract-h01-h29-endpoint-owned-closed-oa-query-v1",
            ),
            (
                "openclaw", "0.4.123", "L3",
                "shared-contract-h01-h29-skill-sample-native-guard-v1",
            ),
            (
                "openclaw", "0.4.124", "L3",
                "shared-contract-h01-h29-skill-execution-contract-v1",
            ),
            (
                "openclaw", "0.4.125", "L3",
                "shared-contract-h01-h29-log-week-comparison-source-selection-v1",
            ),
            (
                "openclaw", "0.4.128", "L3",
                "shared-contract-h01-h29-skill-submission-report-v1",
            ),
            (
                "openclaw", "0.4.129", "L3",
                "shared-contract-h01-h29-skill-package-name-v1",
            ),
            (
                "openclaw", "0.4.131", "L3",
                "shared-contract-h01-h29-sync-host-timings-v1",
            ),
            (
                "openclaw", "0.4.132", "L3",
                "shared-contract-h01-h29-history-selection-v1",
            ),
            (
                "openclaw", "0.4.133", "L3",
                "shared-contract-h01-h29-instance-notification-routing-v1",
            ),
            ("openclaw", "0.4.134", "L3", "sha256:2900d9eb0c5cce44f6a0863d546146c47b75577e8f1dd32efcaac8db8c9a9f08"),
            ("openclaw", "0.4.135", "L3", "sha256:5629655b40443a2c58e427cd42ec1ff72c90edb36056e84e0431926a35970bd4"),
            ("openclaw", "0.4.136", "L3", "sha256:721ae22f6acc4f04c3574571b732ce210bc628969c004306011b0b368fcda753"),
            ("openclaw", "0.4.137", "L3", "sha256:43dc970f0234b2c31a2363d2b2f8ca97956592669061d0e25218c4c23cc17d70"),
            ("openclaw", "0.4.138", "L3", "sha256:13edd08b7ba17e02d443c06177d4f5c9f81faf2b5eca857d28cd34e03b88495a"),
            ("openclaw", "0.4.139", "L3", "sha256:6fa94dda91eca0c9586db1c5cc0a542aa5802fc029f6ffbebd208e243e31b3e2"),
            ("openclaw", "0.4.140", "L3", "sha256:ab2397e4c51cc11a94f4838137b8976ae1c1dfe81c82ea3ecbeaa2ae7cb9b20e"),
            ("openclaw", "0.4.141", "L3", "sha256:62aee2d792770000fe0fcde78a9902ccf531aed7140d2dbbf882bc5492800b78"),
            ("openclaw", "0.4.142", "L3", "sha256:b33276d7e45e9fe2ae7fd26139cad1849e610c306e259d4a43971b68cf1834f0"),
            ("openclaw", "0.4.143", "L3", "sha256:f268d507d659867d77ba7c3939a8c9493f15cbaffec3cbe1efb4d2ac246435bf"),
            ("openclaw", "0.4.144", "L3", "sha256:7147b3b5a9658f32cb4c94ce7225b414ce01babb739d1f2231d8125f0fff6424"),
            ("openclaw", "0.4.145", "L3", "sha256:8d5f39baca54efe9376515d56d7377737c5f5f4c94dcc63315e51db583583f0c"),
            ("openclaw", "0.4.146", "L3", "sha256:37669431b7ebdaa5543a37179445d01b31ddacbdf0a62ba4bc29831611e6adb1"),
            ("openclaw", "0.4.147", "L3", "sha256:b2df7eb422c25594c9c506833a9a5b2e8220a9dcca9f8083def19940f5815f90"),
            ("openclaw", "0.4.148", "L3", "sha256:97eb4a63160e8e8c0d9f4ef2af932c1ae231804f52c956fe62d92053f8687dcf"),
            ("openclaw", "0.4.149", "L3", "sha256:ea5d27ffc5efa0e49a39d596cc4b441bf73be180c098ec99c61ea5ad92daabfd"),
            ("openclaw", "0.4.150", "L3", "sha256:9baf6c80816347de8c778cbeab8d829e7b91ea0440323a18a281f35bd94a0007"),
            ("openclaw", "0.4.151", "L3", "sha256:a7b28803de5f958961d1d006af234411e23c4efdcab6f6fbaacc295f90f947bc"),
            ("openclaw", "0.4.152", "L3", "sha256:870d570b0418ce9728485631e42eadaf366c7afbc88d867ff1649e3ed0f9a7df"),
            ("openclaw", "0.4.153", "L3", "sha256:f098c9548f0f7ca134ef6dd64d7b9a837aff479e24113cacb1f44355bc3d58ff"),
            ("openclaw", "0.4.154", "L3", "sha256:cb7689ede2286149531f82b1c7dc71fbd2fe5bf9297b14dd4756d63580bbcad0"),
            ("openclaw", "0.4.155", "L3", "sha256:9b2827c954e0224dd0651284bf903877815a4a74334e5e3727862e40259a7252"),
            ("openclaw", "0.4.156", "L3", "sha256:41a92969e2ff65803ced420080dd773ae5c917629f2312ef88287085c6913efe"),
            ("openclaw", "0.4.157", "L3", "sha256:6ba857d57e519ac61ab8347bfdb3672b9b0582e1d15d34b3b9b1d858f66fdb06"),
            ("openclaw", "0.4.158", "L3", "sha256:4e0cc46d180768c49fe483bd576bb9d1e98b8effbe9e5ed36e49075b5df47438"),
            ("openclaw", "0.4.159", "L3", "sha256:4e0cc46d180768c49fe483bd576bb9d1e98b8effbe9e5ed36e49075b5df47438"),
            ("openclaw", "0.4.160", "L3", "sha256:4e0cc46d180768c49fe483bd576bb9d1e98b8effbe9e5ed36e49075b5df47438"),
            ("openclaw", "0.4.161", "L3", "sha256:4e0cc46d180768c49fe483bd576bb9d1e98b8effbe9e5ed36e49075b5df47438"),
    )

    @classmethod
    def _bootstrap_compatibility(cls, connection: sqlite3.Connection) -> None:
        now = _utc_now()
        for name, version, level, evidence in cls.BUILTIN_COMPATIBILITY:
            connection.execute(
                """
                INSERT OR IGNORE INTO agent_host_compatibility (
                    implementation_name, implementation_version, accepted_level,
                    evidence_digest, approved_by, approved_at
                ) VALUES (?, ?, ?, ?, 'project_release', ?)
                """,
                (name, version, level, evidence, now),
            )

    def approve_compatibility(
        self,
        *,
        implementation_name: str,
        implementation_version: str,
        accepted_level: str,
        evidence_digest: str,
        approved_by: str = "native-publish",
        overwrite: bool = False,
    ) -> None:
        name = _required_text(implementation_name, "implementation_name", 80)
        version = _required_text(implementation_version, "implementation_version", 80)
        level = str(accepted_level or "").strip().upper()
        if level not in HOST_LEVELS:
            raise HostContractError(f"accepted_level is invalid: {accepted_level}")
        digest = _required_text(evidence_digest, "evidence_digest", 256)
        approver = _required_text(approved_by, "approved_by", 80)
        now = _utc_now()
        statement = (
            """
            INSERT OR REPLACE INTO agent_host_compatibility (
                implementation_name, implementation_version, accepted_level,
                evidence_digest, approved_by, approved_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """
            if overwrite
            else """
            INSERT OR IGNORE INTO agent_host_compatibility (
                implementation_name, implementation_version, accepted_level,
                evidence_digest, approved_by, approved_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """
        )
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(statement, (name, version, level, digest, approver, now))

    def negotiate(
        self,
        *,
        user_subject: str,
        token_id: str,
        profile: Mapping[str, Any],
    ) -> dict[str, Any]:
        result, _ = self.negotiate_with_change(
            user_subject=user_subject,
            token_id=token_id,
            profile=profile,
        )
        return result

    def negotiate_with_change(
        self,
        *,
        user_subject: str,
        token_id: str,
        profile: Mapping[str, Any],
        maximum_level: str = "L3",
    ) -> tuple[dict[str, Any], bool]:
        if maximum_level not in HOST_LEVELS:
            raise HostContractError("Unknown deployment level")
        normalized = normalize_host_profile(profile)
        implementation = normalized["implementation"]
        declared_json = _canonical_json(normalized)
        now_dt = self._clock().astimezone(timezone.utc)
        now = now_dt.isoformat()
        changed = True
        with self._connect() as connection:
            compatibility = connection.execute(
                """
                SELECT * FROM agent_host_compatibility
                WHERE implementation_name = ? AND implementation_version = ?
                """,
                (implementation["name"], implementation["version"]),
            ).fetchone()
            approved_level = min(compatibility["accepted_level"], maximum_level) if compatibility else "L1"
            accepted_level = highest_accepted_level(normalized, approved_level)
            status = "approved" if compatibility else "unrecognized"
            existing = connection.execute(
                """
                SELECT * FROM agent_host_registrations
                WHERE user_subject = ? AND host_instance_id = ?
                """,
                (user_subject, normalized["hostInstanceId"]),
            ).fetchone()
            if (
                existing is not None
                and existing["token_id"] == token_id
                and existing["agent_host"] == implementation["name"]
                and existing["host_version"] == implementation["version"]
                and existing["declared_profile_json"] == declared_json
                and existing["accepted_level"] == accepted_level
                and existing["compatibility_status"] == status
                and not _should_touch_timestamp(
                    existing["last_seen_at"],
                    now_dt,
                    self.last_seen_touch_interval_seconds,
                )
            ):
                _check_pi_deployment(connection, normalized["hostInstanceId"], implementation["name"])
                registration_id = str(existing["registration_id"])
                changed = False
            else:
                connection.execute("BEGIN IMMEDIATE")
                _check_pi_deployment(connection, normalized["hostInstanceId"], implementation["name"])
                compatibility = connection.execute(
                    """
                    SELECT * FROM agent_host_compatibility
                    WHERE implementation_name = ? AND implementation_version = ?
                    """,
                    (implementation["name"], implementation["version"]),
                ).fetchone()
                approved_level = min(compatibility["accepted_level"], maximum_level) if compatibility else "L1"
                accepted_level = highest_accepted_level(normalized, approved_level)
                status = "approved" if compatibility else "unrecognized"
                existing = connection.execute(
                    """
                    SELECT * FROM agent_host_registrations
                    WHERE user_subject = ? AND host_instance_id = ?
                    """,
                    (user_subject, normalized["hostInstanceId"]),
                ).fetchone()
                changed = (
                    existing is None
                    or existing["token_id"] != token_id
                    or existing["agent_host"] != implementation["name"]
                    or existing["host_version"] != implementation["version"]
                    or existing["declared_profile_json"] != declared_json
                    or existing["accepted_level"] != accepted_level
                    or existing["compatibility_status"] != status
                )
                registration_id = (
                    str(existing["registration_id"]) if existing else str(uuid4())
                )
                connection.execute(
                    """
                    INSERT INTO agent_host_registrations (
                        registration_id, user_subject, token_id, host_instance_id,
                        agent_host, host_version, declared_profile_json,
                        accepted_level, compatibility_status, registered_at, last_seen_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(user_subject, host_instance_id) DO UPDATE SET
                        token_id = excluded.token_id,
                        agent_host = excluded.agent_host,
                        host_version = excluded.host_version,
                        declared_profile_json = excluded.declared_profile_json,
                        accepted_level = excluded.accepted_level,
                        compatibility_status = excluded.compatibility_status,
                        last_seen_at = excluded.last_seen_at
                    """,
                    (
                        registration_id,
                        user_subject,
                        token_id,
                        normalized["hostInstanceId"],
                        implementation["name"],
                        implementation["version"],
                        declared_json,
                        accepted_level,
                        status,
                        now,
                        now,
                    ),
                )
        missing = sorted(
            name
            for name in LEVEL_REQUIREMENTS[approved_level]
            if normalized["capabilities"].get(name) is not True
        )
        return (
            {
                "schemaVersion": "agentbridge.host-negotiation.v1",
                "status": "succeeded",
                "registrationId": registration_id,
                "hostInstanceId": normalized["hostInstanceId"],
                "implementation": implementation,
                "acceptedLevel": accepted_level,
                "compatibilityStatus": status,
                "missingCapabilities": missing,
                "mustReregisterOnVersionChange": True,
            },
            changed,
        )

    def require_registration(
        self,
        *,
        user_subject: str,
        agent_host: str,
        host_instance_id: str,
        host_version: str,
        minimum_level: str = "L1",
        touch_last_seen: bool = True,
    ) -> dict[str, Any]:
        minimum_level = str(minimum_level or "L1").upper()
        if minimum_level not in HOST_LEVELS:
            raise ValueError("minimum host level is invalid")
        now_dt = self._clock().astimezone(timezone.utc)
        now = now_dt.isoformat()
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT * FROM agent_host_registrations
                WHERE user_subject = ? AND host_instance_id = ?
                """,
                (user_subject, host_instance_id),
            ).fetchone()
            if row is None:
                raise HostRegistrationRequired("Agent host is not registered")
            _check_pi_deployment(connection, host_instance_id, agent_host)
            if row["agent_host"] != agent_host or row["host_version"] != host_version:
                raise HostRegistrationRequired(
                    "Agent host registration does not match the current runtime"
                )
            if agent_host == "pi" and row["accepted_level"] != "L1":
                reviewed = connection.execute(
                    "SELECT accepted_level,evidence_digest FROM agent_host_compatibility "
                    "WHERE implementation_name=? AND implementation_version=?", (agent_host, host_version),
                ).fetchone()
                if (not reviewed or not reviewed["evidence_digest"] or reviewed["accepted_level"] not in HOST_LEVELS
                        or HOST_LEVELS.index(reviewed["accepted_level"]) < HOST_LEVELS.index(row["accepted_level"])):
                    raise HostRegistrationRequired("Pi compatibility changed. Negotiate the current host level")
            if HOST_LEVELS.index(row["accepted_level"]) < HOST_LEVELS.index(minimum_level):
                raise HostRegistrationRequired(
                    f"Agent host requires compatibility level {minimum_level}"
                )
            if touch_last_seen and _should_touch_timestamp(
                row["last_seen_at"],
                now_dt,
                self.last_seen_touch_interval_seconds,
            ):
                connection.execute(
                    """
                    UPDATE agent_host_registrations
                    SET last_seen_at = ? WHERE registration_id = ?
                    """,
                    (now, row["registration_id"]),
                )
        return _registration_from_row(row)

    def prune_runtime_snapshots(
        self,
        *,
        retention_days: int = 14,
        batch_limit: int = 5000,
    ) -> int:
        cutoff = (
            self._clock().astimezone(timezone.utc)
            - timedelta(days=max(int(retention_days), 1))
        ).isoformat()
        remaining = max(int(batch_limit), 1)
        removed = 0
        with self._connect() as connection:
            pairs = connection.execute(
                """
                SELECT DISTINCT user_subject, host_instance_id
                FROM agent_host_runtime_snapshots
                """
            ).fetchall()
            for pair in pairs:
                if remaining <= 0:
                    break
                subject = pair["user_subject"]
                instance = pair["host_instance_id"]
                latest = connection.execute(
                    """
                    SELECT snapshot_id FROM agent_host_runtime_snapshots
                    WHERE user_subject = ? AND host_instance_id = ?
                    ORDER BY observed_at DESC, recorded_at DESC
                    LIMIT 1
                    """,
                    (subject, instance),
                ).fetchone()
                if latest is None:
                    continue
                cursor = connection.execute(
                    """
                    DELETE FROM agent_host_runtime_snapshots
                    WHERE snapshot_id IN (
                        SELECT snapshot_id FROM agent_host_runtime_snapshots
                        WHERE user_subject = ? AND host_instance_id = ?
                          AND observed_at < ?
                          AND snapshot_id != ?
                        ORDER BY observed_at ASC
                        LIMIT ?
                    )
                    """,
                    (subject, instance, cutoff, str(latest["snapshot_id"]), remaining),
                )
                deleted = int(cursor.rowcount)
                removed += deleted
                remaining -= deleted
        return removed

    def record_runtime_snapshot(
        self,
        *,
        user_subject: str,
        registration: Mapping[str, Any],
        snapshot: Mapping[str, Any],
    ) -> dict[str, Any]:
        if not isinstance(snapshot, Mapping):
            raise HostContractError("host runtime snapshot must be an object")
        status = _required_text(snapshot.get("status"), "status", 40).lower()
        if status not in {"healthy", "degraded", "failed", "stopping"}:
            raise HostContractError("host runtime snapshot status is invalid")
        observed_at = _iso_time(snapshot.get("observedAt"), "observedAt")
        safe_snapshot = {
            "schema": "agentbridge.host-runtime-snapshot.v1",
            "status": status,
            "observedAt": observed_at,
            "uptimeSeconds": _optional_nonnegative_number(
                snapshot.get("uptimeSeconds"), "uptimeSeconds"
            ),
            "activeTaskCount": _optional_nonnegative_int(
                snapshot.get("activeTaskCount"), "activeTaskCount"
            ),
            "waitingInteractionCount": _optional_nonnegative_int(
                snapshot.get("waitingInteractionCount"), "waitingInteractionCount"
            ),
            "transportErrorCount": _optional_nonnegative_int(
                snapshot.get("transportErrorCount"), "transportErrorCount"
            ),
            "lastErrorCode": _optional_text(snapshot.get("lastErrorCode"), 120),
        }
        safe_snapshot = {
            key: value for key, value in safe_snapshot.items() if value is not None
        }
        snapshot_id = str(uuid4())
        recorded_at = _utc_now()
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO agent_host_runtime_snapshots (
                    snapshot_id, user_subject, host_instance_id, host_type,
                    host_version, status, snapshot_json, observed_at, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    snapshot_id,
                    user_subject,
                    registration["hostInstanceId"],
                    registration["agentHost"],
                    registration["hostVersion"],
                    status,
                    _canonical_json(safe_snapshot),
                    observed_at,
                    recorded_at,
                ),
            )
        return {
            "schemaVersion": "agentbridge.host-runtime-snapshot.v1",
            "status": "succeeded",
            "snapshotId": snapshot_id,
            "hostInstanceId": registration["hostInstanceId"],
            "recordedAt": recorded_at,
        }

    def acquire_coordinator_lease(
        self,
        *,
        task_id: str,
        user_subject: str,
        host_instance_id: str,
        agent_host: str,
        lease_seconds: int = 60,
        takeover: bool = False,
        expected_version: int | None = None,
        connection: sqlite3.Connection | None = None,
    ) -> dict[str, Any]:
        lease_seconds = min(max(int(lease_seconds), 15), 600)
        now = datetime.now(timezone.utc)
        now_text = now.isoformat()
        expires_at = (now + timedelta(seconds=lease_seconds)).isoformat()
        with store_transaction(self, connection) as connection:
            row = connection.execute(
                "SELECT * FROM agent_task_coordinator_leases WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            if row is None:
                version = 1
                lease_id = str(uuid4())
                connection.execute(
                    """
                    INSERT INTO agent_task_coordinator_leases (
                        task_id, user_subject, host_instance_id, agent_host,
                        lease_id, version, state, acquired_at, renewed_at, expires_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?, ?)
                    """,
                    (
                        task_id,
                        user_subject,
                        host_instance_id,
                        agent_host,
                        lease_id,
                        version,
                        now_text,
                        now_text,
                        expires_at,
                    ),
                )
            else:
                if row["user_subject"] != user_subject:
                    raise HostLeaseConflict("Coordinator lease belongs to another user")
                row_expired = datetime.fromisoformat(row["expires_at"]) <= now
                same_owner = row["host_instance_id"] == host_instance_id
                if expected_version is not None and int(row["version"]) != int(
                    expected_version
                ):
                    raise HostLeaseConflict("Coordinator lease version changed")
                if not same_owner and not row_expired:
                    raise HostLeaseConflict("Coordinator lease is held by another host")
                if not same_owner and not takeover:
                    raise HostLeaseConflict(
                        "Expired coordinator lease requires explicit reconciled takeover"
                    )
                version = int(row["version"]) + (0 if same_owner else 1)
                lease_id = str(row["lease_id"]) if same_owner else str(uuid4())
                connection.execute(
                    """
                    UPDATE agent_task_coordinator_leases
                    SET host_instance_id = ?, agent_host = ?, lease_id = ?,
                        version = ?, state = 'active', renewed_at = ?, expires_at = ?,
                        released_at = NULL
                    WHERE task_id = ?
                    """,
                    (
                        host_instance_id,
                        agent_host,
                        lease_id,
                        version,
                        now_text,
                        expires_at,
                        task_id,
                    ),
                )
            selected = connection.execute(
                "SELECT * FROM agent_task_coordinator_leases WHERE task_id = ?",
                (task_id,),
            ).fetchone()
        return _lease_from_row(selected)

    def assert_coordinator_lease(
        self,
        *,
        task_id: str,
        user_subject: str,
        host_instance_id: str,
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM agent_task_coordinator_leases WHERE task_id = ?",
                (task_id,),
            ).fetchone()
        if row is None or row["user_subject"] != user_subject:
            raise HostLeaseConflict("Coordinator lease is not available")
        if row["state"] != "active" or datetime.fromisoformat(row["expires_at"]) <= now:
            raise HostLeaseConflict("Coordinator lease expired")
        if row["host_instance_id"] != host_instance_id:
            raise HostLeaseConflict("Coordinator lease is held by another host")
        if expected_version is not None and int(row["version"]) != int(expected_version):
            raise HostLeaseConflict("Coordinator lease version changed")
        return _lease_from_row(row)

    def release_coordinator_lease(
        self,
        *,
        task_id: str,
        user_subject: str,
        host_instance_id: str,
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        lease = self.assert_coordinator_lease(
            task_id=task_id,
            user_subject=user_subject,
            host_instance_id=host_instance_id,
            expected_version=expected_version,
        )
        now = _utc_now()
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE agent_task_coordinator_leases
                SET state = 'released', released_at = ?, renewed_at = ?
                WHERE task_id = ? AND version = ?
                """,
                (now, now, task_id, lease["version"]),
            )
            row = connection.execute(
                "SELECT * FROM agent_task_coordinator_leases WHERE task_id = ?",
                (task_id,),
            ).fetchone()
        return _lease_from_row(row)

    def get_coordinator_lease(
        self, *, task_id: str, user_subject: str
    ) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT * FROM agent_task_coordinator_leases
                WHERE task_id = ? AND user_subject = ?
                """,
                (task_id, user_subject),
            ).fetchone()
        return _lease_from_row(row) if row is not None else None

    def runtime_overview(
        self,
        *,
        registration_limit: int = 100,
        lease_limit: int = 100,
    ) -> dict[str, Any]:
        """Return bounded, secret-free host governance data for administrators."""
        registration_limit = min(max(int(registration_limit), 1), 500)
        lease_limit = min(max(int(lease_limit), 1), 500)
        now = datetime.now(timezone.utc)
        with self._connect() as connection:
            compatibility_rows = connection.execute(
                """
                SELECT * FROM agent_host_compatibility
                ORDER BY implementation_name, implementation_version
                """
            ).fetchall()
            registration_rows = connection.execute(
                """
                SELECT r.*, s.status AS runtime_status,
                       s.snapshot_json AS runtime_snapshot_json,
                       s.observed_at AS runtime_observed_at,
                       s.recorded_at AS runtime_recorded_at
                FROM agent_host_registrations r
                LEFT JOIN agent_host_runtime_snapshots s
                  ON s.snapshot_id = (
                    SELECT latest.snapshot_id
                    FROM agent_host_runtime_snapshots latest
                    WHERE latest.user_subject = r.user_subject
                      AND latest.host_instance_id = r.host_instance_id
                    ORDER BY latest.observed_at DESC, latest.recorded_at DESC
                    LIMIT 1
                  )
                ORDER BY r.last_seen_at DESC
                LIMIT ?
                """,
                (registration_limit,),
            ).fetchall()
            lease_rows = connection.execute(
                """
                SELECT * FROM agent_task_coordinator_leases
                ORDER BY renewed_at DESC LIMIT ?
                """,
                (lease_limit,),
            ).fetchall()

        registrations = []
        for row in registration_rows:
            registration = _registration_from_row(row)
            runtime = _runtime_snapshot_from_row(row)
            registration["runtime"] = runtime
            registrations.append(registration)
        leases = []
        for row in lease_rows:
            lease = _lease_from_row(row)
            lease["effectiveState"] = (
                "expired"
                if lease["state"] == "active"
                and datetime.fromisoformat(lease["expiresAt"]) <= now
                else lease["state"]
            )
            leases.append(lease)
        compatibility = [
            {
                "agentHost": row["implementation_name"],
                "hostVersion": row["implementation_version"],
                "acceptedLevel": row["accepted_level"],
                "evidenceDigest": row["evidence_digest"],
                "approvedBy": row["approved_by"],
                "approvedAt": row["approved_at"],
            }
            for row in compatibility_rows
        ]
        return {
            "schemaVersion": "agentbridge.host-runtime-overview.v1",
            "generatedAt": now.isoformat(),
            "summary": {
                "compatibilityVersions": len(compatibility),
                "registrations": len(registrations),
                "hostInstances": len(
                    {item["hostInstanceId"] for item in registrations}
                ),
                "healthyRegistrations": sum(
                    (item.get("runtime") or {}).get("status") == "healthy"
                    for item in registrations
                ),
                "activeLeases": sum(
                    item["effectiveState"] == "active" for item in leases
                ),
                "expiredLeases": sum(
                    item["effectiveState"] == "expired" for item in leases
                ),
            },
            "compatibility": compatibility,
            "registrations": registrations,
            "leases": leases,
        }


BUILTIN_HOST_COMPATIBILITY = HostContractStore.BUILTIN_COMPATIBILITY


def _registration_from_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "registrationId": row["registration_id"],
        "userSubject": row["user_subject"],
        "hostInstanceId": row["host_instance_id"],
        "agentHost": row["agent_host"],
        "hostVersion": row["host_version"],
        "acceptedLevel": row["accepted_level"],
        "compatibilityStatus": row["compatibility_status"],
        "lastSeenAt": row["last_seen_at"],
    }


def _lease_from_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "schema": "agentbridge.coordinator-lease.v1",
        "taskId": row["task_id"],
        "hostInstanceId": row["host_instance_id"],
        "agentHost": row["agent_host"],
        "leaseId": row["lease_id"],
        "version": int(row["version"]),
        "state": row["state"],
        "acquiredAt": row["acquired_at"],
        "renewedAt": row["renewed_at"],
        "expiresAt": row["expires_at"],
        "releasedAt": row["released_at"],
    }


def _runtime_snapshot_from_row(row: sqlite3.Row) -> dict[str, Any] | None:
    if not row["runtime_status"]:
        return None
    try:
        snapshot = json.loads(row["runtime_snapshot_json"] or "{}")
    except json.JSONDecodeError:
        snapshot = {}
    if not isinstance(snapshot, dict):
        snapshot = {}
    return {
        "status": row["runtime_status"],
        "observedAt": row["runtime_observed_at"],
        "recordedAt": row["runtime_recorded_at"],
        "uptimeSeconds": snapshot.get("uptimeSeconds"),
        "activeTaskCount": snapshot.get("activeTaskCount"),
        "waitingInteractionCount": snapshot.get("waitingInteractionCount"),
        "transportErrorCount": snapshot.get("transportErrorCount"),
        "lastErrorCode": snapshot.get("lastErrorCode"),
    }


def _required_text(value: Any, name: str, maximum: int) -> str:
    if not isinstance(value, (str, int)):
        raise HostContractError(f"{name} is required")
    normalized = str(value).strip()
    if not normalized or len(normalized) > maximum:
        raise HostContractError(f"{name} is invalid")
    return normalized


def _optional_text(value: Any, maximum: int) -> str | None:
    if value is None:
        return None
    return _required_text(value, "optional text", maximum)


def _required_bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise HostContractError(f"{name} must be boolean")
    return value


def _optional_nonnegative_int(value: Any, name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise HostContractError(f"{name} must be a non-negative integer")
    return value


def _optional_nonnegative_number(value: Any, name: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise HostContractError(f"{name} must be a non-negative number")
    return float(value)


def _iso_time(value: Any, name: str) -> str:
    text = _required_text(value, name, 80)
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise HostContractError(f"{name} must be ISO-8601") from exc
    if parsed.tzinfo is None:
        raise HostContractError(f"{name} must include a timezone")
    return parsed.astimezone(timezone.utc).isoformat()


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _should_touch_timestamp(
    existing_iso: str | None,
    now: datetime,
    interval_seconds: int,
) -> bool:
    if interval_seconds <= 0 or not existing_iso:
        return True
    try:
        parsed = datetime.fromisoformat(str(existing_iso).replace("Z", "+00:00"))
    except ValueError:
        return True
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return (now - parsed.astimezone(timezone.utc)).total_seconds() >= interval_seconds


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()
