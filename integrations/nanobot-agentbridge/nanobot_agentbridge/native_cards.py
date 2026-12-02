"""Read original native card presentations without holding the sole Bot sender."""

from collections import OrderedDict
import time
from urllib.parse import urlsplit

from .telegram_presentation import render_interaction_message


class NativeCards:
    def __init__(self, pilot):
        self.pilot = pilot
        self.pending = {}
        self.next_issue = OrderedDict()

    def _current(self, chat, message, run, digest):
        row = self.pilot._record(chat, message)
        return bool(row and row["run_id"] == run and row["binding_hash"] == digest and row["state"] == "working")

    def request(self, chat, message, binding, digest, key, run, *, revision=0):
        slot = (chat, message)
        if slot in self.pending or len(self.pending) >= 8 or not self._current(chat, message, run, digest):
            return
        prior = self.next_issue.get(slot)
        identity = (run, digest, revision)
        if prior and prior[:3] == identity and time.monotonic() < prior[3]:
            return
        self.next_issue[slot] = (*identity, time.monotonic() + 2)
        self.next_issue.move_to_end(slot)
        while len(self.next_issue) > 128:
            self.next_issue.popitem(last=False)
        future = self.pilot.control_executor.submit(self.pilot.gateway.private_card,
            {"idempotency_key": key}, dict(binding), run, lane="slow", endpoint=binding.get("endpoint_id"))
        self.pending[slot] = (run, dict(binding), digest, future)

    def drain(self):
        from .telegram_errors import TelegramUnavailable
        ready = [(slot, item) for slot, item in self.pending.items() if item[-1].done()][:8]
        for (chat, message), (run, binding, digest, future) in ready:
            del self.pending[chat, message]
            reason = "unavailable"
            try:
                result = future.result()
                if not self._current(chat, message, run, digest):
                    reason = "binding_changed"
                    continue
                card = result.get("interaction") if result.get("available") else None
                if not isinstance(card, dict) or not card.get("interactionId"):
                    continue
                parsed = urlsplit(str((card.get("presentation") or {}).get("url") or ""))
                origins = frozenset({f"https://{parsed.netloc}"}) if parsed.scheme == "https" and parsed.netloc else frozenset()
                rendered = render_interaction_message(card, origins)
                if rendered:
                    # The existing sender rechecks this exact binding before
                    # reserving the original card's durable dedupe key.
                    outcome = self.pilot._deliver_card_once(chat, message, binding, digest,
                        f"interaction:{card['interactionId']}", rendered, native_source=result.get("nativeCardSource"))
                    reason = "ok" if outcome == "handled" else "binding_changed"
            except (RuntimeError, OSError, TelegramUnavailable):
                reason = "transport_unavailable"
            finally:
                self.pilot.diagnostics.record(run, 1, "issue", future.channel_timing, reason)
