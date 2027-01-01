"""User-level business permissions. Database capabilities remain in DatabaseGrants."""

from __future__ import annotations

from contextlib import closing, contextmanager
from importlib.resources import files
import json
from pathlib import Path
import sqlite3

try:
    from .sqlite_pool import (
        is_schema_initialized as _is_schema_initialized,
        mark_schema_initialized as _mark_schema_initialized,
        sqlite_connection as _sqlite_connection,
    )
except ImportError:
    def _is_schema_initialized(db_path: Path | str, schema_key: str) -> bool:
        return False

    def _mark_schema_initialized(db_path: Path | str, schema_key: str) -> None:
        return None

    @contextmanager
    def _sqlite_connection(db_path: Path | str, *, timeout: float = 30.0, row_factory=None, foreign_keys=True):
        with closing(sqlite3.connect(db_path, timeout=timeout)) as db:
            db.execute("PRAGMA foreign_keys=ON")
            db.row_factory = row_factory
            try:
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise


_CATALOG = json.loads(files(__package__).joinpath("user_permission_catalog.json").read_text(encoding="utf-8"))
PERMISSIONS = {item["id"]: item for item in _CATALOG["permissions"] if not item["id"].startswith("database.")}
CAPABILITY_PERMISSIONS = {
    capability: item["id"]
    for item in PERMISSIONS.values()
    for capability in item["capabilities"]
}
TOOL_PERMISSIONS = {
    tool: item["id"]
    for item in PERMISSIONS.values()
    for tool in (*item["tools"], *item.get("private_tools", []))
}
SPECIAL_TOOLS = _CATALOG["special_public_tools"]
REPORT_DEPENDENCIES = _CATALOG["report_dependencies"]
WATCH_PERMISSION = "oa.workflow.watch"
WATCH_PERMISSIONS = ("oa.workflow.read", WATCH_PERMISSION)


class UserGrantConflict(RuntimeError):
    pass


