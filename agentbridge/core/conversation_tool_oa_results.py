"""Positive projections of OA result contracts and private, single-turn locators."""

import json
import time
from uuid import UUID, uuid4, uuid5

from .conversation_tool_yuque import _project


def _issue(state, kind, **source):
    # Identical reads in one turn must produce identical aliases, so fresh
    # random IDs cannot hide a no-progress loop from the shared executor.
    private = state.setdefault("private", {})
    if "oaNamespace" not in private:
        private["oaNamespace"] = uuid4().hex
    ref = uuid5(UUID(private["oaNamespace"]), json.dumps([kind, source], sort_keys=True)).hex
    private.setdefault("oa", {}).setdefault(ref, {"kind": kind, **source})
    return ref


def resolve(state, ref, kind):
    private = state.get("private", {})
    source = private.get("oa", {}).get(ref)
    if not source and kind == "rowRef" and state.get("route", {}).get("autonomy"):
        # Only use the prior turn's authorized, delivered history selection for reads.
        # Never promote it to a fresh list or a preparation target.
        prior = private.get("resume", {}).get("oa", {}).get("rows", {}).get(ref)
        if (prior and prior.get("displayPosition") and prior.get("target_ref")
                and prior.get("collection") in {"sent", "done"} and private.get("resumeExpiry", 0) > time.time()):
            source = prior
    if not source or source["kind"] != kind:
        raise PermissionError
    return source


def _strings(raw, fields):
    return {field: [_project({"value": item}, "value")["value"]
                    for item in raw[field] if isinstance(item, str)]
            for field in fields.split() if isinstance(raw.get(field), list)}


def _common(raw):
    public = _project(raw, "count total source_count source_total limit matched_count page truncated "
                           "date_filtered_count unparsed_date_count collection state has_more")
    if isinstance(raw.get("coverage"), dict):
        coverage = raw["coverage"]
        public["coverage"] = _project(coverage, "status dateBasis dateBasisProven scannedCount matchedCount hasMore completionReason "
            "observedAt queryApplied serverFilterApplied sourceQueryTotal sourceQueryPages pagesFetched scanBudget "
            "scan_complete details_complete details_scope output_truncated source_exhausted source_pages_loaded")
        if coverage.get("requestedRange"):
            public["coverage"]["requestedRange"] = _project(coverage["requestedRange"], "start end")
    return public


def _link_visible_parents(rows, items, *, groups):
    # OA may return only parent IDs, with no path. Never create a reference
    # for a parent outside this result or in a different kind of directory.
    field, ref, parent = (("group_id", "groupRef", "parentGroupRef") if groups else
                          ("department_id", "departmentRef", "parentDepartmentRef"))
    visible = {}
    for row, entry in zip(rows, items, strict=True):
        key = (entry.get("group_type"), row[field])
        visible[key] = entry[ref] if key not in visible else None
    for row, entry in zip(rows, items, strict=True):
        parent_id = row.get("parent_" + field)
        target = visible.get((entry.get("group_type"), parent_id))
        if parent_id and target and target != entry[ref]:
            entry[parent] = target


