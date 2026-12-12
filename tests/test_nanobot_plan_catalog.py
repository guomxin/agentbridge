"""One checked identity per overlapping group. Never share across revisions or turns."""

import asyncio
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "integrations/nanobot-agentbridge"))
from nanobot_agentbridge.plan_catalog import CATALOG, PlanDetails


def query(number, revision="1"):
    return dict(view="detail", kind="capability", name=f"read_{number}", expected_revision="sha256:" + revision * 64)


class Skill:
    def __init__(self):
        self.binding = "original"
        self.pending = False
        self.allowed = True
        self.lock = asyncio.Lock()
        self.session = self
        self.checked = []
        self.calls = []
        self.executing = 0
        self.peak = 0
        self.release = asyncio.Event()
        self.started = asyncio.Event()

    def permits(self, name):
        return self.allowed and name == CATALOG

    async def task(self):
        assert self.lock.locked()
        self.checked.append(self.binding)
        await asyncio.sleep(0)
        return {"original":self.binding}

    async def call_tool(self, name, arguments, meta):
        assert name == CATALOG and meta == {"original":self.binding}
        self.calls.append(arguments["name"])
        self.executing += 1
        self.peak = max(self.peak, self.executing)
        try:
            if self.executing == 3:
                self.started.set()
            await self.release.wait()
            return arguments["name"]
        finally:
            self.executing -= 1


def test_overlapping_details_complete_under_one_lease_without_reusing_a_completed_check():
    async def exercise():
        skill, details = Skill(), PlanDetails()
        calls = [asyncio.create_task(details.read(skill, query(i))) for i in range(5)]
        await asyncio.wait_for(skill.started.wait(), 1)
        assert len(skill.checked) == 1
        skill.release.set()
        assert await asyncio.gather(*calls) == [f"read_{i}" for i in range(5)]
        assert len(set(skill.calls)) == 5 and skill.peak == 3 and not details.checks
        await asyncio.gather(details.read(skill, query(0)), details.read(skill, query(0, "2")))
        assert len(skill.checked) == 3
    asyncio.run(exercise())


@pytest.mark.parametrize("change", ["binding","denied","cancel"])
def test_waiting_reads_cannot_outlive_a_revocation_or_cancellation(change):
    async def exercise():
        skill, details = Skill(), PlanDetails()
        calls = [asyncio.create_task(details.read(skill, query(i))) for i in range(5)]
        await asyncio.wait_for(skill.started.wait(), 1)
        if change == "binding":
            skill.binding = "changed"
        elif change == "denied":
            skill.allowed = False
        else:
            for call in calls:
                call.cancel()
        skill.release.set()
        results = await asyncio.gather(*calls, return_exceptions=True)
        assert len(skill.calls) == 3 and skill.executing == 0 and not details.checks
        error = asyncio.CancelledError if change == "cancel" else PermissionError
        assert all(isinstance(result, error) for result in results[3:])
    asyncio.run(exercise())


def test_only_exact_versioned_details_are_eligible():
    skill = Skill()
    assert PlanDetails.eligible(skill, query(1))
    for override in ({"expected_revision":None},{"view":"summary"},{"kind":"other"}):
        assert not PlanDetails.eligible(skill, {**query(1), **override})
    skill.pending = True
    assert not PlanDetails.eligible(skill, query(1))


@pytest.mark.parametrize("cancel_all", [True, False])
def test_cancel_during_lease_lookup_is_local_to_waiter(cancel_all):
    async def exercise():
        skill, details = Skill(), PlanDetails()
        entered, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def check():
            entered.set()
            try:
                await release.wait()
                return {"original": skill.binding}
            finally:
                finished.set()

        skill.task = check
        first, second = [asyncio.create_task(details.read(skill, query(i))) for i in (1, 2)]
        await asyncio.wait_for(entered.wait(), 1)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert not finished.is_set() and not skill.calls
        if cancel_all:
            second.cancel()
            with pytest.raises(asyncio.CancelledError):
                await second
            assert not skill.calls
        else:
            release.set()
            skill.release.set()
            assert await asyncio.wait_for(second, 1) == "read_2"
            assert skill.calls == ["read_2"]
        assert finished.is_set() and not details.checks and not details.waiters
    asyncio.run(exercise())
