"""Isolated I06 worker. No host action, production route, poller or scheduler.

The central caller supplies a separate, revocable approval and an authenticated
origin transport. Neither is a prompt field. The encrypted job lives with the
original turn so deletion also destroys its only execution authority.
"""
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime
import json
import math
import re
from time import time
from uuid import uuid4

from . import conversation_context as context, conversation_decisions as decisions
from . import conversation_heads as heads
from . import conversation_presentation as presentation, conversation_tool_catalog as catalog
from . import conversation_tool_field as field_reads
from . import conversation_tool_store as store, conversation_tools as tools
from . import conversation_turns as turns, conversations as conv
from .conversation_controls import enabled
from .store_transactions import store_transaction

_READ = "smartlight_rtu_status_list"
_REQUEST = re.compile(
    r"(?:请)?连续只读分析[，。,:：；;\n]\s*(?:允许|同意|可以)(?:转到?|在)?后台(?:继续)?(?:处理|执行|分析)?"
    r"[，。,:：；;\n]\s*(?:请)?查(?:询)?智慧照明\s*RTU\s*状态列表的?前\s*([2-9]|10)\s*页"
    r"[，,。]\s*每页\s*([1-9]|[1-4][0-9]|50)\s*条[，,。]\s*只(?:统计|汇总)(?:实际)?返回(?:的)?条数[。！!]?",
    re.IGNORECASE,
)
_LEASE_SECONDS = 30


@dataclass(frozen=True)
class Approval:
    subject: str
    endpoint: str
    route_hash: str
    until: float


@dataclass(frozen=True)
class Lease:
    turn: str
    secret: str = field(repr=False)


@dataclass(frozen=True)
class Origin:
    task: str
    turn: str
    subject: str
    conversation: str
    epoch: int
    endpoint: str
    generation: str
    channel: str
    host: str
    instance: str


@dataclass(frozen=True)
class Receipt:
    origin: Origin
    attempt: str
    body_hash: str
    visible_id: int
    complete: bool


def _require(valid):
    if not valid:
        raise PermissionError("只读后台任务未获准或已失效")


def _get(db, service, turn):
    row = db.execute("""SELECT t.*, json_extract(c.options,'$.readOnlyJob') AS job, c.version
        FROM conversation_turns t JOIN conversation_turn_contexts c ON c.turn=t.id WHERE t.id=?""",
        (turn,)).fetchone()
    _require(row)
    job = None
    if row["job"] is not None:
        job = store.unseal(service, dict(turn="job/" + turn, sealed=bytes.fromhex(row["job"])))
    return row, job


def _put(db, service, row, job):
    value = store.seal(service, "job/" + row["id"], job).hex()
    changed = db.execute("""UPDATE conversation_turn_contexts SET options=json_set(options,'$.readOnlyJob',?)
        WHERE turn=? AND json_extract(options,'$.readOnlyJob') IS ?""", (value, row["id"], row["job"]))
    _require(changed.rowcount == 1)


def _settled(output, page, size):
    _require(output.get("status") == "succeeded")
    result = output["result"]
    items = result.get("items")
    _require(type(result.get("page")) is int and result["page"] == page
             and type(result.get("size")) is int and result["size"] == size
             and isinstance(items, list) and len(items) <= size
             and all(isinstance(item, dict) for item in items))
    return dict(page=page, count=len(items), digest=catalog.digest(output))


def _checkpoint(db, row, state, job):
    """Reconcile the whole settled group against the original ordered plan."""
    calls = db.execute("SELECT * FROM conversation_tool_calls WHERE turn=? ORDER BY ordinal", (row["id"],)).fetchall()
    known = state["analysis"]["known"]
    _require(0 < len(calls) == len(known) < job["pages"])
    for page, call in enumerate(calls, 1):
        key = catalog.digest([_READ, dict(page=page, size=job["size"])])
        _require(call["step"] == 1 and call["ordinal"] == page - 1 and call["name"] == _READ
                 and call["state"] == "done" and call["input_hash"] == key and key in known)
        result = _settled(json.loads(state["refs"][known[key]]), page, job["size"])
        _require(result["digest"] == call["result_hash"])
        job["results"].append(result)


