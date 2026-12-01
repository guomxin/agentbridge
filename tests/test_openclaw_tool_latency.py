from scripts.openclaw_tool_latency import direct_name, measure


def test_ambiguous_or_dynamic_exec_is_excluded():
    assert direct_name('const r = await tools.message({action:"send", message:"test"}); text(r);') == "message"
    for arguments in ('read()', '{"a":1}); await tools.message({}', '[1]'):
        assert direct_name(f'const r = await tools.message({arguments}); text(r);') is None


def test_timing_requires_unique_same_turn_and_paired_plugin_result():
    def event(kind, data, second):
        return {"type": kind, "payload": data, "timestamp": f"2026-12-01T01:00:{second:02}Z"}
    rollout = [event("session_meta", {"id": "thread"}, 0),
               event("event_msg", {"type": "task_started", "turn_id": "turn"}, 0),
               event("response_item", {"type": "custom_tool_call", "name": "exec",
                     "input": 'const r = await tools.message({"text":"fixture"}); text(r);'}, 1)]
    meta = {"threadId": "thread", "turnId": "turn", "toolCallId": "call", "name": "message"}
    entry = {"type": "tool.call", "ts": "2026-12-01T01:00:11Z", "data": meta}
    result = {"type": "tool.result", "ts": "2026-12-01T01:00:12Z", "data": {**meta, "success": True}}
    assert measure(rollout, [entry, result]) == [{"tool": "message", "status": "measured",
           "success": True, "requestToEntryMs": 10000, "entryToReturnMs": 1000}]
    for data, trace in [(rollout + [rollout[-1]], [entry, result]), (rollout, [entry]),
                        (rollout, [entry, {**result, "data": {**meta, "turnId": "other"}}])]:
        assert all(row["status"] == "uncorrelated" for row in measure(data, trace))

    another = event("response_item", {"type": "custom_tool_call", "name": "exec",
                    "input": "await dynamicTool()"}, 5)
    assert measure(rollout + [another], [entry, result])[0]["status"] == "uncorrelated"
