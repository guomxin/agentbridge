from __future__ import annotations

from dataclasses import dataclass
from functools import wraps
import hashlib
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler
import json
import mimetypes
from pathlib import Path
import re
import sqlite3
import ssl
import threading
import time
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

from agentbridge.auth.server import validate_auth_server_config
from agentbridge.core.skill_quality import STANDARD_FILE_BYTES
from agentbridge.core.tasks import TaskNotFound
from agentbridge.core.commit_notifications import current_version, wait_for_change
from agentbridge.core.http_streams import CLIENT_DISCONNECT_ERRORS, peer_disconnected
from agentbridge.core.tls_http import ThreadedTLSHTTPServer
from agentbridge.workspace.application import (
    WorkspaceApplication,
    WorkspaceArtifactError,
)
from agentbridge.workspace.gateway import GatewayRequestError
from agentbridge.workspace.stores import (
    WorkspaceConflictError,
    WorkspaceLinkError,
)


MAX_BODY_BYTES = 128 * 1024
MAX_CHAT_BODY_BYTES = 18 * 1024 * 1024
# Leave room for the action envelope and request key around a full file.
MAX_STANDARD_IMPORT_BODY_BYTES = STANDARD_FILE_BYTES + 2 * 1024
# Draft text has its own domain limits. Allow UTF-8 / JSON escaping and
# bounded mode configuration without changing ordinary request budgets.
MAX_SKILL_SAVE_BODY_BYTES = 512 * 1024 + 2 * 1024
SESSION_COOKIE = "agentbridge_workspace_session"
CSRF_COOKIE = "agentbridge_workspace_csrf"
ENROLLMENT_COOKIE = "agentbridge_workspace_enrollment"
STATIC_ROOT = Path(__file__).with_name("static")
ASSET_VERSION_PLACEHOLDER = "__WORKSPACE_ASSET_VERSION__"
_CLIENT_DISCONNECT_ERRORS = CLIENT_DISCONNECT_ERRORS
WORKSPACE_STREAM_LIFETIME_SECONDS = 300.0
WORKSPACE_STREAM_HEARTBEAT_SECONDS = 10.0
WORKSPACE_STREAM_RECHECK_SECONDS = 2.0
WORKSPACE_STREAM_PEER_CHECK_SECONDS = 0.2


def _workspace_asset_version() -> str:
    digest = hashlib.sha256()
    for name in (
        "index.html", "workspace.css", "workspace_service_streams.css", "workspace.js", "workspace_theme.js",
        "original.html", "original.css", "original.js",
        "vendor/marked.umd.js", "vendor/purify.min.js",
    ):
        digest.update(name.encode("ascii"))
        digest.update((STATIC_ROOT / name).read_bytes())
    for path in sorted(STATIC_ROOT.glob("*.mjs")):
        digest.update(path.name.encode("ascii"))
        digest.update(path.read_bytes())
    return digest.hexdigest()[:16]


@dataclass(frozen=True)
class WorkspaceServerConfig:
    host: str
    port: int
    public_base_url: str
    tls_cert: Path | None
    tls_key: Path | None

    @property
    def secure_cookie(self) -> bool:
        return self.public_base_url.startswith("https://")


class WorkspaceHTTPServer(ThreadedTLSHTTPServer):
    def __init__(self, *args, **kwargs):
        self._stream_counts: dict[str, int] = {}
        self._head_stream_counts: dict[str, int] = {}
        self._stream_lock = threading.Lock()
        self._client_diag_limiter = _RateLimiter(attempts=60, window_seconds=60)
        super().__init__(*args, **kwargs)

    def serve_forever(self, poll_interval=0.5):
        self.workbench_application.start_workbench()
        try:
            return super().serve_forever(poll_interval=poll_interval)
        finally:
            self.workbench_application.close()

    def server_close(self):
        if hasattr(self, 'workbench_application'):
            self.workbench_application.close()
        super().server_close()

    def acquire_stream(self, subject: str) -> bool:
        with self._stream_lock:
            if self._stream_counts.get(subject, 0) >= 6:
                return False
            self._stream_counts[subject] = self._stream_counts.get(subject, 0) + 1
            return True

    def release_stream(self, subject: str) -> None:
        with self._stream_lock:
            count = self._stream_counts[subject] - 1
            if count:
                self._stream_counts[subject] = count
            else:
                del self._stream_counts[subject]

    def acquire_head_stream(self, subject: str) -> bool:
        with self._stream_lock:
            if self._head_stream_counts.get(subject, 0) >= 8:
                return False
            self._head_stream_counts[subject] = self._head_stream_counts.get(subject, 0) + 1
            return True

    def release_head_stream(self, subject: str) -> None:
        with self._stream_lock:
            count = self._head_stream_counts[subject] - 1
            if count:
                self._head_stream_counts[subject] = count
            else:
                del self._head_stream_counts[subject]


def _bounded_user_stream(method):
    @wraps(method)
    def wrapped(self, account, *args, **kwargs):
        subject = account['user_subject']
        if not self.server.acquire_stream(subject):
            try:
                self._json(429, {'error': {'code': 'STREAM_LIMIT_REACHED'}})
            except _CLIENT_DISCONNECT_ERRORS:
                pass
            return
        try:
            return method(self, account, *args, **kwargs)
        except _CLIENT_DISCONNECT_ERRORS:
            return None
        finally:
            self.server.release_stream(subject)
    return wrapped


