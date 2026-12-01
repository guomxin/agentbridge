"""Bounded route discovery and fresh binding reads for the channel owner."""

import time

from .channel_work import ChannelExecutor


class ChannelIdle:
    def __init__(self, pilot):
        self.pilot = pilot
        # Idle identity/discovery requests cannot occupy delivery permit slots.
        self.executor = ChannelExecutor(pilot.wake.set, capacity=65)
        self.checks = {}
        self.peers = None
        self.next_peers = 0.0
        self.discovery_generation = 0
        self.peers_generation = None

    def ready(self):
        return ((self.peers is not None and self.peers.done())
                or any(future.done() for _, future in self.checks.values()))

    def invalidate_discovery(self):
        # Keep the existing read in its bounded slot, but never apply a reply
        # started before a pairing action. The owner schedules a fresh read.
        self.discovery_generation += 1
        self.next_peers = 0.0

    def binding(self, key, chat):
        """None means pending; a tuple is a freshly checked owner-consumed route."""
        item = self.checks.get(key)
        if item is None:
            if len(self.checks) >= 64:
                return None
            snapshot = self.pilot._binding_snapshot(chat)
            future = self.executor.submit(self.pilot._read_binding, snapshot,
                                          endpoint=str(chat), lane="control")
            self.checks[key] = snapshot, future
            return None
        snapshot, future = item
        if not future.done():
            return None
        del self.checks[key]
        return self.pilot._accept_binding(snapshot, future.result())

    def discover(self):
        """Return only completed discovery; failure retries are bounded as well."""
        if self.peers is not None:
            if not self.peers.done():
                return None
            future, self.peers = self.peers, None
            if self.peers_generation == self.discovery_generation:
                self.next_peers = time.monotonic() + 1
                value = future.result()
                self.next_peers = time.monotonic() + self.pilot._mirror_peers_interval
                return value
            self.next_peers = 0.0
        if time.monotonic() >= self.next_peers:
            self.peers_generation = self.discovery_generation
            self.peers = self.executor.submit(self.pilot.gateway._request,
                "telegram-mirror-peers", {"botId": str(self.pilot.bot_id)}, lane="slow")
        return None

    def close(self):
        self.executor.shutdown()
        self.checks.clear()
        self.peers = None