def _directory(state, key, args, data, raw):
    public = _common(raw)
    for field in ("group_id", "group_type", "department_id"):
        if field in data and field in raw and data[field] != raw[field]:
            raise PermissionError
    if raw.get("organization"):
        public["organization"] = _project(raw["organization"], "name")
    public.update(_project(raw, "masked_values_preserved detail_visibility"))
    private = key.startswith("oa_addressbook_private_contact_") or data.get("group_type") == "private"

    def member(row):
        kind, field = ("contactRef", "contact_ref") if private else ("personRef", "person_ref")
        if not row.get(field):
            raise PermissionError
        entry = _project(row, "name office_phone mobile_phone " +
                         ("company job_level" if private else "person_code department position"))
        if key.endswith("_get"):
            if row[field] != data[field]:
                raise PermissionError
            entry[kind] = args[kind]
        else:
            entry[kind] = _issue(state, kind, **{field: row[field]})
        return entry

    if key.endswith("_get"):
        public["item"] = member(raw["item"])
        return public

    items = []
    for row in raw["items"]:
        if key in {"oa_addressbook_group_list", "oa_addressbook_organization_tree"}:
            entry = {**_project(row, "name has_children"), **_strings(row, "path")}
            if key == "oa_addressbook_group_list":
                group = row["group_type"]
                if group != data.get("group_type", group) or group not in {"private", "personal", "system", "project"}:
                    raise PermissionError
                entry.update(group_type=group, groupRef=_issue(state, "groupRef",
                    group_id=row["group_id"], group_type=group, name=entry.get("name")))
            else:
                entry["departmentRef"] = _issue(state, "departmentRef", department_id=row["department_id"],
                                                name=entry.get("name"))
        else:
            entry = member(row)
        items.append(entry)
    if key in {"oa_addressbook_group_list", "oa_addressbook_organization_tree"}:
        _link_visible_parents(raw["items"], items, groups=key == "oa_addressbook_group_list")
        # Preserve only relationships proven by a unique parent in this
        # projection. Conflicting parents in subsequent reads lose authority.
        ref = "groupRef" if key == "oa_addressbook_group_list" else "departmentRef"
        parent = "parentGroupRef" if ref == "groupRef" else "parentDepartmentRef"
        for entry in items:
            private = state["private"]["oa"][entry[ref]]
            if private.setdefault("parentRef", entry.get(parent)) != entry.get(parent):
                private["parentRef"] = None
    public["count"] = len(items)
    if key in {"oa_addressbook_group_list", "oa_addressbook_organization_tree"}:
        public["truncated"] = public.get("matched_count") != len(items)
    return {**public, "items": items}


def _meeting(state, key, args, raw):
    public = _common(raw)
    public["query"] = _project(raw.get("query", {}), "start_time end_time room_name minimum_capacity only_available "
        "application_start_date application_end_date usage_start_date usage_end_date audit_status")
    if key == "oa_meeting_room_availability_list":
        public.update(_project(raw, "availability_evaluated"))
        public["summary"] = _project(raw.get("summary", {}), "room_count available_count occupied_count")
        public["room_match"] = _project(raw.get("room_match", {}), "status kind count strategy candidate_count")
        public["rooms"] = [
            {**_project(room, "room_name capacity requires_approval approval_requirement_code approval_requirement_label available"),
             "busy_intervals": [_project(slot, "start_time end_time status_code status_label booked_by_name booked_by_department")
                                for slot in room.get("busy_intervals", [])]}
            for room in raw["rooms"]]
        for room in public["rooms"]:
            if room.get("available") is True and room.get("room_name"):
                room["roomRef"] = _issue(state, "roomRef", room=room["room_name"],
                                         start=args.get("start_time"), end=args.get("end_time"))
    else:
        public["items"] = [_project(row, "room_name room_capacity administrator_names meeting_name description "
            "applied_at start_time end_time audit_status audit_status_code audit_status_label usage_status_code usage_status_label")
            for row in raw["items"]]
        if "oa_meeting_room_application_cancel_prepare" in state.get("index", {}):
            for source, item in zip(raw["items"], public["items"], strict=True):
                if source.get("application_id") and item.get("room_name"):
                    item["applicationRef"] = _issue(state, "applicationRef", collection="my_applications",
                        title=item["room_name"], application_id=str(source["application_id"]),
                        date=item.get("start_time"))
    return public


