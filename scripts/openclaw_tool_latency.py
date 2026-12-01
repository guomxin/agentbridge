"""Measure single, directly identifiable SDK exec calls in existing OpenClaw traces."""
import argparse
from collections import defaultdict
from datetime import datetime
import json
from pathlib import Path
import re


TOOLS = {"openclaw__oa_workflow_pending_list": "oa_workflow_pending_list", "message": "message"}
DIRECT_CALL = re.compile(
    r"\s*const\s+r\s*=\s*await\s+tools\.(\w+)\((.*)\);\s*"
    r"text\((?:r|JSON\.stringify\(r\))\);\s*", re.DOTALL
)

# SDK traces also use JavaScript object literals with unquoted identifier keys.
STRING = r"""(?:"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')"""
LITERAL = rf"(?:{STRING}|-?\d+(?:\.\d+)?|true|false|null)"
PAIR = rf"(?:[a-zA-Z_$][\w$]*|{STRING})\s*:\s*{LITERAL}"
FLAT_OBJECT = re.compile(rf"\s*\{{\s*(?:{PAIR}(?:\s*,\s*{PAIR})*)?\s*\}}\s*", re.DOTALL)


def direct_name(source):
    match = DIRECT_CALL.fullmatch(source) if isinstance(source, str) else None
    if not match or match[1] not in TOOLS:
        return None
    try:
        arguments = json.loads(match[2])
    except ValueError:
        return TOOLS[match[1]] if FLAT_OBJECT.fullmatch(match[2]) else None
    return TOOLS[match[1]] if isinstance(arguments, dict) else None


def read_events(path):
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            if line.strip():
                yield json.loads(line)


def timestamp(value):
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("trace timestamps must include a timezone")
    return result


def measure(rollout, trajectory):
    thread = turn = None
    requests, entries, returns = defaultdict(list), defaultdict(list), defaultdict(list)
    dispatches = defaultdict(list)
    for event in rollout:
        data = event.get("payload", {})
        if event["type"] == "session_meta":
            thread, turn = data.get("id"), None
        elif event["type"] == "event_msg" and data.get("type") == "task_started":
            turn = data.get("turn_id")
        elif event["type"] == "event_msg" and data.get("type") in ("task_complete", "turn_aborted"):
            turn = None
        elif (thread and turn and event["type"] == "response_item"
              and data.get("type") == "custom_tool_call" and data.get("name") == "exec"):
            start = timestamp(event["timestamp"])
            dispatches[thread, turn].append(start)
            name = direct_name(data.get("input"))
            if name:
                requests[thread, turn, name].append(start)
    for event in trajectory:
        data = event.get("data", {})
        kind = event["type"]
        if kind not in ("tool.call", "tool.result") or data.get("name") not in TOOLS.values():
            continue
        key = (data.get("threadId"), data.get("turnId"), data["name"])
        call = data.get("toolCallId")
        if call:
            if kind == "tool.call":
                entries[key].append((call, timestamp(event["ts"])))
            else:
                returns[key, call].append((timestamp(event["ts"]), data.get("success")))
    result = []
    for key in sorted(requests.keys() | entries.keys(), key=str):
        row = {"tool": key[-1], "status": "uncorrelated"}
        if len(requests[key]) == len(entries[key]) == 1:
            call, entry = entries[key][0]
            start = requests[key][0]
            end = returns[key, call]
            intervening = any(start < other <= entry for other in dispatches[key[:2]])
            if len(end) == 1 and start <= entry <= end[0][0] and not intervening:
                row.update(status="measured", success=end[0][1] is True,
                           requestToEntryMs=round((entry-start).total_seconds()*1000),
                           entryToReturnMs=round((end[0][0]-entry).total_seconds()*1000))
        result.append(row)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rollout", type=Path, required=True)
    parser.add_argument("--trajectory", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(measure(read_events(args.rollout), read_events(args.trajectory)), indent=2))
