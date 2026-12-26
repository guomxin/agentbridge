from __future__ import annotations

from typing import Iterable


def _sent_rows(adapter, worker) -> list[dict]:
    rows, _page = adapter.load_sent_workflow_rows(worker)
    if not isinstance(rows, list):
        raise ValueError("Missing OA sent collection.")
    seen = set()
    for row in rows:
        key = row.get("affair_id") if isinstance(row, dict) else None
        if not isinstance(key, str) or not key or key != key.strip() or key in seen:
            raise ValueError("Missing or duplicate OA sent identity.")
        seen.add(key)
    return rows


def sent_snapshot(adapter, worker) -> dict:
    return {"affair_ids": sorted(row["affair_id"] for row in _sent_rows(adapter, worker))}


def new_sent_candidates(
    adapter,
    worker,
    *,
    baseline_affair_ids: set[str],
    template_id: str,
    form_app_id: str,
    title_markers: Iterable[str],
) -> list[dict]:
    markers = [value.strip() for value in title_markers]
    if not template_id or not form_app_id or not markers or not all(markers):
        raise ValueError("The authorized OA form identity is incomplete.")
    return [
        item
        for item in _sent_rows(adapter, worker)
        if _matches_authorized_identity(
            item,
            baseline_affair_ids=baseline_affair_ids,
            template_id=template_id,
            form_app_id=form_app_id,
            title_markers=markers,
        )
    ]


def _matches_authorized_identity(
    item: dict,
    *,
    baseline_affair_ids: set[str],
    template_id: str,
    form_app_id: str,
    title_markers: list[str],
) -> bool:
    title = str(item.get("title") or "")
    return all(
        (
            item["affair_id"] not in baseline_affair_ids,
            item.get("template_id") == template_id,
            item.get("form_app_id") == form_app_id,
            all(marker in title for marker in title_markers),
        )
    )
