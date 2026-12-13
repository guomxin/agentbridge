"""Bounded reads of the current run's planning contracts; never cache a permission."""

import asyncio
import re


CATALOG = "agentbridge_task_plan_catalog"


class PlanDetails:
    """One SDK tool instance per turn. Only overlapping details can share a live lease check."""

    def __init__(self, *, max_concurrent: int = 3):
        if type(max_concurrent) is not int or max_concurrent < 1:
            raise ValueError("max_concurrent must be a positive integer")
        self.slots = asyncio.Semaphore(max_concurrent)
        self.checks = {}
        self.waiters = {}

    @staticmethod
    def eligible(skill, arguments):
        return bool(skill and skill.binding and not skill.pending and arguments.get("view") == "detail"
                    and arguments.get("kind") in ("transform", "capability")
                    and isinstance(arguments.get("expected_revision"), str)
                    and re.fullmatch(r"sha256:[a-f0-9]{64}", arguments["expected_revision"]))

    @staticmethod
    def _require(skill, binding):
        if not binding or skill.binding != binding or skill.pending or not skill.permits(CATALOG):
            raise PermissionError("Original planning scope unavailable")

    async def _check(self, skill, binding):
        async with skill.lock:
            self._require(skill, binding)
            return await skill.task()

    async def read(self, skill, arguments):
        binding = skill.binding
        key = (skill, binding, arguments["expected_revision"])
        check = self.checks.get(key)
        if not check or check.done():
            check = asyncio.create_task(self._check(skill, binding))
            self.checks[key] = check
        self.waiters[check] = self.waiters.get(check, 0) + 1
        try:
            # One cancelled detail must not cancel the other readers' lease.
            meta = await asyncio.shield(check)
        finally:
            self.waiters[check] -= 1
            if not self.waiters[check]:
                del self.waiters[check]
                if self.checks.get(key) is check:
                    del self.checks[key]
                if not check.done():
                    check.cancel()
                await asyncio.gather(check, return_exceptions=True)
        async with self.slots:
            self._require(skill, binding)
            return await skill.session.call_tool(CATALOG, arguments, meta=meta)
