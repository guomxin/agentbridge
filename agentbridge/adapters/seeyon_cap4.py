from __future__ import annotations

import time
from typing import Type
from urllib.parse import parse_qs, urlparse


_MESSAGE_BUTTON = '[id$="ok_msg_btn_first"]:visible'
_INTERRUPTIONS = f"{_MESSAGE_BUTTON}, .cap4-loading:visible, .mask.mask_msg:visible"


def open_cap4_form(worker, template: dict):
    """Keep template lookup request-only until the actual form is needed."""
    if getattr(worker, "request_only", False) is True:
        worker.ensure_browser()
    return worker.goto(str(template["href"]), timeout_seconds=60)


def _is_wait_send_url(url: str) -> bool:
    query = parse_qs(urlparse(str(url or "")).query, keep_blank_values=True)
    return query.get("from", [""])[0] == "waitSend"


def wait_for_saved_draft_page(page, *, timeout_seconds: float) -> bool:
    """Observe the one save's navigation, including a redirect completed during click."""
    timeout_ms = max(timeout_seconds, 5) * 1000
    if _is_wait_send_url(page.url):
        page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
    else:
        page.wait_for_url(_is_wait_send_url, wait_until="domcontentloaded", timeout=timeout_ms)
    return _is_wait_send_url(page.url)


def wait_for_cap4_interactive(
    page,
    frame,
    *,
    error_type: Type[Exception] = RuntimeError,
    context: str = "The OA CAP4 form",
    timeout_seconds: float = 8,
    settle_polls: int = 6,
    already_settled: bool = False,
) -> None:
    deadline = time.monotonic() + max(timeout_seconds, 1)
    required = max(settle_polls, 1)
    # A read-only control check can follow an already settled form. Recheck
    # both roots and restart the full settling period on any interruption.
    clear_polls = required - 1 if already_settled else 0
    roots = [(root, root.locator(_INTERRUPTIONS)) for root in (page, frame)]
    while time.monotonic() < deadline:
        interrupted = False
        for root, interruptions in roots:
            if not interruptions.count():
                continue
            interrupted = True
            buttons = root.locator(_MESSAGE_BUTTON)
            if buttons.count():
                buttons.first.click(timeout=3000)

        if interrupted:
            clear_polls = 0
        else:
            clear_polls += 1
            if clear_polls >= required:
                return
        page.wait_for_timeout(100)

    raise error_type(f"{context} did not become interactive in time.")
