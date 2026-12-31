"""Identify and explain a checked, empty work-log plan from its original steps."""


def empty_work_log_outcome(plan):
    if (plan.get("state"), plan.get("effect_outcome"), plan.get("terminal_reason")) != (
        "succeeded", "no_effect", "no_eligible_source_items"
    ):
        return None
    projection = plan.get("result_projection")
    if not isinstance(projection, dict) or (projection.get("schemaVersion"), projection.get("visibility")) != (
        "agentbridge.plan-result-projection.v1", "user_private"
    ):
        return None
    steps = plan.get("steps") or []
    if not steps or any(s.get("operation_id") or s.get("interaction_id") for s in steps if s["state"] == "skipped"):
        return None
    fill = steps[-1].get("capability_name") == "taihua.work_log.create.prepare"
    if fill and (steps[-1]["kind"] != "capability" or steps[-1]["state"] != "skipped" or steps[-1]["effect"] == "read"):
        return None
    reads = steps[:-1] if fill else steps
    if not reads or any(s["effect"] != "read" for s in reads):
        return None
    draft = reads[-1]
    if draft["kind"] != "transform" or draft.get("transform_name") != "work_items_to_log_draft.v2":
        return None
    result = projection.get("result")
    if (not isinstance(result, dict) or result.get("empty") is not True or result.get("source_incomplete") is not False
            or not isinstance(result.get("coverage"), dict) or result["coverage"].get("status") != "complete"
            or result["coverage"].get("hasMore") is True):
        return None

    if projection.get("kind") == "private_draft":
        source = result.get("source_count")
        omitted = result.get("excluded_count")
        automatic = result.get("excluded_automatic_count")
        duplicate = result.get("excluded_duplicate_count")
        included = result.get("included_count")
        if (result.get("draft") != "" or any(type(v) is not int or v < 0 for v in (source, omitted, automatic, duplicate, included))
                or included != 0 or omitted != source or automatic + duplicate != omitted
                or automatic and result.get("automatic_basis") != "is_automatic"):
            return None
        reason = f"来源共 {source} 条，可写入工作日志的事项为 0 条。"
        if automatic:
            reason += f"已排除 {automatic} 条自动记录。"
        if duplicate:
            reason += f"已排除 {duplicate} 条重复记录。"
        completed = reads
    elif projection.get("kind") == "source_summary":
        # An empty merge legitimately stops before the draft transform is called.
        if (draft["state"] != "skipped" or len(reads) < 2 or reads[-2].get("transform_name") != "merge_work_items.v1"
                or result.get("items") != [] or type(result.get("item_count")) is not int or result["item_count"] != 0):
            return None
        completed = reads[:-1]
        reason = "已查完本次 OA 来源，没有可写入工作日志的事项。"
    else:
        return None
    projected = completed[-1]
    if (any(s["state"] != "succeeded" for s in completed) or projected["kind"] != "transform"
            or projected["step_key"] != projection.get("stepKey")
            or not projected.get("operation_id") or projected["operation_id"] != projection.get("operationId")
            or not projected.get("output_hash") or projected["output_hash"] != projection.get("resultHash")):
        return None
    return {"profile": "fill" if fill else "preview", "message": reason + ("未生成填写卡。" if fill else "本次草稿为空。")}