class UserGrants:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        if _is_schema_initialized(self.path, "user_grants"):
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with _sqlite_connection(self.path, timeout=30, foreign_keys=True, row_factory=None) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS user_business_grants (
                user_subject TEXT PRIMARY KEY, permissions_json TEXT NOT NULL,
                revision INTEGER NOT NULL, updated_at TEXT NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS user_business_grant_events (
                event_id TEXT PRIMARY KEY, user_subject TEXT NOT NULL, actor TEXT NOT NULL,
                reason TEXT NOT NULL, before_json TEXT NOT NULL, after_json TEXT NOT NULL,
                revision INTEGER NOT NULL, created_at TEXT NOT NULL
            )""")
        _mark_schema_initialized(self.path, "user_grants")

    def get(self, subject: str) -> dict | None:
        with _sqlite_connection(self.path, timeout=30, foreign_keys=True, row_factory=None) as db:
            row = db.execute(
                "SELECT permissions_json, revision FROM user_business_grants WHERE user_subject = ?",
                (subject,),
            ).fetchone()
        if row is None:
            return None
        return {"user_subject": subject, "permissions": json.loads(row[0]), "revision": row[1]}

    def save(
        self, subject: str, permissions: list[str], *, expected_revision: int,
        actor: str, reason: str, audit_callback=None,
    ) -> dict:
        import datetime
        import uuid

        if not isinstance(subject, str) or not subject.strip():
            raise ValueError("user subject is required")
        if type(expected_revision) is not int or expected_revision < 0:
            raise ValueError("invalid grant revision")
        if not isinstance(permissions, list) or any(
            not isinstance(item, str) or item not in PERMISSIONS for item in permissions
        ):
            raise ValueError("unknown business permission")
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 1000:
            raise ValueError("grant change reason is required")
        if not isinstance(actor, str) or not actor.strip():
            raise ValueError("grant change actor is required")
        normalized = sorted(set(permissions))
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        with _sqlite_connection(self.path, timeout=30, foreign_keys=True, row_factory=None) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT permissions_json, revision FROM user_business_grants WHERE user_subject = ?",
                (subject,),
            ).fetchone()
            old = json.loads(row[0]) if row else []
            revision = row[1] if row else 0
            if revision != expected_revision:
                raise UserGrantConflict("user grant revision conflict")
            db.execute(
                """INSERT INTO user_business_grants VALUES (?, ?, ?, ?)
                   ON CONFLICT(user_subject) DO UPDATE SET
                   permissions_json = excluded.permissions_json,
                   revision = excluded.revision, updated_at = excluded.updated_at""",
                (subject, json.dumps(normalized), revision + 1, now),
            )
            db.execute(
                "INSERT INTO user_business_grant_events VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (str(uuid.uuid4()), subject, actor.strip(), reason.strip(),
                 json.dumps(old), json.dumps(normalized), revision + 1, now),
            )
            lost = sorted(set(old) - set(normalized))
            if lost and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversation_result_sources'").fetchone():
                # Invalidate dependent deliveries and handles in the same writer as revocation.
                affected = """SELECT v.turn FROM conversation_result_versions v
                    JOIN conversation_result_sources s USING(result_id,version)
                    JOIN conversation_turns t ON t.id=v.turn
                    WHERE t.subject=? AND s.permission IN (SELECT value FROM json_each(?))"""
                args = (subject, json.dumps(lost))
                for table in ("conversation_tool_files", "conversation_tool_resume"):
                    db.execute(f"""DELETE FROM {table} WHERE turn IN (
                        SELECT turn FROM conversation_provenance WHERE source IN ({affected}))""", args)
                db.execute("""DELETE FROM conversation_result_versions WHERE (result_id,version) IN (
                    SELECT s.result_id,s.version FROM conversation_result_sources s
                    JOIN conversation_result_versions v USING(result_id,version)
                    JOIN conversation_turns t ON t.id=v.turn
                    WHERE t.subject=? AND s.permission IN (SELECT value FROM json_each(?)))""", args)
            if audit_callback:
                audit_callback(db, {"permissions": old, "revision": revision},
                               {"user_subject": subject, "permissions": normalized, "revision": revision + 1})
        return {"user_subject": subject, "permissions": normalized, "revision": revision + 1}

    def require(self, subject: str, permission: str) -> None:
        grant = self.get(subject)
        if grant is None or permission not in grant["permissions"]:
            raise PermissionError(f"user lacks business permission: {permission}")

    def require_capability(self, subject: str, capability: str, arguments: dict | None = None) -> None:
        permission = CAPABILITY_PERMISSIONS.get(capability)
        if permission:
            self.require(subject, permission)
        elif capability == "oa.template.list":
            self.require_tool(subject, "oa_template_list")
        elif capability == "oa.workflow.pending.batch.prepare":
            self.require(subject, "oa.workflow.read")
        elif capability in {"oa.addressbook.group.list", "oa.addressbook.group.members"}:
            self.require_tool(subject, capability.replace(".", "_"), arguments)
        else:
            raise PermissionError("capability has no business permission mapping")
        if capability in {"oa.addressbook.export", "smartlight.report.export"}:
            self.require_tool(subject, capability.replace(".", "_"), arguments)

    def require_tool(self, subject: str, tool: str, arguments: dict | None = None) -> None:
        grant = self.get(subject)
        if tool.startswith("agentbridge_"):
            return  # Platform tools enforce their own host, task and object bindings.
        selected = set(grant["permissions"] if grant else [])
        args = arguments or {}
        permission = TOOL_PERMISSIONS.get(tool)
        if permission and permission not in selected:
            raise PermissionError(f"user lacks business permission: {permission}")
        if tool in {"oa_certificate_prepare_download", "oa_certificate_prepare_downloads"}:
            if "oa.certificate.read" not in selected:
                raise PermissionError("certificate download requires certificate read permission")
        if tool in {"oa_addressbook_group_list", "oa_addressbook_group_members"}:
            group_type = args.get("group_type")
            if group_type is None and tool.endswith("group_list"):
                if not {"oa.addressbook.read", "oa.addressbook.private.read"}.issubset(selected):
                    raise PermissionError("user lacks addressbook permissions")
            else:
                required = "oa.addressbook.private.read" if group_type == "private" else "oa.addressbook.read"
                if group_type not in {"private", "personal", "system", "project"} or required not in selected:
                    raise PermissionError("user lacks addressbook group permission")
        if tool == "oa_addressbook_export":
            source = args.get("source")
            required = "oa.addressbook.private.read" if source == "private_contacts" or (
                source == "group_members" and args.get("group_type") == "private"
            ) else "oa.addressbook.read"
            if required not in selected:
                raise PermissionError("user lacks addressbook source permission")
        if tool == "smartlight_report_export":
            required = REPORT_DEPENDENCIES.get(args.get("report_type"))
            if required is None or required not in selected:
                raise PermissionError("user lacks report source permission")
        if tool in SPECIAL_TOOLS:
            if tool == "oa_template_list" and not any(
                item.startswith("oa.") and (item.endswith(".draft") or item.endswith(".submit"))
                for item in selected
            ):
                raise PermissionError("user lacks form creation permission")
            if tool == "oa_workflow_pending_batch_prepare":
                if "oa.workflow.read" not in selected:
                    raise PermissionError("batch approval requires workflow read permission")
            if tool.endswith(("_session_status", "_session_login")):
                system = tool.split("_", 1)[0]
                if not any(item.startswith(system + ".") for item in selected):
                    raise PermissionError("user lacks system business permission")
            return
        if tool not in TOOL_PERMISSIONS:
            raise PermissionError("business tool has no permission mapping")

    def available_tools(self, subject: str) -> list[str]:
        grant = self.get(subject)
        selected = set(grant["permissions"] if grant else [])
        available = []
        for tool in (*TOOL_PERMISSIONS, *SPECIAL_TOOLS):
            if tool.startswith("agentbridge_") or tool.startswith("database_"):
                available.append(tool)
            elif tool in TOOL_PERMISSIONS and TOOL_PERMISSIONS[tool] in selected and not (
                tool in {"oa_certificate_prepare_download", "oa_certificate_prepare_downloads"}
                and "oa.certificate.read" not in selected
            ):
                available.append(tool)
            elif tool.endswith(("_session_status", "_session_login")) and any(
                item.startswith(tool.split("_", 1)[0] + ".") for item in selected
            ):
                available.append(tool)
            elif tool == "oa_addressbook_group_list" and {
                "oa.addressbook.read", "oa.addressbook.private.read"
            }.issubset(selected):
                available.append(tool)
            elif tool == "oa_addressbook_group_members" and selected.intersection({
                "oa.addressbook.read", "oa.addressbook.private.read"
            }):
                available.append(tool)
            elif tool == "oa_workflow_pending_batch_prepare" and "oa.workflow.read" in selected:
                available.append(tool)
            elif tool == "oa_template_list" and any(
                item.endswith((".draft", ".submit")) and item.startswith("oa.") for item in selected
            ):
                available.append(tool)
        from agentbridge.mcp.central import AGENT_FACING_TOOL_SCOPE_REQUIREMENTS
        return sorted(set(available).intersection(AGENT_FACING_TOOL_SCOPE_REQUIREMENTS))

    @staticmethod
    def template_permissions(item: dict) -> set[str]:
        from agentbridge.adapters.seeyon_business_trip import BUSINESS_TRIP_TEMPLATE_ID, BUSINESS_TRIP_FORM_APP_ID
        from agentbridge.adapters.seeyon_leave import LEAVE_TEMPLATE_ID, LEAVE_FORM_APP_ID
        from agentbridge.adapters.seeyon_missed_punch import MISSED_PUNCH_TEMPLATE_ID, MISSED_PUNCH_FORM_APP_ID
        known = {
            (BUSINESS_TRIP_TEMPLATE_ID, BUSINESS_TRIP_FORM_APP_ID): {"oa.business_trip.draft", "oa.business_trip.submit"},
            (LEAVE_TEMPLATE_ID, LEAVE_FORM_APP_ID): {"oa.leave.draft", "oa.leave.submit"},
            (MISSED_PUNCH_TEMPLATE_ID, MISSED_PUNCH_FORM_APP_ID): {"oa.missed_punch.draft"},
        }
        return known.get((str(item.get("template_id", "")), str(item.get("form_app_id", ""))), set())

    def filter_templates(self, subject: str, result: dict) -> dict:
        grant = self.get(subject)
        selected = set(grant["permissions"] if grant else [])
        items = [item for item in result.get("items", []) if selected.intersection(self.template_permissions(item))]
        return {"items": items, "count": len(items), "total": len(items), "permission_filtered": True}

    def effective_scopes(self, subject: str) -> list[str]:
        """Project user grants for internal scope checks; token history never grants access."""
        grant = self.get(subject)
        permissions = grant["permissions"] if grant else []
        scopes = {"agentbridge:connect"} | {
            scope
            for permission in permissions
            for scope in PERMISSIONS[permission]["legacy_scopes"]
        }
        for system in ("oa", "taihua", "smartlight", "yuque"):
            if any(permission.startswith(system + ".") for permission in permissions):
                scopes.add(system + ":read")
        return sorted(scopes)
