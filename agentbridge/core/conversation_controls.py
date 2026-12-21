"""Central deployment cutoffs. These can only narrow existing permissions.

The service environment is loaded at startup. Never accept overrides from
clients, skill packages, history or prompts. A malformed list closes the
optional paths and keeps plain text and owner deletion available.
"""

import os
import re
from functools import lru_cache

ENV = "AGENTBRIDGE_CONTEXT_DISABLED"
FEATURES = frozenset(
    {
        "summary-read",
        "summary-index",
        "memory-read",
        "memory-write",
        "skill-upgrade",
        "task-actions",
        "comment-continuation",
        "logs-read",
        "comments-read",
        "presentation-use",
        "derived-read",
        "document-edit",
        "opinion",
        "opinion-preferences",
        "files",
        "extraction",
        "directory", "auto-title", "pages", "scope-preview", "shared-mirror",
        "page-model",
    }
)
ROUTE = re.compile(r"page-model\.(pi|nanobot|openclaw)\.(web|telegram)")


@lru_cache(maxsize=8)
def _disabled(raw):
    if not raw.strip():
        return frozenset()
    features = frozenset(s.strip() for s in raw.split(","))
    for name in features - FEATURES:
        if name.startswith("opinion."):
            from .conversation_opinion_facts import _FIELDS

            if name.split(".", 1)[1] in _FIELDS:
                continue
        if not ROUTE.fullmatch(name):
            return FEATURES
    return features


def enabled(name, *, row=None, kind=None):
    disabled = _disabled(os.environ.get(ENV, ""))
    if name not in FEATURES or name in disabled:
        return False
    if name == "opinion" and kind:
        return f"opinion.{kind}" not in disabled
    if name == "page-model" and row is not None:
        return f"page-model.{row['host']}.{row['channel']}" not in disabled
    return True
