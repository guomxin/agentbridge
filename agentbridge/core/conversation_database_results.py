"""Bounded, read-only database results. Export handles have a separate lifetime."""
import re
import time

from agentbridge.database.independent import DatabaseRejected, IndependentDatabase
from . import conversation_tool_catalog as catalog, conversation_tool_database as database

_PREFIX = "database:"
_EVIDENCE = {"database.logs.query", "database.logs.content_analyze", database.COMMENTS}
_MAX_BYTES = 256 * 1024


def _source(subject, sid, permission, grant, record):
    return [_PREFIX + sid, permission, grant["revision"], catalog.digest(grant["capabilities"]),
            catalog.digest([subject, sid, record["revision"]])]


def dependencies(service, row, state, token, args, result):
    """Record the exact source, not the credential or a grant inferred from a title."""
    cap = args.get("capability")
    sid = result.get("source_id")
    if (cap not in database.READS or result.get("dry_run") or not isinstance(result.get("rows"), list)
            or result.get("capability") != cap or not sid or sid != args.get("source_id", sid)
            or state.get("confirmedItem")
            or any(state["private"].get(k) for k in ("mediaLookup", "released", "materialReads"))):
        return
    subject = row["subject"]
    runtime = IndependentDatabase(service.home)
    try:
        grant, record = runtime.snapshot(subject, cap, sid)
    except DatabaseRejected:
        raise PermissionError from None
    stamp = database._authority(subject, token, sid, grant, record, database.allowed_capabilities(state))
    if (record["revision"] != result["source_revision"]
            or database._private(state, sid).get("authority") != stamp):
        raise PermissionError
    required = {cap}
    if "has_comments" in args["arguments"]:
        required.add(database.COMMENTS)
    if not required.issubset(grant["capabilities"]):
        raise PermissionError
    return [_source(subject, sid, permission, grant, record) for permission in sorted(required)]


def recheck(service, subject, token, source):
    source_key, permission, *_ = source
    sid = source_key.removeprefix(_PREFIX)
    if permission not in database.READS or not source_key.startswith(_PREFIX):
        raise PermissionError
    database._require(service, subject, token, database.EXECUTE, {})
    try:
        grant, record = IndependentDatabase(service.home).snapshot(subject, permission, sid)
    except DatabaseRejected:
        raise PermissionError from None
    if list(source) != _source(subject, sid, permission, grant, record):
        raise PermissionError
    return "freeSql" if permission == database.FREE else "database"


def _facts(value):
    if isinstance(value, dict):
        return {k: _facts(v) for k, v in value.items()
                if k not in {"comment_scope", "source_url", "queryRef", "reportRef", "next_cursor"}
                and not catalog.statement(k)}
    if isinstance(value, list):
        return [_facts(v) for v in value]
    if isinstance(value, str) and catalog.statement(value):
        return "[已隐藏]"
    return value


def project(output):
    """The adapter already removed SQL and secrets. Keep complete rows within the snapshot budget."""
    value = _facts(output)
    data = value["result"]
    rows = data["rows"]
    data["retrievedRows"] = data["snapshotRows"] = len(rows)
    if len(catalog.encode(value)) <= _MAX_BYTES:
        return value
    data["snapshotTruncated"] = True
    data["rows"] = []
    data.pop("analysis", None)
    room = _MAX_BYTES - len(catalog.encode(value))
    if room < 0:
        return
    for row in rows:
        room -= len(catalog.encode(row)) + 1
        if room < 0:
            break
        data["rows"].append(row)
    data["snapshotRows"] = len(data["rows"])
    return value


def hint(data):
    return {k: data[k] for k in ("source_id", "capability", "source_revision", "queried_at",
                                "offset", "retrievedRows", "snapshotRows", "total_people", "total_groups",
                                "total_matching", "total_columns", "coverage", "snapshotTruncated") if k in data}


def original_rows(db, service, turn):
    """Authenticated workspace-only locations. Never use free SQL rows as evidence locators."""
    from . import conversation_tool_resources as resources, conversations
    from .session_secrets import SessionSecretError
    subject = turn["subject"]
    original = conversations.endpoints(db, subject).get(turn["endpoint"])
    if not original:
        return
    locations = {}
    records = db.execute("""SELECT v.* FROM conversation_result_versions v
        JOIN conversation_tool_calls c USING(turn,call_id)
        WHERE v.turn=? AND v.slot=0 AND v.kind=c.name AND v.kind='database_execute'
          AND v.digest=c.result_hash AND c.state='done' AND v.expires>? ORDER BY c.step,c.ordinal""",
        (turn["id"], time.time()))
    for item in records:
        pair = [item["result_id"], item["version"]]
        sources = resources._sources(db, pair)
        if not sources or not any(s[1] in _EVIDENCE for s in sources):
            continue
        try:
            for source in sources:
                recheck(service, subject, original["credential"], source)
            data = resources._open(service, turn, pair, item, sources)["output"]["result"]
            cap, sid = data["capability"], data["source_id"]
            if cap not in _EVIDENCE:
                continue
            if cap == database.COMMENTS:
                grant = IndependentDatabase(service.home).grants.get(subject, sid)
                if not set(grant["capabilities"]).intersection(_EVIDENCE - {database.COMMENTS}):
                    continue
            for row in data["rows"]:
                if link := _location(data, row):
                    locations.setdefault(catalog.digest(link), link)
        except (SessionSecretError, PermissionError, DatabaseRejected, KeyError, ValueError, TypeError):
            continue
    if locations:
        return list(locations.values())


def _location(data, row):
    comment = data["capability"] == database.COMMENTS
    log_id = str(row.get("work_log_id" if comment else "id"))
    revision = row.get("log_revision_hash" if comment else "source_revision_hash", "")
    if not re.fullmatch("[1-9][0-9]{0,18}", log_id) or not re.fullmatch("[0-9a-f]{64}", revision):
        return
    location = dict(source=data["source_id"], sourceRevision=data["source_revision"], log=log_id, revision=revision,
                    label=str(row.get("source_label") or "日志")[:100])
    if comment:
        cid = str(row.get("id"))
        crev = row.get("source_revision_hash", "")
        if not re.fullmatch("[1-9][0-9]{0,18}", cid) or not re.fullmatch("[0-9a-f]{64}", crev):
            return
        location.update(comment=cid, commentRevision=crev)
    return location