class _RateLimiter:
    def __init__(self, attempts: int = 8, window_seconds: int = 900) -> None:
        self.attempts = attempts
        self.window_seconds = window_seconds
        self._values: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def allowed(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            values = [
                item
                for item in self._values.get(key, [])
                if now - item < self.window_seconds
            ]
            self._values[key] = values
            return len(values) < self.attempts

    def fail(self, key: str) -> None:
        with self._lock:
            self._values.setdefault(key, []).append(time.monotonic())

    def success(self, key: str) -> None:
        with self._lock:
            self._values.pop(key, None)


def validate_workspace_server_config(
    *,
    host: str,
    port: int,
    public_base_url: str | None,
    tls_cert: str | Path | None,
    tls_key: str | Path | None,
) -> WorkspaceServerConfig:
    validated = validate_auth_server_config(
        host=host,
        port=port,
        public_base_url=public_base_url,
        tls_cert=tls_cert,
        tls_key=tls_key,
        allow_insecure_private_http=False,
    )
    return WorkspaceServerConfig(
        host=validated.host,
        port=validated.port,
        public_base_url=validated.public_base_url,
        tls_cert=validated.tls_cert,
        tls_key=validated.tls_key,
    )


def create_workspace_http_server(
    *,
    config: WorkspaceServerConfig,
    application: WorkspaceApplication,
) -> WorkspaceHTTPServer:
    expected = urlparse(config.public_base_url)
    expected_origin = f"{expected.scheme.lower()}://{expected.netloc.lower()}"
    allowed_host = (expected.hostname or "").lower()
    trusted_media = urlparse(application.service.trusted_card_base_url)
    if (
        trusted_media.scheme.lower() not in {"http", "https"}
        or not trusted_media.netloc
        or trusted_media.username
        or trusted_media.password
    ):
        raise ValueError("trusted media origin is invalid")
    trusted_media_origin = (
        f"{trusted_media.scheme.lower()}://{trusted_media.netloc.lower()}"
    )
    image_sources = "'self' data:"
    if trusted_media_origin != expected_origin:
        image_sources = f"{image_sources} {trusted_media_origin}"
    limiter = _RateLimiter()
    asset_version = _workspace_asset_version()

    class WorkspaceRequestHandler(BaseHTTPRequestHandler):
        server_version = "AgentBridgeWorkspace/0.1"
        sys_version = ""

        def log_message(self, _format: str, *_args) -> None:
            return None

        def do_GET(self) -> None:
            route = urlparse(self.path)
            if not self._host_allowed():
                self._json(400, {"error": {"code": "INVALID_HOST"}})
                return
            if route.path == "/healthz":
                self._json(
                    200,
                    {
                        "status": "ok",
                        "service": "agentbridge_workspace",
                    },
                )
                return
            if route.path == "/readyz":
                readiness = application.service.runtime_governance.readiness()
                payload = {
                    **readiness,
                    "service": "agentbridge_workspace",
                    "gatewayConfigured": application.gateway is not None,
                    "configuredHostCount": int(application.gateway is not None) + len(application.host_routes),
                }
                ready = readiness["status"] == "ready" and payload["configuredHostCount"] > 0
                payload["status"] = "ready" if ready else "not_ready"
                self._json(200 if ready else 503, payload)
                return
            if route.path == "/api/client-version":
                self._json(200, {"version": asset_version})
                return
            if route.path in {"/", "/index.html"}:
                self._static("index.html")
                return
            if re.fullmatch(r'/database/logs/[a-z][a-z0-9_-]{0,63}/[0-9]{1,19}', route.path):
                self._static('original.html')
                return
            if route.path.startswith("/assets/"):
                self._static(route.path.removeprefix("/assets/"))
                return
            if route.path == "/favicon.ico":
                self.send_response(204)
                self._security_headers()
                self.end_headers()
                return
            if route.path == "/api/session":
                account = self._session()
                self._json(
                    200,
                    {
                        "authenticated": account is not None,
                        "account": application.public_account(account),
                    },
                )
                return
            if route.path == "/api/enrollment/status":
                token = self._cookie(ENROLLMENT_COOKIE)
                link = application.enrollment_status(token) if token else None
                self._json(
                    200,
                    {
                        "active": link is not None,
                        "state": link["state"] if link else None,
                        "expiresAt": link["expires_at"] if link else None,
                    },
                )
                return
            account = self._authenticate(touch=route.path != "/api/notifications")
            if account is None:
                return
            query = parse_qs(route.query)
            try:
                if "view_instance" in query:
                    values = query["view_instance"]
                    if len(values) != 1 or not re.fullmatch(r"[a-z][a-z0-9_.-]{0,79}", values[0]):
                        raise ValueError("工作台宿主标识无效。")
                    account = {**account, "_workspace_view_instance": values[0]}
                original_match = re.fullmatch(r'/api/database/logs/([a-z][a-z0-9_-]{0,63})/([0-9]{1,19})', route.path)
                if route.path == "/api/personal-methods":
                    from agentbridge.workspace.personal_methods import catalog
                    self._json(200, catalog(application.service.skill_authoring, account["user_subject"]))
                    return
                if route.path == "/api/skill-conversation":
                    from agentbridge.workspace.skill_conversation import list_turns
                    before = _query_int(query, "before", 0)
                    self._json(200, list_turns(application.store, account, before or None,
                                                service=application.service, page=_query_value(query, "webPage")))
                    return
                if route.path == "/api/skill-drafts":
                    authoring = application.service.skill_authoring
                    draft_id = query.get("id", [None])[0]
                    if draft_id:
                        from agentbridge.workspace.personal_methods import catalog
                        draft = authoring.get(account["user_subject"], draft_id)
                        self._json(200, {**draft, "authoring_catalog":application.skill_authoring_catalog(),
                                         "personal_method":catalog(authoring, account["user_subject"], draft_id, draft["revision"])})
                        return
                    self._json(200, {
                        **(authoring.list_page(account["user_subject"], state=_query_value(query, 'state') or 'active',
                                              cursor=_query_value(query, 'cursor'), limit=_query_int(query, 'limit', 50))
                           if any(k in query for k in ('state', 'cursor', 'limit')) else authoring.list(account["user_subject"])),
                        "preferences": authoring.preferences(account["user_subject"]),
                        "scope": 'workspace:' + account['account_id'],
                        "scopes": authoring.workbench.scopes(account['user_subject']),
                        "jobs": authoring.workbench.jobs_page(account['user_subject']),
                        "runtime": authoring.workbench.status()})
                    return
                if route.path == "/api/skill-authoring-catalog":
                    self._json(200, application.skill_authoring_catalog())
                    return
                if route.path == "/api/skills/history":
                    self._json(200, {"items": application.service.skill_authoring.workbench.load_feedback_history(account["user_subject"])})
                    return
                if route.path == "/api/skills":
                    from agentbridge.core.business_skills import skill_catalog
                    if _query_value(query, "shared") == "1":
                        from agentbridge.core.conversation_skills import shared_catalog
                        self._json(200, shared_catalog(application.service, account["user_subject"],
                                                       usage=_query_value(query, "usage") == "1"))
                        return
                    self._json(200, skill_catalog(application.service, account["user_subject"], source_names=True))
                    return
                if original_match:
                    from agentbridge.database.independent import DatabaseRejected, rejection_result
                    try:
                        offset = _query_value(query, "comment_offset") or "0"
                        if not re.fullmatch(r"[0-9]{1,10}", offset):
                            raise DatabaseRejected("INVALID_DATABASE_ARGUMENTS")
                        anchor = _query_value(query, "comment_anchor")
                        revision = _query_value(query, "source_revision")
                        if revision is not None and not re.fullmatch(r"[1-9][0-9]{0,15}", revision):
                            raise DatabaseRejected("INVALID_DATABASE_ARGUMENTS")
                        result = application.database_original(account, *original_match.groups(),
                                                               source_revision=int(revision) if revision else None,
                                                               comment_offset=int(offset), comment_anchor=anchor)
                        if application.session(self._cookie(SESSION_COOKIE)) is None:
                            self._json(401, {'error': {'code': 'AUTH_REQUIRED'}})
                            return
                        self._json(200, result)
                    except DatabaseRejected as exc:
                        status = 404 if str(exc) == 'DATABASE_LOG_NOT_FOUND' else 403 if str(exc) in {'DATABASE_CAPABILITY_DENIED', 'DATABASE_AUTHORIZATION_CHANGED'} else 400
                        self._json(status, rejection_result(exc))
                    return
                if route.path in {"/api/today", "/api/daily-comparison", "/api/notifications"}:
                    if route.path == "/api/notifications":
                        if (set(query) - {"feed", "detail", "before"}
                                or any(len(values) != 1 or not values[0].strip() for values in query.values())):
                            raise ValueError("请重新打开通知。")
                        # A standalone host has no legacy OpenClaw endpoint. Pin its
                        # authorized binding for the session recheck after reading.
                        if not account.get("endpoint_id"):
                            account = {**account, "_workspace_view_instance": application.store.view_instance_id(account)}
                        result = application.notifications(account, **{k: _query_value(query, k) for k in query})
                    elif route.path == "/api/today":
                        result = application.today(account)
                    else:
                        if len(query.get("date", [])) != 1:
                            raise ValueError("请选择一个对照日期。")
                        result = application.daily_comparison(account, _query_value(query, "date"))
                    if not self._stream_session_matches(account, self._cookie(SESSION_COOKIE)):
                        self._json(401, {"error": {"code": "AUTHENTICATION_REQUIRED"}})
                        return
                    self._json(200, result)
                    return
                if route.path == "/api/tasks":
                    self._json(200, application.task_page(account,
                        q=_query_value(query, "q"), system_id=_query_value(query, "system_id"),
                        status=_query_value(query, "status") or "all",
                        updated_from=_query_value(query, "updated_from"), updated_to=_query_value(query, "updated_to"),
                        cursor=_query_value(query, "cursor"),
                        before_updated_at=_query_value(query, "before_updated_at"),
                        before_task_id=_query_value(query, "before_task_id"),
                        limit=_query_int(query, "limit", 32), active_only=_query_bool(query, "active_only", False)))
                    return
                if route.path == "/api/current":
                    self._json(200, application.current(account,
                        active_limit=_query_int(query, "active_limit", 20),
                        recent_limit=_query_int(query, "recent_limit", 8),
                        message_limit=_query_int(query, "message_limit", 80),
                        history_limit=_query_int(query, "history_limit", 0)))
                    return
                if route.path == "/api/history":
                    self._json(200, application.history_page(account,
                        before_created_at=_query_value(query, "before_created_at"),
                        before_kind=_query_value(query, "before_kind"),
                        before_id=_query_value(query, "before_id"),
                        limit=_query_int(query, "limit", 32)))
                    return
                if route.path == "/api/tasks/history":
                    self._json(200, application.task_history(account,
                        before_updated_at=_query_value(query, "before_updated_at"),
                        before_task_id=_query_value(query, "before_task_id"),
                        limit=_query_int(query, "limit", 32)))
                    return
                if route.path == "/api/tasks/projections":
                    ids_value = _query_value(query, "ids")
                    if not ids_value or len(ids_value) > 1200:
                        raise ValueError("bounded task ids are required")
                    version_value = _query_value(query, "versions")
                    if version_value is not None and len(version_value) > 700:
                        raise ValueError("bounded versions are required")
                    versions = [int(value) for value in version_value.split(",")] if version_value is not None else None
                    self._json(200, application.task_projections(account, ids_value.split(","), versions=versions))
                    return
                if route.path == "/api/artifacts/history":
                    self._json(
                        200,
                        {
                            "items": application.artifact_history(
                                account,
                                limit=_query_int(query, "limit", 20),
                            )
                        },
                    )
                    return
                task_match = re.fullmatch(
                    r"/api/tasks/([0-9a-f-]{36})",
                    route.path,
                )
                if task_match:
                    detail = application.open_original_task if query.get("from") == ["waiting"] else application.task_detail
                    self._json(200, detail(account, task_match.group(1)))
                    return
                if route.path == "/api/oa-daily-digest":
                    self._json(200, application.daily_digest_settings(account))
                    return
                if route.path == "/api/taihua-log-reminder":
                    self._json(200, application.log_reminder_settings(account))
                    return
                if route.path == '/api/business-watches/options':
                    self._json(200,application.service.business_watch.options(account['user_subject']))
                    return
                if route.path == '/api/business-watches':
                    self._json(200, application.business_watches(account,
                        cursor=_query_value(query,'cursor'),limit=_query_int(query,'limit',32),state=_query_value(query,'state')))
                    return
                watch_match = re.fullmatch(r'/api/business-watches/([0-9a-f-]{36})',route.path)
                if watch_match:
                    self._json(200,application.business_watch_detail(account,watch_match.group(1)))
                    return
                if route.path == "/api/events":
                    self._json(
                        200,
                        {
                            "items": application.list_events(
                                account,
                                after_event_id=_query_value(
                                    query,
                                    "after",
                                ),
                                limit=_query_int(query, "limit", 100),
                            )
                        },
                    )
                    return
                if route.path == "/api/timeline":
                    after_value = _query_value(query, "after")
                    before_value = _query_value(query, "before")
                    after_sequence = (
                        int(after_value) if after_value is not None else None
                    )
                    before_sequence = (
                        int(before_value) if before_value is not None else None
                    )
                    entry_type = _query_value(query, "entry_type")
                    requested_limit = min(
                        max(_query_int(query, "limit", 200), 1),
                        500,
                    )
                    items = application.list_timeline(
                        account,
                        after_sequence=after_sequence,
                        before_sequence=before_sequence,
                        entry_type=entry_type,
                        limit=requested_limit + 1,
                    )
                    has_more = len(items) > requested_limit
                    if has_more:
                        items = (
                            items[:requested_limit]
                            if after_sequence is not None
                            else items[-requested_limit:]
                        )
                    global_cursor = application.timeline_cursor(account)
                    self._json(
                        200,
                        {
                            "items": items,
                            "cursor": (
                                items[-1]["sequence"]
                                if has_more and after_sequence is not None
                                else global_cursor
                            ),
                            "oldestSequence": (
                                items[0]["sequence"] if items else None
                            ),
                            "hasMore": has_more,
                        },
                    )
                    return
                if route.path == "/api/timeline/stream":
                    cursor_value = (
                        self.headers.get("Last-Event-ID")
                        or _query_value(query, "after")
                    )
                    self._timeline_stream(
                        account,
                        after_sequence=(
                            int(cursor_value) if cursor_value else None
                        ),
                    )
                    return
                database_report_match = re.fullmatch(r"/api/database/reports/([a-z][a-z0-9_-]{0,63})/([0-9a-f]{32})/download", route.path)
                if database_report_match:
                    self._download(application.database_report(account, *database_report_match.groups(),
                                                              artifact_id=_query_value(query, 'artifact_id')))
                    return
                report_match = re.fullmatch(r"/api/analytics/reports/([0-9a-f]{32})/download", route.path)
                if report_match:
                    self._download(application.analytics_report(account, report_match.group(1)))
                    return
                attachment_match = re.fullmatch(
                    r"/api/timeline/attachments/([A-Za-z0-9_-]{32,128})/download",
                    route.path,
                )
                if attachment_match:
                    self._download(
                        application.timeline_attachment(
                            account,
                            attachment_match.group(1),
                        ),
                        inline_image=_query_value(query, "preview") == "1",
                    )
                    return
                if route.path == "/api/events/stream":
                    self._event_stream(
                        account,
                        after_event_id=(
                            self.headers.get("Last-Event-ID")
                            or _query_value(query, "after")
                        ),
                    )
                    return
                if route.path == "/api/endpoints":
                    self._json(
                        200,
                        {"items": application.list_endpoints(account)},
                    )
                    return
                if route.path == "/api/credential-health":
                    self._json(200, application.credential_health(account))
                    return
                if route.path == "/api/conversations/stream":
                    self._conversation_stream(
                        account,
                        known_revision=_query_value(query, "knownRevision"),
                        known_activity=_query_value(query, "knownActivity"),
                        web_page=_query_value(query, "webPage"),
                    )
                    return
                if route.path == "/api/conversations":
                    from agentbridge.core.conversations import workspace
                    self._json(200, workspace(application.store, account, service=application.service))
                    return
                if route.path == "/api/hosts/telegram":
                    self._json(200, {"items": application.telegram_links(account)})
                    return
                if route.path == "/api/hosts":
                    self._json(200, application.hosts.choices(account["account_id"]))
                    return
                if route.path == "/api/gateway":
                    self._json(200, application.gateway_status(account))
                    return
                private_card = re.fullmatch(r"/api/chat/dispatches/([0-9a-f-]{36})/private-card", route.path)
                if private_card:
                    revision = query.get("revision")
                    if revision is not None and (len(revision) != 1 or not re.fullmatch(r"[1-9][0-9]{0,15}", revision[0])):
                        raise ValueError("可信卡版本无效。")
                    target = application.private_card_url(account, private_card.group(1),
                        expected_revision=int(revision[0]) if revision else None)
                    self.send_response(303)
                    self.send_header("Location", target)
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", "0")
                    self._security_headers()
                    self.end_headers()
                    return
                if route.path == "/api/chat/dispatches":
                    self._json(
                        200,
                        {
                            "items": application.list_chat_dispatches(
                                account,
                                active_only=_query_bool(
                                    query,
                                    "active_only",
                                    True,
                                ),
                                limit=_query_int(query, "limit", 20),
                            )
                        },
                    )
                    return
                if route.path == "/api/chat/history":
                    self._json(
                        200,
                        application.chat_history(
                            account,
                            limit=_query_int(query, "limit", 100),
                        ),
                    )
                    return
                self._json(404, {"error": {"code": "NOT_FOUND"}})
            except Exception as exc:
                self._handle_error(exc)

        def do_POST(self) -> None:
            route = urlparse(self.path)
            if not self._host_allowed() or not self._origin_allowed(
                expected_origin
            ):
                self._json(
                    403,
                    {"error": {"code": "INVALID_REQUEST_ORIGIN"}},
                )
                return
            if route.path == "/api/enrollment/start":
                link = application.start_enrollment()
                self._json(
                    201,
                    {
                        "linkCode": link["link_code"],
                        "state": link["state"],
                        "expiresAt": link["expires_at"],
                    },
                    enrollment_token=link["enrollment_token"],
                )
                return
            if route.path == "/api/enrollment/complete":
                self._complete_enrollment()
                return
            if route.path == "/api/login":
                self._login(limiter)
                return
            account = self._authenticate(require_csrf=True)
            if account is None:
                return
            try:
                if route.path == "/api/skill-drafts":
                    body = self._read_json(max_bytes=MAX_SKILL_SAVE_BODY_BYTES)
                    action = body.get("action")
                    limit = (MAX_STANDARD_IMPORT_BODY_BYTES if action == "import_standard" else
                             MAX_SKILL_SAVE_BODY_BYTES if action == "save" else MAX_BODY_BYTES)
                    length = int(self.headers["Content-Length"])
                    if length > limit or (length > MAX_BODY_BYTES and set(body) != {"action", "data"}):
                        raise ValueError("invalid request body length")
                    authoring = application.service.skill_authoring
                    if "hostSelection" in body:
                        from agentbridge.workspace.skill_model_route import dispatch_selected
                        result = dispatch_selected(authoring, account["user_subject"], body)
                    else:
                        from agentbridge.workspace.skill_management import dispatch
                        result = dispatch(authoring, account["user_subject"], action, body.get("data", {}))
                    self._json(200, result)
                    return
                body = self._read_json(
                    max_bytes=(
                        MAX_CHAT_BODY_BYTES
                        if route.path in {"/api/chat/send", "/api/chat/send-stream"}
                        else MAX_BODY_BYTES
                    )
                )
                if route.path == "/api/client-diagnostics":
                    if not self.server._client_diag_limiter.allowed(account["user_subject"]):
                        self._json(429, {"error": {"code": "RATE_LIMITED"}})
                        return
                    self._json(200, application.record_client_diagnostic(account, body))
                    return
                if route.path == "/api/conversations":
                    from agentbridge.core.conversations import workspace
                    self._json(200, workspace(application.store, account, body, service=application.service))
                    return
                telegram_link = re.fullmatch(r"/api/hosts/telegram/(begin|migrate|confirm|revoke)", route.path)
                if route.path == "/api/personal-methods":
                    from agentbridge.workspace.personal_methods import action
                    result = action(application, account, body)
                    if not self._stream_session_matches(account, self._cookie(SESSION_COOKIE)):
                        self._json(401, {"error": {"code": "AUTHENTICATION_REQUIRED"}})
                        return
                    self._json(200, result)
                    return
                if route.path in {"/api/daily-work", "/api/daily-work/prepare"}:
                    from agentbridge.workspace.daily_work import workspace_daily_work
                    result = workspace_daily_work(application, account, body, prepare=route.path.endswith("/prepare"))
                    if not self._stream_session_matches(account, self._cookie(SESSION_COOKIE)):
                        self._json(401, {"error": {"code": "AUTHENTICATION_REQUIRED"}})
                        return
                    self._json(200, result)
                    return
                if route.path == "/api/daily-comparison":
                    if not isinstance(body, dict) or not isinstance(body.get("date"), str):
                        raise ValueError("请选择一个对照日期。")
                    result = application.daily_comparison(account, body["date"], refresh=body)
                    if not self._stream_session_matches(account, self._cookie(SESSION_COOKIE)):
                        self._json(401, {"error": {"code": "AUTHENTICATION_REQUIRED"}})
                        return
                    self._json(200, result)
                    return
                if route.path == "/api/skill-conversation":
                    from agentbridge.workspace.skill_conversation import generate
                    self._json(200, generate(application.service.skill_authoring, account, body))
                    return
                if telegram_link:
                    self._json(200, application.telegram_link_action(account, telegram_link.group(1), body))
                    return
                if route.path == "/api/notifications/read":
                    self._json(200, application.notifications(account, mark=True, body=body))
                    return
                if route.path == "/api/hosts/default":
                    if set(body) != {"instanceId", "expectedRevision"}:
                        raise ValueError("请选择实例，并提供当前设置版本。")
                    self._json(200, application.hosts.set_default(account["account_id"],
                               _required_string(body, "instanceId"), expected_revision=body["expectedRevision"]))
                    return
                if route.path == "/api/oa-daily-digest":
                    self._json(200, application.update_daily_digest_settings(account, body))
                    return
                if route.path == "/api/taihua-log-reminder":
                    self._json(200, application.update_log_reminder_settings(account, body))
                    return
                if route.path == '/api/business-watches':
                    self._json(201,application.create_business_watch(account,body))
                    return
                watch_match = re.fullmatch(r'/api/business-watches/([0-9a-f-]{36})/(update|check)',route.path)
                if watch_match:
                    watch_id,action = watch_match.groups()
                    result = application.update_business_watch(account,watch_id,body) if action=='update' else \
                        application.check_business_watch(account,watch_id,body)
                    self._json(200,result)
                    return
                if route.path == "/api/skill-issues":
                    from agentbridge.workspace.skill_issues import action
                    self._json(200, action(application.service.skill_authoring, account["user_subject"], body))
                    return
                if route.path == "/api/skill-regressions":
                    required = {'draft_id', 'expected_revision', 'job_id'}
                    if not isinstance(body, dict) or set(body) not in (required, required | {'expected_baseline'}):
                        raise ValueError('常用回归题需要草稿、修订和报告标识')
                    self._json(200, application.service.skill_authoring.workbench.set_regression(account['user_subject'], **body))
                    return
                if route.path == "/api/skill-report-reviews":
                    if not isinstance(body, dict) or set(body) != {'job_id', 'row_key', 'status', 'note', 'expected_version'}:
                        raise ValueError('结果复核需要报告、结果行、状态、说明和复核版本')
                    self._json(200, application.service.skill_authoring.workbench.review_report(account['user_subject'], **body))
                    return
                if route.path == "/api/skill-pending-cases":
                    if not isinstance(body, dict) or set(body) != {'draft_id', 'expected_revision', 'expected_version', 'value'}:
                        raise ValueError('保存待测题需要草稿、修订、待测题版本和题目内容')
                    self._json(200, application.service.skill_authoring.workbench.save_pending_cases(account['user_subject'], **body))
                    return
                skill_feedback = re.fullmatch(r"/api/skills/history/([0-9a-f-]{36})/feedback", route.path)
                if skill_feedback:
                    self._json(200, application.skill_load_feedback(account, skill_feedback.group(1), body))
                    return
                if route.path == "/api/logout":
                    application.logout(self._cookie(SESSION_COOKIE))
                    self._json(200, {"status": "signed_out"}, clear=True)
                    return
                if route.path == "/api/actions/oa-pending-query":
                    self._json(202, application.query_oa_pending(account, body))
                    return
                comparison = re.fullmatch(r"/api/tasks/([0-9a-f-]{36})/work-log/compare", route.path)
                if comparison:
                    session = self._cookie(SESSION_COOKIE)
                    self._json(200, application.compare_work_log(
                        account, comparison[1], body, session_valid=lambda: self._stream_session_matches(account, session)))
                    return
                history_match = re.fullmatch(r"/api/tasks/([0-9a-f-]{36})/oa-history/next", route.path)
                if history_match:
                    self._json(200, application.next_oa_history_page(account, history_match.group(1), body))
                    return
                remaining_match = re.fullmatch(r"/api/tasks/([0-9a-f-]{36})/oa-batch-remaining/query", route.path)
                if remaining_match:
                    self._json(202, application.query_oa_batch_remaining(account, remaining_match.group(1), body))
                    return
                recovery_match = re.fullmatch(r"/api/tasks/([0-9a-f-]{36})/oa-pending-recovery/(probe|prepare)", route.path)
                if recovery_match:
                    task_id, action = recovery_match.groups()
                    response = application.probe_oa_pending_recovery(account, task_id, body) if action == "probe" else \
                        application.prepare_oa_pending_recovery(account, task_id, body)
                    self._json(200, response)
                    return
                preparation_match = re.fullmatch(r"/api/tasks/([0-9a-f-]{36})/prepare-selection", route.path)
                if preparation_match:
                    self._json(202, application.prepare_selected_results(account, preparation_match.group(1), body))
                    return
                feedback_match = re.fullmatch(r"/api/tasks/([0-9a-f-]{36})/feedback", route.path)
                if feedback_match:
                    self._json(200, application.task_feedback(account, feedback_match.group(1), body))
                    return
                continuation_match = re.fullmatch(
                    r"/api/tasks/([0-9a-f-]{36})/continue",
                    route.path,
                )
                if continuation_match:
                    self._json(
                        200,
                        application.continue_task(
                            account,
                            continuation_match.group(1),
                        ),
                    )
                    return
                artifact_reissue_match = re.fullmatch(
                    r"/api/tasks/([0-9a-f-]{36})/artifacts/"
                    r"([0-9a-f-]{36})/reissue",
                    route.path,
                )
                if artifact_reissue_match:
                    self._json(
                        200,
                        application.reissue_artifact(
                            account,
                            task_id=artifact_reissue_match.group(1),
                            artifact_id=artifact_reissue_match.group(2),
                        ),
                    )
                    return
                dispatch_cancel_match = re.fullmatch(
                    r"/api/chat/dispatches/([0-9a-f-]{36})/(cancel|stop-generation)",
                    route.path,
                )
                if dispatch_cancel_match:
                    if dispatch_cancel_match.group(2) == "stop-generation":
                        if body != {}:
                            raise ValueError("停止回复只接受原请求编号。")
                        self._json(200, application.stop_chat_generation(account, dispatch_cancel_match.group(1)))
                        return
                    self._json(
                        200,
                        application.cancel_chat_dispatch(
                            account,
                            dispatch_cancel_match.group(1),
                        ),
                    )
                    return
                if route.path == "/api/chat/send":
                    if body.get('skillTrial') is not None:
                        raise ValueError('短试用请使用专用入口 /api/skill-trials/send-stream')
                    result = application.send_chat(
                        account,
                        message=_required_string(body, "message"),
                        idempotency_key=_optional_string(
                            body,
                            "idempotencyKey",
                        ),
                        attachments=body.get("attachments"),
                        **_chat_host_selection(body),
                    )
                    self._json(
                        202,
                        {
                            "status": result.status,
                            "runId": result.run_id,
                        },
                    )
                    return
                if route.path == "/api/skill-trials/send-stream":
                    if body.get('skillTrial') is None:
                        raise ValueError('短试用需要草稿、修订和模式')
                    self._chat_send_stream(account, body)
                    return
                if route.path == "/api/chat/send-stream":
                    if body.get('skillTrial') is not None:
                        raise ValueError('短试用请使用专用入口 /api/skill-trials/send-stream')
                    self._chat_send_stream(account, body)
                    return
                self._json(404, {"error": {"code": "NOT_FOUND"}})
            except Exception as exc:
                self._handle_error(exc)

        def _complete_enrollment(self) -> None:
            enrollment = self._cookie(ENROLLMENT_COOKIE)
            if not enrollment:
                self._json(
                    409,
                    {"error": {"code": "ENROLLMENT_NOT_STARTED"}},
                )
                return
            try:
                body = self._read_json()
                result = application.complete_enrollment(
                    enrollment_token=enrollment,
                    username=_required_string(body, "username"),
                    password=_required_string(body, "password"),
                )
            except Exception as exc:
                self._handle_error(exc)
                return
            self._json(
                201,
                {
                    "authenticated": True,
                    "account": result["account"],
                },
                session=result["session"],
                clear_enrollment=True,
            )

        def _login(self, limiter: _RateLimiter) -> None:
            key = self.client_address[0]
            if not limiter.allowed(key):
                self._json(
                    429,
                    {"error": {"code": "LOGIN_RATE_LIMITED"}},
                )
                return
            try:
                body = self._read_json()
                result = application.login(
                    username=_required_string(body, "username"),
                    password=_required_string(body, "password"),
                )
            except Exception as exc:
                limiter.fail(key)
                self._handle_error(exc)
                return
            if result is None:
                limiter.fail(key)
                self._json(
                    401,
                    {"error": {"code": "LOGIN_FAILED"}},
                )
                return
            limiter.success(key)
            self._json(
                200,
                {
                    "authenticated": True,
                    "account": result["account"],
                },
                session=result["session"],
            )

        def _session(self, *, require_csrf: bool = False, touch: bool = True) -> dict | None:
            csrf_token = (
                self.headers.get("X-AgentBridge-CSRF")
                if require_csrf
                else None
            )
            if require_csrf and not csrf_token:
                return None
            return application.session(
                self._cookie(SESSION_COOKIE),
                csrf_token=csrf_token, touch=touch,
            )

        def _authenticate(self, *, require_csrf: bool = False, touch: bool = True) -> dict | None:
            account = self._session(require_csrf=require_csrf, touch=touch)
            if account is None:
                self._json(
                    401,
                    {"error": {"code": "AUTHENTICATION_REQUIRED"}},
                )
            return account

        @_bounded_user_stream
        def _event_stream(self, account: dict, *, after_event_id: str | None) -> None:
            cursor = after_event_id or application.event_cursor(account)
            # Reject an invalid or foreign cursor before writing SSE headers.
            application.list_events(account, after_event_id=cursor, limit=1)
            self._durable_stream(account, cursor=cursor, timeline=False, announce=not after_event_id)

        @_bounded_user_stream
        def _timeline_stream(self, account: dict, *, after_sequence: int | None) -> None:
            cursor = max(int(after_sequence), 0) if after_sequence is not None else application.timeline_cursor(account)
            self._durable_stream(account, cursor=cursor, timeline=True, announce=after_sequence is None)

        def _stream_session_matches(self, original: dict, session_token: str | None) -> bool:
            current = application.session(session_token, touch=False)
            if current is None or any(current.get(key) != original.get(key) for key in
                    ("account_id", "user_subject", "endpoint_id", "endpoint_key", "openclaw_session_key")):
                return False
            pinned = original.get("_workspace_view_instance")
            if pinned:
                return application.store.view_instance_id({**current, "_workspace_view_instance": pinned}) == pinned
            endpoint_id = current.get("endpoint_id")
            if endpoint_id:
                try:
                    endpoint = application.service.tasks.get_endpoint(endpoint_id, user_subject=current["user_subject"])
                except (KeyError, RuntimeError):
                    return False
                if (endpoint["state"] != "active" or endpoint["endpoint_key"] != current.get("endpoint_key")
                        or endpoint["agent_host"] != "openclaw" or endpoint["client_type"] != "web"
                        or endpoint["account_id"] != current.get("account_id")
                        or endpoint["external_subject"] != current.get("account_id")
                        or endpoint["conversation_ref"] != current.get("openclaw_session_key")):
                    return False
                return True
            return False

        def _durable_stream(self, account: dict, *, cursor, timeline: bool, announce: bool) -> None:
            session_token = self._cookie(SESSION_COOKIE)
            if not self._stream_session_matches(account, session_token):
                self._json(401, {"error": {"code": "AUTHENTICATION_REQUIRED"}})
                self.close_connection = True
                return
            if peer_disconnected(self.connection):
                self.close_connection = True
                return
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self._security_headers()
            self.end_headers()
            namespace = application.service.tasks.db_path
            subject = account["user_subject"]
            deadline = time.monotonic() + WORKSPACE_STREAM_LIFETIME_SECONDS
            next_recheck = 0.0
            next_heartbeat = time.monotonic() + WORKSPACE_STREAM_HEARTBEAT_SECONDS
            wake_version = current_version(namespace, user_subject=subject)

            def emit(event, payload, *, event_id=None):
                wire = (f"id: {event_id}\n" if event_id is not None else "") + f"event: {event}\n"
                wire += "data: " + json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n\n"
                self.wfile.write(wire.encode("utf-8"))

            try:
                if announce:
                    if not self._stream_session_matches(account, session_token):
                        return
                    emit("cursor", {"ready": True}, event_id=cursor)
                    self.wfile.flush()
                while time.monotonic() < deadline:
                    if peer_disconnected(self.connection):
                        return
                    now = time.monotonic()
                    latest_wake = current_version(namespace, user_subject=subject)
                    if now >= next_recheck or latest_wake != wake_version:
                        # Capture the hint before querying the ledger. A commit
                        # during that read is either included or wakes the next
                        # read; no SQLite connection survives the wait below.
                        wake_version = latest_wake
                        if not self._stream_session_matches(account, session_token):
                            return
                        entries = (application.list_timeline(account, after_sequence=cursor, limit=100)
                                   if timeline else application.list_events(account, after_event_id=cursor, limit=100))
                        if entries and not self._stream_session_matches(account, session_token):
                            return
                        for entry in entries:
                            cursor = int(entry["sequence"]) if timeline else entry["event_id"]
                            emit("timeline" if timeline else "task", entry, event_id=cursor)
                        if entries:
                            self.wfile.flush()
                        next_recheck = time.monotonic() + (0.0 if len(entries) == 100 else WORKSPACE_STREAM_RECHECK_SECONDS)
                        if len(entries) == 100:
                            continue
                    now = time.monotonic()
                    if now >= next_heartbeat:
                        if not self._stream_session_matches(account, session_token):
                            return
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                        next_heartbeat = time.monotonic() + WORKSPACE_STREAM_HEARTBEAT_SECONDS
                    wait = min(WORKSPACE_STREAM_PEER_CHECK_SECONDS, next_recheck - now,
                               next_heartbeat - now, deadline - now)
                    wait_for_change(namespace, user_subject=subject, after_version=wake_version, timeout=max(0.0, wait))
                if self._stream_session_matches(account, session_token) and not peer_disconnected(self.connection):
                    emit("reconnect", {"planned": True}, event_id=cursor)
                    self.wfile.flush()
            except _CLIENT_DISCONNECT_ERRORS:
                return
            except (KeyError, PermissionError, ValueError, RuntimeError, sqlite3.Error):
                # Headers have already been sent: never append a second HTTP
                # response or expose internal messages to a live event stream.
                return

        def _conversation_stream(
            self,
            account: dict,
            *,
            known_revision: str | None = None,
            known_activity: str | None = None,
            web_page: str | None = None,
        ) -> None:
            subject = account["user_subject"]
            if not self.server.acquire_head_stream(subject):
                try:
                    self._json(429, {"error": {"code": "HEAD_STREAM_LIMIT_REACHED"}})
                except _CLIENT_DISCONNECT_ERRORS:
                    pass
                return
            try:
                session_token = self._cookie(SESSION_COOKIE)
                self.close_connection = True
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.send_header("X-Accel-Buffering", "no")
                self._security_headers()
                self.end_headers()
                self.wfile.write(b"retry: 1000\n\n")
                self.wfile.flush()
                from agentbridge.core import conversations as conv_mod, conversation_heads as heads_mod
                namespace = application.store.db_path
                deadline = time.monotonic() + WORKSPACE_STREAM_LIFETIME_SECONDS
                next_recheck = 0.0
                next_heartbeat = time.monotonic() + WORKSPACE_STREAM_HEARTBEAT_SECONDS
                wake_version = current_version(namespace, user_subject=subject, topic="conversation")
                last_state: tuple | None = None
                if known_revision and known_revision.isdigit():
                    last_state = (int(known_revision), None, None, None, known_activity or None)
                first_emit = True
                while time.monotonic() < deadline:
                    if peer_disconnected(self.connection):
                        return
                    now = time.monotonic()
                    latest_wake = current_version(namespace, user_subject=subject, topic="conversation")
                    if now >= next_recheck or latest_wake != wake_version:
                        wake_version = latest_wake
                        if not self._stream_session_matches(account, session_token):
                            return
                        if web_page and re.fullmatch(r"[0-9a-f-]{36}", web_page):
                            head = conv_mod.workspace(
                                application.store,
                                account,
                                {"desktop": 1, "action": "selection", "webPage": web_page},
                                service=application.service,
                            )
                        else:
                            with application.store._connect() as db:
                                db.execute("BEGIN")
                                head = heads_mod.selection(db, subject, conv_mod.endpoints(db, subject))
                        state_key = (
                            head.get("revision"),
                            head.get("activeId"),
                            head.get("epoch"),
                            head.get("access"),
                            head.get("activity"),
                        )
                        if first_emit or state_key != last_state:
                            # Emit full state on first tick unless client already matches exactly.
                            if not first_emit or (
                                last_state is None
                                or head.get("revision") != last_state[0]
                                or head.get("activity") != last_state[4]
                            ):
                                payload = json.dumps(head, ensure_ascii=False, separators=(",", ":"))
                                self.wfile.write(f"event: head\ndata: {payload}\n\n".encode("utf-8"))
                                self.wfile.flush()
                            last_state = state_key
                            first_emit = False
                        next_recheck = time.monotonic() + 15.0
                    now = time.monotonic()
                    if now >= next_heartbeat:
                        if not self._stream_session_matches(account, session_token):
                            return
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                        next_heartbeat = time.monotonic() + WORKSPACE_STREAM_HEARTBEAT_SECONDS
                    wait = min(
                        WORKSPACE_STREAM_PEER_CHECK_SECONDS,
                        next_recheck - now,
                        next_heartbeat - now,
                        deadline - now,
                    )
                    wait_for_change(
                        namespace,
                        user_subject=subject,
                        topic="conversation",
                        after_version=wake_version,
                        timeout=max(0.0, wait),
                    )
                if self._stream_session_matches(account, session_token) and not peer_disconnected(self.connection):
                    self.wfile.write(b"event: reconnect\ndata: {\"planned\":true}\n\n")
                    self.wfile.flush()
            except _CLIENT_DISCONNECT_ERRORS:
                return
            except (KeyError, PermissionError, ValueError, RuntimeError, sqlite3.Error):
                return
            finally:
                self.server.release_head_stream(subject)

        @_bounded_user_stream
        def _chat_send_stream(self, account: dict, body: dict) -> None:
            message = _required_string(body, "message")
            idempotency_key = _optional_string(body, "idempotencyKey")
            # Validation and durable acceptance can fail before an SSE response
            # exists. Let do_POST return its normal JSON error in that case.
            stream = application.send_chat_stream(
                account,
                message=message,
                idempotency_key=idempotency_key,
                attachments=body.get("attachments"),
                skill_trial=body.get("skillTrial"),
                **_chat_host_selection(body),
            )
            try:
                self.close_connection = True
                self.send_response(200)
                self.send_header(
                    "Content-Type",
                    "text/event-stream; charset=utf-8",
                )
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.send_header("X-Accel-Buffering", "no")
                self._security_headers()
                self.end_headers()
                self.wfile.write(b"retry: 1000\n\n")
                self.wfile.flush()
                for item in stream:
                    event_name = {
                        "accepted": "accepted",
                        "chat": "chat",
                    }.get(item.get("type"), "progress")
                    payload = json.dumps(
                        item,
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    self.wfile.write(
                        (
                            f"event: {event_name}\n"
                            f"data: {payload}\n\n"
                        ).encode("utf-8")
                    )
                    self.wfile.flush()
                self.wfile.write(b": keepalive\n\n")
                self.wfile.flush()
            except _CLIENT_DISCONNECT_ERRORS:
                return
            except Exception as exc:
                # Once headers are sent, a second HTTP/JSON response would be
                # swallowed by the SSE parser. Always finish with an SSE error.
                payload = json.dumps(
                    _public_gateway_stream_error(exc)
                    if isinstance(exc, GatewayRequestError)
                    else {"code": "WORKSPACE_STREAM_FAILED", "safeToRetry": False},
                    separators=(",", ":"),
                )
                try:
                    self.wfile.write(
                        (
                            "event: stream-error\n"
                            f"data: {payload}\n\n"
                        ).encode("utf-8")
                    )
                    self.wfile.flush()
                except _CLIENT_DISCONNECT_ERRORS:
                    return
            finally:
                close = getattr(stream, "close", None)
                if callable(close):
                    close()

        def _read_json(
            self,
            *,
            max_bytes: int = MAX_BODY_BYTES,
        ) -> dict[str, Any]:
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError as exc:
                raise ValueError("invalid request body length") from exc
            if length <= 0 or length > max_bytes:
                raise ValueError("invalid request body length")
            try:
                value = json.loads(self.rfile.read(length))
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise ValueError("request body must be valid JSON") from exc
            if not isinstance(value, dict):
                raise ValueError("request body must be a JSON object")
            return value

        def _cookie(self, name: str) -> str | None:
            cookie = SimpleCookie()
            try:
                cookie.load(self.headers.get("Cookie") or "")
            except Exception:
                return None
            morsel = cookie.get(name)
            return morsel.value if morsel else None

        def _host_allowed(self) -> bool:
            host = (self.headers.get("Host") or "").split(":", 1)[0].lower()
            return host == allowed_host

        def _origin_allowed(self, expected_origin: str) -> bool:
            return (self.headers.get("Origin") or "").lower() == expected_origin

        def _static(self, relative: str) -> None:
            if (
                not relative
                or ".." in relative
                or relative.startswith(("/", "\\"))
            ):
                self._json(404, {"error": {"code": "NOT_FOUND"}})
                return
            path = (STATIC_ROOT / relative).resolve()
            try:
                path.relative_to(STATIC_ROOT.resolve())
                body = path.read_bytes()
            except (ValueError, OSError):
                self._json(404, {"error": {"code": "NOT_FOUND"}})
                return
            if path.name in {"index.html", "original.html"}:
                body = body.replace(
                    ASSET_VERSION_PLACEHOLDER.encode("ascii"),
                    asset_version.encode("ascii"),
                )
            self.send_response(200)
            self.send_header(
                "Content-Type",
                ("text/javascript" if path.suffix == ".mjs" else mimetypes.guess_type(path.name)[0])
                or "application/octet-stream",
            )
            self.send_header("Content-Length", str(len(body)))
            self.send_header(
                "Cache-Control",
                (
                    "no-store"
                    if path.name in {"index.html", "original.html"} or path.suffix == ".mjs"
                    else "public, max-age=31536000, immutable"
                ),
            )
            self._security_headers()
            self.end_headers()
            self.wfile.write(body)

        def _download(self, attachment: dict, *, inline_image=False) -> None:
            body = attachment["body"]
            filename = str(attachment["filename"])
            ascii_name = re.sub(r"[^A-Za-z0-9._-]+", "_", filename).strip("._")
            if not ascii_name:
                ascii_name = "image"
            encoded_name = quote(filename, safe="")
            disposition = "inline" if inline_image and attachment["content_type"] in {"image/jpeg", "image/png", "image/webp"} else "attachment"
            self.send_response(200)
            self.send_header("Content-Type", attachment["content_type"])
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "private, no-store")
            self.send_header(
                "Content-Disposition",
                (
                    f'{disposition}; filename="{ascii_name}"; '
                    f"filename*=UTF-8''{encoded_name}"
                ),
            )
            self._security_headers()
            self.end_headers()
            self.wfile.write(body)

        def _json(
            self,
            status: int,
            payload: dict,
            *,
            session: dict | None = None,
            enrollment_token: str | None = None,
            clear: bool = False,
            clear_enrollment: bool = False,
        ) -> None:
            body = json.dumps(
                payload,
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if session is not None:
                self._set_cookie(
                    SESSION_COOKIE,
                    session["session_token"],
                    http_only=True,
                    max_age=30 * 24 * 3600,
                )
                self._set_cookie(
                    CSRF_COOKIE,
                    session["csrf_token"],
                    http_only=False,
                    max_age=30 * 24 * 3600,
                )
            if enrollment_token is not None:
                self._set_cookie(
                    ENROLLMENT_COOKIE,
                    enrollment_token,
                    http_only=True,
                    max_age=15 * 60,
                )
            if clear:
                self._set_cookie(SESSION_COOKIE, "", http_only=True, max_age=0)
                self._set_cookie(CSRF_COOKIE, "", http_only=False, max_age=0)
            if clear_enrollment:
                self._set_cookie(
                    ENROLLMENT_COOKIE,
                    "",
                    http_only=True,
                    max_age=0,
                )
            self._security_headers()
            try:
                self.end_headers()
                self.wfile.write(body)
            except _CLIENT_DISCONNECT_ERRORS:
                # The request is complete. Never attempt a second response on this socket.
                self.close_connection = True

        def _set_cookie(
            self,
            name: str,
            value: str,
            *,
            http_only: bool,
            max_age: int,
        ) -> None:
            parts = [
                f"{name}={value}",
                "Path=/",
                f"Max-Age={max_age}",
                "SameSite=Strict",
            ]
            if config.secure_cookie:
                parts.append("Secure")
            if http_only:
                parts.append("HttpOnly")
            self.send_header("Set-Cookie", "; ".join(parts))

        def _security_headers(self) -> None:
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header(
                "Permissions-Policy",
                "camera=(), microphone=(), geolocation=()",
            )
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; base-uri 'none'; frame-ancestors 'none'; "
                f"form-action 'self'; img-src {image_sources}; "
                "style-src 'self'; script-src 'self'; connect-src 'self'",
            )
            if config.secure_cookie:
                self.send_header(
                    "Strict-Transport-Security",
                    "max-age=31536000",
                )

        def _handle_error(self, exc: Exception) -> None:
            from agentbridge.core.business_watches import BusinessWatchError
            if isinstance(exc,BusinessWatchError):
                self._json(exc.status,{'error':{'code':exc.code,'message':str(exc)}})
                return
            from agentbridge.core.oa_history_queries import OaHistoryQueryError
            if isinstance(exc, OaHistoryQueryError):
                self._json(exc.status, {"error": {"code": exc.code, "message": str(exc)}})
                return
            from agentbridge.core.user_grants import UserGrantConflict
            from agentbridge.core.skill_workbench import TaskFeedbackError
            from agentbridge.core.actionable_results import ActionableResultError
            from agentbridge.core.oa_pending_recovery import OaPendingRecoveryError
            if isinstance(exc, OaPendingRecoveryError):
                self._json(getattr(exc, "status", 409), {"error": {"code": exc.code, "message": str(exc)}})
                return
            if isinstance(exc, ActionableResultError):
                self._json(getattr(exc, "status", 409), {"error": {"code": exc.code, "message": str(exc)}})
                return
            if isinstance(exc, TaskFeedbackError):
                payload = {"error": {"code": exc.code, "message": str(exc)}}
                if exc.feedback is not None:
                    payload["feedback"] = exc.feedback
                self._json(409, payload)
                return
            from agentbridge.workspace.host_instances import HostInstanceConflict
            if isinstance(exc, HostInstanceConflict):
                self._json(409, {"error": {"code": "HOST_REVISION_CONFLICT", "message": str(exc)}})
                return
            if isinstance(exc, UserGrantConflict):
                self._json(409, {"error": {"code": "REVISION_CONFLICT", "message": str(exc)}})
                return
            if isinstance(exc, KeyError):
                self._json(404, {"error": {"code": "NOT_FOUND", "message": "记录不存在或不可访问"}})
                return
            if isinstance(exc, GatewayRequestError):
                status = (
                    503
                    if exc.code.startswith(("GATEWAY_", "WEBSOCKET_"))
                    else 502
                )
                self._json(
                    status,
                    {
                        "error": {
                            "code": exc.code,
                            "message": str(exc),
                        }
                    },
                )
                return
            if isinstance(exc, TaskNotFound):
                self._json(404, {"error": {"code": "TASK_NOT_FOUND"}})
                return
            if isinstance(exc, WorkspaceConflictError):
                conflict_code = str(exc)
                if conflict_code not in {
                    "CONVERSATION_CHANGED",
                    "IDEMPOTENCY_PAYLOAD_MISMATCH",
                    "WORKSPACE_HOST_QUEUE_CONVERSATION_LIMIT",
                    "WORKSPACE_HOST_QUEUE_USER_LIMIT",
                    "HOST_DISPATCH_CANCEL_NOT_ALLOWED",
                    "HOST_DISPATCH_CLAIM_LOST",
                    "HOST_ACCEPT_DUPLICATE_RUN_VIOLATION",
                }:
                    conflict_code = "WORKSPACE_CONFLICT"
                self._json(
                    409,
                    {
                        "error": {
                            "code": conflict_code,
                            "message": str(exc),
                        }
                    },
                )
                return
            if isinstance(exc, WorkspaceLinkError):
                self._json(
                    409,
                    {
                        "error": {
                            "code": "WORKSPACE_LINK_INVALID",
                            "message": str(exc),
                        }
                    },
                )
                return
            if isinstance(exc, WorkspaceArtifactError):
                self._json(
                    409,
                    {
                        "error": {
                            "code": exc.code,
                            "message": str(exc),
                        }
                    },
                )
                return
            if isinstance(exc, (ValueError, PermissionError)):
                self._json(
                    400 if isinstance(exc, ValueError) else 403,
                    {
                        "error": {
                            "code": (
                                "INVALID_REQUEST"
                                if isinstance(exc, ValueError)
                                else "FORBIDDEN"
                            ),
                            "message": str(exc),
                        }
                    },
                )
                return
            self._json(
                500,
                {"error": {"code": "WORKSPACE_INTERNAL_ERROR"}},
            )

    server = WorkspaceHTTPServer(
        (config.host, config.port),
        WorkspaceRequestHandler,
    )
    server.workbench_application = application
    if config.tls_cert and config.tls_key:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(config.tls_cert, config.tls_key)
        server.enable_tls(context)
    return server


_PUBLIC_GATEWAY_DETAIL_KEYS = {
    "abortPurpose",
    "abortRequested",
    "aborted",
    "accepted",
    "acceptedElapsedMs",
    "firstProgressElapsedMs",
    "hadProgress",
    "hadToolActivity",
    "promptObserved",
    "recoveryAttempt",
    "recoveryUsed",
    "stage",
}


def _public_gateway_stream_error(error: GatewayRequestError) -> dict[str, Any]:
    details: dict[str, Any] = {}
    for key in _PUBLIC_GATEWAY_DETAIL_KEYS:
        value = error.details.get(key)
        if isinstance(value, bool) or isinstance(value, int):
            details[key] = value
        elif isinstance(value, str):
            details[key] = value[:80]
    safe_to_retry = error.details.get("safeToRetry") is True
    if (
        error.code
        in {
            "GATEWAY_RUN_TIMEOUT_ABORTED",
            "GATEWAY_START_STALLED_ABORTED",
        }
        and details.get("aborted") is True
        and details.get("hadToolActivity") is not True
    ):
        safe_to_retry = True
    return {
        "code": error.code,
        "safeToRetry": safe_to_retry,
        **({"details": details} if details else {}),
    }


def _chat_host_selection(body: dict) -> dict:
    choice = {"skill_choice": body["skillChoice"]} if "skillChoice" in body else {}
    if "conversation" in body:
        if not isinstance(body["conversation"], dict):
            raise ValueError("会话参数不正确。")
        choice["conversation"] = body["conversation"]
    if "continuationTaskId" in body:
        if "skill_choice" in choice:
            raise ValueError("继续原任务时不能更换助手。")
        key = _required_string(body, "continuationTaskId")
        if not re.fullmatch(r"[0-9a-f-]{36}", key) or {"instanceId", "expectedRevision"} & body.keys():
            raise ValueError("原任务标识无效。")
        return {"continuation_task_id": key, **choice}
    if not ({"instanceId", "expectedRevision"} & body.keys()):
        return choice
    instance_id = _required_string(body, "instanceId")
    revision = body.get("expectedRevision")
    if type(revision) is not int or revision < 0:
        raise ValueError("请选择实例，并提供当前设置版本。")
    return {"instance_id": instance_id, "expected_revision": revision, **choice}


def _required_string(body: dict, name: str) -> str:
    value = body.get(name)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} is required")
    return value.strip()


def _optional_string(body: dict, name: str) -> str | None:
    value = body.get(name)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    return value.strip() or None


def _query_value(query: dict[str, list[str]], name: str) -> str | None:
    values = query.get(name)
    return values[0].strip() if values and values[0].strip() else None


def _query_int(
    query: dict[str, list[str]],
    name: str,
    default: int,
) -> int:
    value = _query_value(query, name)
    if value is None:
        return default
    try:
        return int(value)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc


def _query_bool(
    query: dict[str, list[str]],
    name: str,
    default: bool,
) -> bool:
    value = _query_value(query, name)
    if value is None:
        return default
    if value.lower() in {"1", "true", "yes"}:
        return True
    if value.lower() in {"0", "false", "no"}:
        return False
    raise ValueError(f"{name} must be a boolean")
