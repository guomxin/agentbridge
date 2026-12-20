"""Immutable document lineage, typed roots and scoped directory projections."""
import json
import re

from . import conversations as conv
from . import conversation_document_output as output
from .conversation_controls import enabled

_KIND = re.compile(r"通知|邮件|周报|报告|备忘录|备忘|函件|公告|方案")
_VERSION = 1


def classify(text):
    matches = set(_KIND.findall(text))
    return matches.pop() if len(matches) == 1 else None


def bind(db, row, entry, digest):
    kind = None if entry["parent"] else classify(row["prompt"])
    proof = dict(v=_VERSION, kind=kind, signature=conv.digest(
        entry["document"], entry["ordinal"], entry["parent"], digest, kind))
    db.execute("""UPDATE conversation_turn_contexts SET options=json_set(options,'$.documentProof',json(?))
                  WHERE turn=?""", (json.dumps(proof), row["id"]))


def chain(db, row, cache):
    """Validate every edge including roots. Share work only within a read transaction."""
    from .conversation_documents import _digest
    subject, cid, epoch = row["subject"], row["conversation"], row["epoch"]
    key = ("lineage", subject, cid, epoch)
    known = cache.setdefault(key, {})
    current = row["id"]
    child = None
    path = {}
    while current is not None:
        if current in known:
            parent = known[current]
            if not parent or child and not _linked(child, parent):
                return False
            break
        if current in path:
            return False
        item = db.execute("""SELECT t.*,d.ordinal,d.document,d.parent,d.digest,d.state AS version_state,
            json_extract(c.options,'$.documentProof') AS proof, r.source AS ref
            FROM conversation_documents d JOIN conversation_turns t ON t.id=d.turn
            LEFT JOIN conversation_turn_contexts c ON c.turn=d.turn
            LEFT JOIN conversation_references r ON r.turn=d.turn
            WHERE t.id=? AND t.subject=? AND t.conversation=? AND t.epoch=?""",
            (current, subject, cid, epoch)).fetchone()
        if not item:
            if child:
                return False
            # A deleted version must not make a document plain text.
            marker = db.execute("""SELECT 1 FROM conversation_turn_contexts WHERE turn=?
                AND (json_type(options,'$.documentProof') IS NOT NULL
                     OR json_extract(options,'$.decision.isVersion')=1)""", (current,)).fetchone()
            return not marker
        if child and not _linked(child, item):
            return False
        if item["version_state"] == "pending":
            if child or item["state"] != "running":
                return False
        else:
            if (item["state"] != "answered" or item["digest"] != _digest(item)
                    or (item["parent"] is None) != (item["ordinal"] == 1)):
                return False
            if item["proof"]:
                proof = json.loads(item["proof"])
                if proof.get("v") != _VERSION or proof.get("signature") != conv.digest(
                    item["document"], item["ordinal"], item["parent"], item["digest"], proof.get("kind")
                ):
                    return False
        if item["parent"] and item["ref"] != item["parent"]:
            return False
        path[current] = dict(ticket=item["ticket"], document=item["document"], ordinal=item["ordinal"])
        current, child = item["parent"], item
        if current is None and item["version_state"] != "pending":
            from .conversation_document_scope import root
            if not root(db, item, item["document"]):
                return False
    known.update(path)
    return True


def _linked(child, parent):
    return (child["document"] == parent["document"] and child["ordinal"] > parent["ordinal"]
            and child["ticket"] > parent["ticket"])


def title_source(db, row, root):
    """A label is derived metadata. Its authority includes the version that was named."""
    for event in db.execute("""SELECT t.*,json_extract(c.options,'$.namedRoot') AS named
        FROM conversation_turns t JOIN conversation_turn_contexts c ON c.turn=t.id
        WHERE t.conversation=? AND t.subject=? AND t.epoch=? AND t.ticket<? AND t.state='answered'
        AND json_extract(c.options,'$.namedRoot')=? ORDER BY t.ticket DESC LIMIT 1""",
        (row["conversation"], row["subject"], row["epoch"], row["ticket"], root)):
        return event
    return None


def naming(db, row, root):
    db.execute("""UPDATE conversation_turn_contexts SET options=json_set(options,'$.namedRoot',?)
                WHERE turn=?""", (root, row["id"]))


def save_page(db, row, text, entries, tickets, heads, before):
    data = dict(entries=entries, tickets=tickets, heads=heads, before=before, content=conv.digest(text))
    data["signature"] = conv.digest(row["id"], data)
    db.execute("""UPDATE conversation_turn_contexts SET options=json_set(options,'$.versionList',json(?))
                  WHERE turn=?""", (json.dumps(data), row["id"]))


def page_valid(identity, page):
    return (isinstance(page, dict)
            and page.get("signature") == conv.digest(identity, {k: v for k, v in page.items() if k != "signature"}))


def directory(db, service, row, cache, *, project=False):
    """Recheck authorization per immutable entry. Never re-issue the old list as a new receipt."""
    from .conversation_decisions import permitted
    from .conversation_documents import _digest
    proof = db.execute("SELECT json_extract(options,'$.versionList'),json_extract(options,'$.decision.reason') FROM conversation_turn_contexts WHERE turn=?",
                       (row["id"],)).fetchone()
    if not proof or proof[0] is None:
        return None if project else not (proof and proof[1] == "document_versions")
    page = json.loads(proof[0]) if isinstance(proof[0], str) and proof[0].startswith("{") else None
    if not page_valid(row["id"], page) or (
            row["state"] == "answered" and conv.digest(row["answer"]) != page["content"]):
        return None if project else False
    entries = page.get("entries")
    if not enabled("derived-read") or not entries or len(entries) != len(page.get("tickets", [])):
        return None if project else False
    allowed = []
    for position, (entry, ticket) in enumerate(zip(entries, page["tickets"], strict=True), 1):
        sources = []
        for identity, digest in entry["sources"]:
            ref = db.execute("""SELECT t.* FROM conversation_turns t JOIN conversation_turn_contexts c
                ON c.turn=t.id WHERE t.id=? AND t.subject=? AND t.conversation=? AND t.epoch=?
                AND t.state='answered' AND t.ticket<? AND json_type(c.options,'$.versionList') IS NULL""",
                (identity, row["subject"], row["conversation"], row["epoch"], row["ticket"])).fetchone()
            if not ref or digest != _digest(ref) or not permitted(db, service, ref, cache):
                break
            sources.append(ref)
        else:
            if (sources and sources[0]["ticket"] == ticket and chain(db, sources[0], cache)
                    and not output.blocked(db, sources[0])):
                if project:
                    lines = row["answer"].splitlines()
                    if len(lines) <= position:
                        return None
                    allowed.append(lines[position])
                continue
        if not project:
            return False
    if not project:
        return True
    if allowed:
        return "\n".join(["文稿版本（仅列出仍可查看的条目）", *allowed, "请重新查看文稿版本后选择。"])
    return None
