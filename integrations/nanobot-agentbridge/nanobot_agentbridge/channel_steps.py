"""Owner-driven continuations for compatible channel protocols, with network-only workers."""

from dataclasses import dataclass
import hashlib

from .channel_work import ChannelExecutor


@dataclass(frozen=True)
class Request:
    route: str
    body: dict
    timeout: float | None = None
    lane: str = "control"
    stage: str = "ack"


def one(request):
    return (yield request)


def run_sync(pilot, steps):
    """Compatibility entry for small direct protocol tests; the daemon uses ChannelSteps."""
    value, error = None, None
    while True:
        try:
            request = steps.throw(error) if error else steps.send(value)
        except StopIteration as result:
            return result.value
        try:
            value = pilot.gateway._request(request.route, request.body,
                **({"timeout": request.timeout} if request.timeout is not None else {}))
            error = None
        except (RuntimeError, OSError, ValueError) as exc:
            error = exc


class ChannelSteps:
    """One stage per original key in flight; bounded global I/O and owner continuations."""

    def __init__(self, pilot):
        self.pilot = pilot
        wake = getattr(pilot, "wake", None)
        self.executor = getattr(pilot, "control_executor", None) or ChannelExecutor(wake.set if wake else None)
        # Only Pi's legacy image claim uses this executor. Its slow lane admits
        # one probe at a time without occupying the shared card issuance slot.
        self.image_claims = ChannelExecutor(wake.set if wake else None)
        self.pending = {}

    def submit(self, key, steps):
        if key in self.pending or len(self.pending) >= 64:
            steps.close()
            return False
        self._advance(key, steps)
        return True

    def _advance(self, key, steps, value=None, error=None):
        try:
            request = steps.throw(error) if error else steps.send(value)
        except StopIteration:
            return
        except (RuntimeError, OSError, ValueError):
            steps.close()
            return
        executor = self.executor
        if request.route == "telegram-workspace-media" and request.body.get("action") == "claim":
            executor = self.image_claims
        future = executor.submit(self.pilot.gateway._request, request.route, request.body,
            lane=request.lane, endpoint=request.body.get("binding", {}).get("endpoint_id"),
            **({"timeout": request.timeout} if request.timeout is not None else {}))
        self.pending[key] = steps, request, future

    def drain(self):
        for _ in range(16):
            ready = [(key, item) for key, item in self.pending.items() if item[2].done()]
            if not ready:
                break
            key, (steps, request, future) = min(ready, key=lambda item: item[1][1].lane != "control")
            del self.pending[key]
            try:
                result = future.result()
            except (RuntimeError, OSError, ValueError) as error:
                self._diagnose(key, request, future, "transport_unavailable")
                self._advance(key, steps, error=error)
            else:
                self._diagnose(key, request, future, "ok")
                self._advance(key, steps, result)

    def _diagnose(self, key, request, future, reason):
        diagnostics = getattr(self.pilot, "diagnostics", None)
        if diagnostics:
            delivery = request.body.get("deliveryId") or request.body.get("delivery_id")
            delivery = delivery or hashlib.sha256(repr(key).encode()).hexdigest()
            diagnostics.record(delivery, request.body.get("attempt", 0), request.stage, future.channel_timing, reason)

    def close(self):
        # Cancel queued probes before joining either pool. Never resume send continuations on shutdown.
        self.image_claims.shutdown(wait=False)
        self.executor.shutdown()
        self.image_claims.shutdown()
        for steps, _, _ in self.pending.values():
            steps.close()
        self.pending.clear()
