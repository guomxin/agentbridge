"""Create outstanding pre-migration offers without a production language dispatcher."""
from contextlib import contextmanager
from unittest.mock import patch

from agentbridge.core import conversation_media as media, conversation_media_lookup as lookup
from agentbridge.core import conversation_media_consent as consent


@contextmanager
def archived_offer(*, page=1, operation=None):
    """Only fixture creation uses the retired ingress. All redemptions use the live reader."""
    resolve = media.resolve

    def original(store, claim):
        decision = resolve(store, claim)
        upload = (decision or {}).get("upload")
        if not operation or upload and not upload[1]:
            return decision
        row = claim.row
        if upload:
            (item, raw), = upload[0]
            item = dict(item, endpoint=row["endpoint"], host=row["host"], channel=row["channel"])
        else:
            with store._connect() as db:
                item = media._source(db, row, slot=1)
                raw = media._read(db, item)
        if operation == "caption":
            offer = consent.propose(claim, item, page, True, with_question=True)
        else:
            fields = media._run(raw, item["mime"], page, operation)
            offer = lookup.candidate(item, page, fields, lookup.COMPARE, operation)
        if upload:
            offer["upload"] = upload
        return offer

    with patch.object(media, "confirmation", return_value=True), patch.object(media, "resolve", original):
        yield
