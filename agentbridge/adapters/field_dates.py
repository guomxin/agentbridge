"""Validate a downstream calendar date without filling in missing components."""

from datetime import datetime
import re


_CALENDAR = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:[ T][0-9]{2}:[0-9]{2}.*)?")


def business_day(value) -> str | None:
    text = str(value or "").strip()
    if not _CALENDAR.fullmatch(text):
        return None
    try:
        # Keep the source calendar day. A date prefix on a malformed
        # timestamp by itself is insufficient evidence.
        return datetime.fromisoformat(text).date().isoformat()
    except ValueError:
        return None