def _certificates(state, raw):
    public = _common(raw)
    public.update(_project(raw, "requested_document_type inaccessible_count scope"))
    public.update(_strings(raw, "matched_queries unmatched_queries ambiguous_queries"))
    public["ambiguities"] = [{**_project(row, "query requested_name reason"), **_strings(row, "versions candidates")}
                             for row in raw.get("ambiguities", [])]
    items = []
    for row in raw["items"]:
        entry = _project(row, "title filename document_type display_size match_kind requested_name requested_version query")
        if row.get("download_id") and row.get("query") not in (raw.get("ambiguous_queries") or []):
            if state.get("route", {}).get("autonomy"):
                from . import conversation_tool_catalog as catalog
                entry["certificateCode"] = catalog.digest(["certificate", row["download_id"]])[:12].upper()
            entry["candidateRef"] = _issue(state, "candidateRef", download_id=row["download_id"], **entry)
        items.append(entry)
    return {**public, "items": items}


def _workflow_row(row):
    result = _project(row, "title category sender date status read initiated_at processed_at workflow_state "
                           "workflow_state_text observed_at completeness")
    result.update(_strings(row, "current_handlers unavailable_fields read_side_effects"))
    if isinstance(row.get("current_nodes"), list):
        result["current_nodes"] = [{**_project(node, "name"), **_strings(node, "handlers")} for node in row["current_nodes"]]
    return result


def _workflow_list(state, key, args, data, raw, task):
    public = _common(raw)
    collection = raw["collection"]
    expected = data.get("collection") if key == "oa_workflow_history_query" else key.split("_")[2]
    if key == "oa_workflow_history_next":
        previous = resolve(state, args["cursorRef"], "cursorRef")
        expected = previous["collection"]
        if previous["query_id"] != raw["query_id"]:
            raise PermissionError
        del state["private"]["oa"][args["cursorRef"]]
    if collection != expected or collection not in {"sent", "pending", "tracked", "done"}:
        raise PermissionError
    if key.startswith("oa_workflow_history_"):
        scope = previous if key == "oa_workflow_history_next" else data
        list_only = scope.get("list_only") is True
        if list_only != (public.get("coverage", {}).get("details_scope") == "list_only"):
            raise PermissionError
        public["mayMarkRead"] = not list_only
        temporal = raw.get("temporal") or {}
        public["temporal"] = {**_project(temporal, "dateBasis acceptedAt timeZone bounds"),
            "absoluteRange": _project(temporal.get("absoluteRange", {}), "start end")}
        for field, keys in (("progress", "source_total scanned_count matched_count details_checked details_failed"),
                            ("delivery", "offset complete"),
                            ("selection", "kind count workflow_state date_basis order scope selected_count selection_complete reason")):
            if raw.get(field):
                public[field] = _project(raw[field], keys)
        if raw.get("has_more") is True and raw.get("next_cursor"):
            # Carry the original scope into the next page without exposing the cursor.
            dates = scope.get("temporal", {})
            if "date_basis" in dates:
                dates = dict(dateBasis=dates["date_basis"], absoluteRange=_project(dates, "start end"))
            delivery = public.get("delivery", {})
            public["cursorRef"] = _issue(state, "cursorRef", cursor=raw["next_cursor"],
                collection=collection, query_id=raw["query_id"], task=task, **_project(scope, "keyword limit list_only"),
                temporal=public["temporal"] if public["temporal"]["absoluteRange"] else dates,
                selection=public.get("selection", scope.get("selection", {})), delivery=delivery,
                nextOffset=delivery.get("offset", 0) + len(raw["items"]))
    # A new list cannot reinterpret the ordinal of a previously delivered row.
    # Only this turn's history capability can issue a new watch target.
    selectable = state.get("route", {}).get("autonomy") and collection in {"sent", "done"}
    if selectable and state["private"].get("watchPositions"):
        state["private"]["watchRequery"] = True
    items = []
    for row in raw["items"]:
        entry = _workflow_row(row)
        if row.get("affair_id") and row.get("title"):
            entry["rowRef"] = _issue(state, "rowRef", collection=collection, affair_id=row["affair_id"],
                title=row["title"], date=row.get("date") or row.get("initiated_at"), sender=row.get("sender"),
                target_ref=row.get("target_ref") if key.startswith("oa_workflow_history_") else None)
            entry["canCheckState"] = bool(row.get("target_ref")) and key.startswith("oa_workflow_history_")
            if selectable and entry["canCheckState"]:
                state["private"].setdefault("watchHistoryRows", {})[entry["rowRef"]] = collection
        items.append(entry)
    return {**public, "items": items}


