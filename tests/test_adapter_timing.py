"""Invocation timing separates browser lifecycle without changing write semantics."""
import asyncio
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agentbridge.adapters.timing import stage, timed, timing_scope
from agentbridge.adapters.seeyon_central import SeeyonCentralAdapter
from agentbridge.core.central_service import CentralCapabilityService
from tests.test_seeyon_read_optimization import BASE_URL, ObservedWorkflowWorker


@contextmanager
def record(events, name):
    events.append(('start', name))
    try:
        yield
    finally:
        events.append(('end', name))


def test_async_invocations_and_nested_readers_restore_their_own_recorder():
    traces = {'first': [], 'second': []}
    async def invocation(name):
        with timing_scope(lambda event: record(traces[name], event)):
            await asyncio.sleep(0)
            with stage('oa.detail_page'):
                await asyncio.sleep(0)
            inner = []
            with timing_scope(lambda event: record(inner, event)):
                with pytest.raises(ValueError), stage('oa.authoritative_readback'):
                    raise ValueError('synthetic')
            with stage('worker.close'):
                pass
            assert inner == [('start', 'oa.authoritative_readback'), ('end', 'oa.authoritative_readback')]
    async def run():
        await asyncio.gather(invocation('first'), invocation('second'))
    asyncio.run(run())
    expected = [('start', 'oa.detail_page'), ('end', 'oa.detail_page'), ('start', 'worker.close'), ('end', 'worker.close')]
    assert traces == {'first': expected, 'second': expected}
    with stage('outside'):
        pass
    assert traces == {'first': expected, 'second': expected}


@pytest.mark.parametrize('failure,suppress', [(False, False), (True, False), (True, True)])
def test_observed_worker_preserves_cleanup_exception_and_suppression(failure, suppress):
    events, exits = [], []
    class Manager:
        def __enter__(self):
            events.append(('worker', 'entered'))
            return 'worker'
        def __exit__(self, kind, error, traceback):
            exits.append((kind, error, traceback))
            return suppress
    service = object.__new__(CentralCapabilityService)
    service.runtime_governance = SimpleNamespace(timing=lambda **kw: record(events, kw['stage']))
    error = ValueError('synthetic')
    def run():
        with service._observed_worker(lambda *_: Manager(), {}, object(), 'trace', 'operation') as worker:
            assert worker == 'worker'
            events.append(('body', 'invoked'))
            if failure:
                raise error
    if failure and not suppress:
        with pytest.raises(ValueError) as caught:
            run()
        assert caught.value is error
    else:
        run()
    assert len(exits) == 1
    assert exits[0][0] is (ValueError if failure else None)
    assert exits[0][1] is (error if failure else None)
    assert events == [('start', 'worker.start'), ('worker', 'entered'), ('end', 'worker.start'),
                      ('body', 'invoked'), ('start', 'worker.close'), ('end', 'worker.close')]


def test_worker_start_failure_does_not_call_exit_or_change_failure():
    events = []
    manager = Mock()
    manager.__enter__ = Mock(side_effect=OSError('synthetic startup'))
    manager.__exit__ = Mock()
    service = object.__new__(CentralCapabilityService)
    service.runtime_governance = SimpleNamespace(timing=lambda **kw: record(events, kw['stage']))
    with pytest.raises(OSError):
        with service._observed_worker(lambda *_: manager, {}, object(), 'trace', 'operation'):
            pytest.fail('worker should not be available')
    manager.__exit__.assert_not_called()
    assert events == [('start', 'worker.start'), ('end', 'worker.start')]


def test_actual_adapter_reports_one_http_probe_but_two_fresh_material_reads():
    events = []
    adapter, worker = SeeyonCentralAdapter(base_url=BASE_URL), ObservedWorkflowWorker()
    with timing_scope(lambda event: record(events, event)), adapter.capability_scope(worker):
        adapter.probe_business_draft_session(worker)
        for _ in range(2):
            adapter._render_workflow_detail(worker, collection='pending', affair_id='pending-1')
    starts = [name for phase, name in events if phase == 'start']
    assert starts.count('oa.session_probe_http') == 1
    assert starts.count('oa.workflow_collection') == 2
    assert starts.count('oa.detail_page') == 2
    assert len(worker.render_calls) == 2
    assert all(name.startswith('oa.') for name in starts)
    # No event may include URLs, subjects or business material.
    assert all(type(name) is str for _, name in events)


def test_invocation_batch_has_one_write_transaction_and_preserves_attempts(monkeypatch, tmp_path):
    import sqlite3
    from agentbridge.core.runtime_governance import RuntimeGovernanceStore
    store = RuntimeGovernanceStore(tmp_path / 'central.db')
    trace, _ = store.ensure_trace(user_subject='synthetic-owner', request_id='same-invocation')
    original = sqlite3.connect
    connects = []
    def connect(*args, **kwargs):
        connects.append(args[0])
        return original(*args, **kwargs)
    monkeypatch.setattr('agentbridge.core.runtime_governance.sqlite3.connect', connect)
    with store.timing_batch():
        for _ in range(3):
            with store.timing_batch(), store.timing(trace_id=trace['trace_id'], operation_id='operation', stage='oa.detail_page'):
                pass
        assert not connects
    assert len(connects) == 1
    with original(store.db_path) as db:
        rows = db.execute('SELECT attempt,side_effect_boundary FROM runtime_spans ORDER BY attempt').fetchall()
    assert rows == [(1, 'B0_NO_EFFECT'), (2, 'B0_NO_EFFECT'), (3, 'B0_NO_EFFECT')]
    assert store.get_trace(trace['trace_id'])['status'] == 'active'


def test_batch_contention_cannot_replace_an_unknown_outcome_or_leak_scope(tmp_path):
    import sqlite3
    from agentbridge.core.runtime_governance import RuntimeGovernanceStore
    store = RuntimeGovernanceStore(tmp_path / 'central.db')
    trace, _ = store.ensure_trace(user_subject='synthetic-owner', request_id='unknown-invocation')
    lock = sqlite3.connect(store.db_path)
    lock.execute('BEGIN IMMEDIATE')
    error = OSError('synthetic result unknown')
    try:
        with pytest.raises(OSError) as caught:
            with store.timing_batch(), store.timing(trace_id=trace['trace_id'], stage='oa.authoritative_readback'):
                raise error
        assert caught.value is error
    finally:
        lock.rollback(); lock.close()
    with store.timing(trace_id=trace['trace_id'], stage='after-invocation'):
        pass
    with sqlite3.connect(store.db_path) as db:
        assert db.execute('SELECT stage FROM runtime_spans').fetchall() == [('after-invocation',)]


def test_rendered_detail_records_navigation_and_stable_material_without_payload(monkeypatch):
    from agentbridge.browser.central import CentralBrowserWorker
    from tests.test_seeyon_read_optimization import Clock, DetailPage

    events = []
    worker = object.__new__(CentralBrowserWorker)
    page = DetailPage(Clock(), ready_after=.15, change_after=.375)
    monkeypatch.setattr(worker, 'goto', lambda url, **kwargs: page)
    monkeypatch.setattr(worker, '_validate_url', lambda url: None)
    monkeypatch.setattr('agentbridge.browser.central.time.monotonic', page.clock.monotonic)
    with timing_scope(lambda name: record(events, name)):
        snapshot = worker.rendered_snapshot('synthetic-only', readiness=dict(
            kind='oa_workflow_detail', affair_id='target', title='Target'))
    assert snapshot['title'] == 'Target'
    assert events == [(phase, name) for name in ('oa.detail_navigation', 'oa.detail_material_wait')
                      for phase in ('start', 'end')]
