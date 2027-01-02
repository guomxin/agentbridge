"""Accept only the preceding catalog for unexpired, already sealed watch decisions.

The ordinary confirmation lifetime is at most 15 minutes. Never use this
projection to start a turn or dispatch a call.
"""
from copy import deepcopy

from . import conversation_tool_catalog as catalog
from . import conversation_tool_display as display
from . import conversation_tool_watches as watches


def matches(service, subject, token, route, tools, revision, key):
    if key not in {watches.CREATE, watches.UPDATE} or not route.get("autonomy"):
        return False
    # 60a255bb had no local context flag on non-table reads. Changes to
    # any other field, authorization, source or route still invalidate it.
    previous = deepcopy(tools)
    for tool in previous:
        fields = tool["parameters"]["properties"]
        if (display.unformatted_read(tool["name"])
                and fields.get("display") == {"type": "string", "enum": ["context"]}):
            del fields["display"]
    return revision == catalog.revision(service, subject, token, route, previous)
