"""Wait for synthetic channel I/O, then let its original owner reconcile it."""

from concurrent.futures import wait
from time import monotonic


def settle(channel, *, reconcile=True, timeout=5):
    deadline = monotonic() + timeout
    for _ in range(30):
        channel._channel_turn()
        if reconcile:
            channel.reconcile()
        else:
            channel.result_cards.advance()
        channel.legacy_steps.drain()
        channel.native_cards.drain()
        channel.native_card_closures.drain()
        if channel.terminal:
            channel.terminal.drain_polls()
            channel.terminal.flush_deferred()
        # A completed channel step can enqueue the confirmed reply after
        # reconcile's last timeline pass. Submit it before checking for idle.
        channel.timeline.advance()
        pending = [item[2] for item in channel.timeline.pending.values()]
        pending.extend(item[-1] for item in channel.legacy_steps.pending.values())
        pending.extend(item[-1] for item in channel.native_cards.pending.values())
        pending.extend(item[-1] for item in channel.native_card_closures.pending.values())
        if channel.result_cards.pending:
            pending.append(channel.result_cards.pending[-1])
        if channel.terminal:
            pending.extend(item[2] for item in channel.terminal.pending_polls.values())
            pending.extend(item[2] for item in channel.terminal.workspace_queries.pending.values())
            if channel.terminal.workspace_results:
                pending.extend(item[2] for item in channel.terminal.workspace_results.pending.values())
            idle = channel.terminal.idle
            if idle is not None:
                pending.extend(item[1] for item in idle.checks.values())
                if idle.peers is not None:
                    pending.append(idle.peers)
        if not pending:
            return
        assert not wait(pending, timeout=max(0, deadline - monotonic())).not_done, "Synthetic channel did not finish its network requests"
    raise AssertionError("Synthetic channel did not settle")


def close(channel):
    if channel.terminal:
        channel.terminal.close()
    channel.result_cards.close()
    channel.timeline.close()
    channel.legacy_steps.close()
    channel.media_projection.close()
    channel.db.close()