def _deadline(db, row, until):
    cutoff = min(row["deadline"], until)
    if row["channel"] == "web":
        dispatch = db.execute("""SELECT deadline_at, state, accepted_run_id FROM agent_host_dispatches
            WHERE dispatch_id=? AND user_subject=? AND origin_endpoint_id=?""",
            (row["dispatch"], row["subject"], row["endpoint"])).fetchone()
        _require(dispatch and dispatch["accepted_run_id"] == row["run"]
                 and dispatch["state"] in ("dispatching", "accepted", "completed"))
        cutoff = min(cutoff, datetime.fromisoformat(dispatch["deadline_at"].replace("Z", "+00:00")).timestamp())
    return cutoff


class Background:
    """Trusted central API. Approval and send must come from the isolated operator."""

    def __init__(self, service, approval, send):
        self.service, self.approval, self.send = service, approval, send

    def _scope(self, db, row, record, host, task):
        permit = self.approval()
        tid, subject, endpoint = row["id"], row["subject"], row["endpoint"]
        _require(enabled("presentation-use") and enabled("derived-read")
                 and isinstance(permit, Approval) and permit.subject == subject and permit.endpoint == endpoint
                 and record and permit.route_hash == record["route_hash"]
                 and type(permit.until) in (float, int) and math.isfinite(permit.until))
        rules = [r for r in catalog.approved(subject, host) if catalog.digest(r) == permit.route_hash]
        _require(len(rules) == 1 and rules[0].get("links") and rules[0].get("smartlight")
                 and rules[0]["channel"] == row["channel"])
        routes = conv.endpoints(db, subject)
        endpoint_info = routes.get(endpoint)
        _require(endpoint_info and endpoint_info["instanceId"] == row["instance"]
                 and endpoint_info["hostType"] == row["host"] == host["agentHost"]
                 and endpoint_info["channel"] == row["channel"]
                 and turns._current(db, row, routes, service=self.service))
        surface = "web" if row["channel"] == "web" else endpoint
        _require(conv.cursor(db, subject, surface)["active"] == row["conversation"]
                 and not (row["channel"] == "telegram" and heads.paused(db, subject, endpoint))
                 and db.execute("SELECT 1 FROM conversation_directory WHERE conversation=? AND archived=0",
                                (row["conversation"],)).fetchone())
        token = endpoint_info["credential"]
        catalog.verify(self.service, subject, host, token)
        index = catalog.definitions(self.service, subject, token, rules[0])
        _require(record["revision"] == catalog.revision(self.service, subject, token, rules[0], index)
                 and any(tool["name"] == _READ for tool in index))
        binding = field_reads._binding(self.service, subject, token, "smartlight")
        _require(binding.session and binding.state == "active" and binding.expected
                 and binding.principal == binding.expected)
        pin = "smartlight:" + binding.stamp()
        origin = Origin(task, tid, subject, row["conversation"], row["epoch"], endpoint,
                        endpoint_info["generation"], row["channel"], row["host"], row["instance"])
        _require(row["input_hash"] == turns._hash(row["prompt"]))
        hard_stop = _deadline(db, row, permit.until)
        _require(time() < hard_stop)
        stamp = catalog.digest([asdict(permit), row["created"], row["input_hash"], row["run"], row["deadline"],
                                row["dispatch"], row["cursor_revision"], record["owner_hash"], record["revision"],
                                endpoint_info["key"], endpoint_info.get("routeRef")])
        return dict(origin=asdict(origin), host=host, pin=pin, stop=hard_stop, stamp=stamp), token

    def _front(self, db, turn, snapshot, *, initial):
        row, job = _get(db, self.service, turn)
        record = store.run(db, turn)
        _require(row["state"] == "running" and row["snapshot"] == snapshot and row["attempt"] == int(not initial)
                 and record and record["phase"] == "ready" and record["step"] == row["attempt"] + 1
                 and (job is None if initial else job and job["phase"] == "admitted"))
        for table in ("media_origins", "media_refs", "media_uses", "media_consents", "task_turns",
                      "dependencies", "tool_links", "tool_files"):
            _require(not db.execute(f"SELECT 1 FROM conversation_{table} WHERE turn=?", (turn,)).fetchone())
        host = store.unseal(self.service, record)["binding"]
        task = uuid4().hex if initial else job["scope"]["origin"]["task"]
        scope, token = self._scope(db, row, record, host, task)
        state = tools._active(db, self.service, row, record, host, token)
        _require(state["view"]["prompt"] == row["prompt"] and not state["view"]["history"]
                 and state.get("analysis", {}).get("mode") == "foreground"
                 and _READ in state["analysisTools"] and not state["private"].get("delivery"))
        if initial:
            match = _REQUEST.fullmatch(row["prompt"].strip())
            _require(match and not record["session_pin"] and not state["view"]["groups"])
            job = dict(scope=scope, phase="admitted", pages=int(match[1]), size=int(match[2]), results=[],
                       initial=snapshot)
        else:
            _require(scope == job["scope"] and record["session_pin"] == scope["pin"]
                     and db.execute("""SELECT 1 FROM conversation_tool_steps
                         WHERE turn=? AND step=1 AND state='done' AND snapshot=?""",
                         (turn, job["initial"])).fetchone())
            _checkpoint(db, row, state, job)
        return row, job, record

    def admit(self, turn, snapshot):
        """Central intake only, before the first model check or a downstream call."""
        with store_transaction(self.service.workspace) as db:
            row, job, _ = self._front(db, turn, snapshot, initial=True)
            _put(db, self.service, row, job)

    def handoff(self, turn, snapshot):
        with store_transaction(self.service.workspace) as db:
            row, job, record = self._front(db, turn, snapshot, initial=False)
            text = (f"智慧照明 RTU 状态列表已核对前 {len(job['results'])} 页，"
                    f"后台将继续核对至第 {job['pages']} 页。尚未完成，可取消。")
            evidence = store.evidence(db, record, text)
            _require(time() < job["scope"]["stop"])
            changed = db.execute("""UPDATE conversation_turns SET state='answered',answer=?
                WHERE id=? AND state='running' AND snapshot=? AND deadline>?""", (text, turn, snapshot, time()))
            _require(changed.rowcount == 1)
            db.execute("UPDATE conversation_decisions SET reply_hash=? WHERE turn=?", (decisions.digest(text), turn))
            db.execute("""UPDATE conversation_turn_contexts SET options=json_set(options,'$.toolEvidence',?)
                          WHERE turn=?""", (evidence, turn))
            context.completed(db, row, text)
            version = db.execute("SELECT version FROM conversation_turn_contexts WHERE turn=?", (turn,)).fetchone()[0]
            job.update(phase="queued", evidence=evidence, snapshot=snapshot, version=version)
            _put(db, self.service, row, job)
        return text

    def _authorized(self, db, row, job):
        _require(row["state"] == "answered" and row["snapshot"] == job["snapshot"]
                 and row["version"] == job["version"])
        scope = job["scope"]
        record = store.run(db, row["id"])
        current, token = self._scope(db, row, record, scope["host"], scope["origin"]["task"])
        _require(current == scope and presentation.origin(db, row)
                 and record["session_pin"] == scope["pin"]
                 and store.evidence(db, record, row["answer"]) == job["evidence"])
        return token

    def status(self, turn, credential):
        """An origin may inspect settled progress, never a lease or any row data."""
        with self.service.workspace._connect() as db:
            db.execute("BEGIN")
            row, job = _get(db, self.service, turn)
            _require(job and job["phase"] != "admitted" and self._authorized(db, row, job) == credential)
            phase = job["phase"]
            if time() >= job.get("until", job["scope"]["stop"]):
                if phase in ("reading", "sending"):
                    phase = "unknown"
                elif phase in ("claimed", "ready", "dispatching"):
                    phase = "expired"
            return dict(phase=phase, settled=len(job["results"]), pages=job["pages"], reason=job.get("reason"))

    @contextmanager
    def _active(self, turn, phase, lease=None):
        with store_transaction(self.service.workspace) as db:
            row, job = _get(db, self.service, turn)
            _require(job and job["phase"] == phase)
            if phase != "queued":
                _require(lease and job["lease"] == catalog.digest(lease.secret) and time() < job["until"])
            token = self._authorized(db, row, job)
            if phase == "queued" and row["channel"] == "telegram":
                job["progressMessage"] = db.execute("""SELECT MAX(message_id) FROM conversation_presentations
                    WHERE turn=? AND surface=? AND generation=?""",
                    (turn, row["endpoint"], job["scope"]["origin"]["generation"])).fetchone()[0]
                _require(job["progressMessage"])
            yield job, token
            _require(time() < job["until"])
            _put(db, self.service, row, job)

    def claim(self, turn):
        with self._active(turn, "queued") as (job, _):
            lease = Lease(turn, uuid4().hex)
            job.update(phase="claimed", lease=catalog.digest(lease.secret),
                       until=min(job["scope"]["stop"], time() + _LEASE_SECONDS))
        return lease

    def cancel(self, turn, credential):
        with store_transaction(self.service.workspace) as db:
            row, job = _get(db, self.service, turn)
            _require(job and job["phase"] in ("queued", "claimed", "reading", "ready", "dispatching"))
            endpoint = conv.endpoints(db, row["subject"]).get(row["endpoint"])
            _require(endpoint and endpoint["credential"] == credential
                     and endpoint["generation"] == job["scope"]["origin"]["generation"])
            catalog.verify(self.service, row["subject"], job["scope"]["host"], credential)
            job.update(phase="cancelled")
            _put(db, self.service, row, job)

    def _unknown(self, lease, attempt):
        # Never reacquire a pending read or delivery, including after a crash.
        with store_transaction(self.service.workspace) as db:
            row, job = _get(db, self.service, lease.turn)
            if (job and job.get("attempt") == attempt and job["phase"] in ("reading", "sending", "dispatching")
                    and job.get("lease") == catalog.digest(lease.secret)):
                job.update(phase="unknown")
                _put(db, self.service, row, job)

    def advance(self, lease):
        """Reserve exactly the next page, then release the writer before I/O."""
        attempt = uuid4().hex
        with self._active(lease.turn, "claimed", lease) as (job, token):
            page, size = len(job["results"]) + 1, job["size"]
            _require(page <= job["pages"])
            origin = job["scope"]["origin"]
            run = dict(subject=origin["subject"], endpoint=origin["endpoint"], run=origin["task"])
            args = dict(page=page, size=size)
            job.update(phase="reading", attempt=attempt)
        try:
            output = field_reads.execute(self.service, job["scope"]["host"], token, run,
                                         dict(private={}), _READ, args, attempt)
            with self._active(lease.turn, "reading", lease) as (current, _):
                _require(current["attempt"] == attempt)
                if output.get("status") != "succeeded":
                    current.update(phase="stopped", reason="login" if output.get("status") == "login_required"
                                   else "unavailable")
                else:
                    current["results"].append(_settled(output, page, size))
                    current.update(phase="ready" if page == current["pages"] else "claimed")
            return current["phase"]
        except Exception:
            self._unknown(lease, attempt)
            raise

    def deliver(self, lease):
        """The bound transport takes the body once, only at its actual send boundary."""
        attempt = uuid4().hex
        with self._active(lease.turn, "ready", lease) as (job, _):
            _require(len(job["results"]) == job["pages"])
            origin = Origin(**job["scope"]["origin"])
            job.update(phase="dispatching", attempt=attempt)

        def take():
            with self._active(lease.turn, "dispatching", lease) as (current, _):
                _require(current["attempt"] == attempt)
                count = sum(entry["count"] for entry in current["results"])
                text = (f"智慧照明 RTU 状态列表前 {current['pages']} 页，每页请求 {current['size']} 条，"
                        f"实际合计返回 {count} 条。")
                current.update(phase="sending", body=decisions.digest(text))
            return text

        try:
            receipt = self.send(origin, attempt, take)
            with self._active(lease.turn, "sending", lease) as (current, _):
                _require(isinstance(receipt, Receipt) and receipt.origin == origin
                         and receipt.attempt == current["attempt"] == attempt and receipt.complete is True
                         and receipt.body_hash == current["body"]
                         and type(receipt.visible_id) is int and receipt.visible_id > current.get("progressMessage", 0))
                current.update(phase="delivered", receipt=asdict(receipt), completed=time())
        except Exception:
            self._unknown(lease, attempt)
            raise

    def run(self, turn):
        """One worker invocation, with no polling or recursive new conversation turn."""
        lease = self.claim(turn)
        while (phase := self.advance(lease)) == "claimed":
            pass
        if phase == "ready":
            self.deliver(lease)
            return "delivered"
        return phase