def _opinions(rows):
    return [_project(row, "handler time opinion text") for row in rows]


def _workflow_detail(state, key, args, data, raw):
    source = resolve(state, args["rowRef"], "rowRef")
    public = {"rowRef": args["rowRef"], "collection": source["collection"], "mayMarkRead": True}
    if key == "oa_workflow_state_get":
        return {**public, **_workflow_row(raw)}
    item = raw["source_item"]
    if (raw["collection"] != source["collection"] or item.get("affair_id") != source["affair_id"]
            or item.get("title") != source["title"]):
        raise PermissionError
    public["source_item"] = _workflow_row(item)
    if key == "oa_workflow_opinions_list":
        items = _opinions(raw["items"])
        available = raw.get("available_count")
        offset = data.get("opinion_offset", 0)
        revision = raw.get("opinion_revision")
        if (raw.get("opinion_offset", 0) != offset
                or offset and data.get("expected_opinion_revision") != revision):
            raise PermissionError
        source.pop("nextOpinions", None)
        end = offset + len(items)
        if offset:
            public["offset"] = offset
        if type(available) is int and available >= end:
            public.update(available_count=available, has_more=available > end)
            if available > end and items and revision:
                source["nextOpinions"] = dict(opinion_offset=end, expected_opinion_revision=revision)
                public["canContinueOpinions"] = True
        return {**public, "count": len(items), "items": items}
    detail = raw["detail"]
    if detail.get("textOffset", 0) != data.get("text_offset", 0) or (
            data.get("expected_text_revision") and data["expected_text_revision"] != detail.get("textRevision")):
        raise PermissionError
    source.pop("next", None)
    if type(detail.get("nextTextOffset")) is int and detail.get("textRevision"):
        source["next"] = dict(text_offset=detail["nextTextOffset"], expected_text_revision=detail["textRevision"])
    public["detail"] = {
        **_project(detail, "title text textTruncated textLength returnedTextLength textOffset nextTextOffset "
                           "field_count opinion_count attachment_count"),
        "fields": [_project(field, "name value") for field in detail.get("fields", [])],
        "opinions": _opinions(detail.get("opinions", [])),
        "attachments": [_project(item, "name") for item in detail.get("attachments", [])],
    }
    if detail.get("attachments") or detail.get("attachment_count"):
        public["detail"]["attachmentCoverage"] = "仅有附件清单，未读取附件内容。"
    return public


def project(state, key, args, data, raw, task):
    if "oaPage" in state:
        from . import conversation_oa_pages
        conversation_oa_pages.validate_page(state, key, args, data, raw)
    if key.startswith("oa_addressbook_"):
        return _directory(state, key, args, data, raw)
    if key.startswith("oa_meeting_room_"):
        return _meeting(state, key, args, raw)
    if key == "oa_observation_progress":
        return {**_project(raw, "total ready"), "items": [
            {**_project(row, "capability label state samples target observing"), **_strings(row, "missing")}
            for row in raw["items"]]}
    if key == "oa_template_list":
        return {**_common(raw), "items": [_project(row, "title category_name") for row in raw["items"]]}
    if key == "oa_certificate_search":
        return _certificates(state, raw)
    if key in {"oa_workflow_detail_get", "oa_workflow_opinions_list", "oa_workflow_state_get"}:
        return _workflow_detail(state, key, args, data, raw)
    if key.startswith("oa_workflow_"):
        return _workflow_list(state, key, args, data, raw, task)
    raise PermissionError
