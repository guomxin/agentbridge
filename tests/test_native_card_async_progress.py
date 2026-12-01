"""Native private presentations/state observations leave Bot and SQLite ownership intact."""

from concurrent.futures import wait
import threading

import pytest

from tests.support.nanobot_telegram_loopback import fixture
from tests.support.channel_idle import close
from tests.test_nanobot_native_card_closures import arm, source
from tests.test_nanobot_telegram_presentation import _interaction


@pytest.mark.parametrize("change", [None, "binding", "run", "completed"])
def test_slow_native_presentation_keeps_sender_free_and_rechecks_original_run(tmp_path, monkeypatch, change):
    with fixture(tmp_path) as (wire, bindings, create):
        pilot = create()
        owner = threading.get_ident()
        started, release = threading.Event(), threading.Event()
        original = source()
        binding, digest = pilot._binding(501)
        with pilot.db:
            pilot.db.execute("INSERT INTO messages VALUES(?,?,?,?,?,'working','original-run',NULL)",
                (pilot.bot_id,501,9,binding["user_subject"],digest))
        writes = []
        pilot.db.set_trace_callback(lambda _: writes.append(threading.get_ident()))
        card = {**_interaction(interaction_id=original["interactionId"]), "taskId":original["taskId"]}
        def read(*_):
            assert threading.get_ident() != owner
            started.set()
            assert release.wait(3)
            return {"available":True,"interaction":card,"nativeCardSource":original}
        monkeypatch.setattr(pilot.gateway,"private_card",read)
        try:
            pilot._deliver_active_card(501,9,binding,digest,pilot._key(501,9),"original-run")
            assert started.wait(1)
            # Another permission/receipt can progress while this read is held.
            assert pilot.control_executor.submit(lambda: 42, lane="control").result(timeout=1)==42
            assert pilot._confirmed_send(501,9,"独立状态")
            if change == "binding":
                bindings["501"]["credential_ref"] += "-new"
            elif change in {"run","completed"}:
                with pilot.db:
                    pilot.db.execute("UPDATE messages SET run_id=?" if change=="run" else "UPDATE messages SET state=?",
                        ("other-run" if change=="run" else "delivered",))
            release.set()
            assert not wait([item[-1] for item in pilot.native_cards.pending.values()],timeout=1).not_done
            pilot.native_cards.drain()
            assert len(wire["deliveries"]) == (2 if change is None else 1)
            assert writes and all(thread == owner for thread in writes)
            if change is None:
                assert pilot.db.execute("SELECT state FROM telegram_card_deliveries").fetchone()[0]=="delivered"
                assert pilot.db.execute("SELECT count(*) FROM telegram_native_card_watches").fetchone()[0]==1
        finally:
            release.set()
            close(pilot)


@pytest.mark.parametrize("change", [None,"receipt","binding","source"])
def test_slow_close_observation_rechecks_original_receipt_and_never_sends_in_worker(tmp_path,monkeypatch,change):
    with fixture(tmp_path) as (wire,bindings,create):
        pilot=create()
        original=source()
        arm(pilot,original)
        owner=threading.get_ident()
        entered,release=threading.Event(),threading.Event()
        request=pilot.gateway._request
        def observe(route,body,**options):
            if route != "telegram-task":
                return request(route,body,**options)
            assert threading.get_ident()!=owner
            entered.set()
            assert release.wait(3)
            return {"source":original,"state":"completed"}
        monkeypatch.setattr(pilot.gateway,"_request",observe)
        try:
            pilot.native_card_closures.poll()
            assert entered.wait(1)
            assert len(wire["deliveries"])==1
            assert pilot.control_executor.submit(lambda:42,lane="control").result(timeout=1)==42
            if change=="binding":
                bindings["501"]["credential_ref"]+="-new"
            elif change in {"receipt","source"}:
                with pilot.db:
                    pilot.db.execute("UPDATE telegram_card_deliveries SET receipt=999" if change=="receipt"
                        else "UPDATE telegram_native_card_watches SET source_json='{}'")
            release.set()
            assert not wait([item[-1] for item in pilot.native_card_closures.pending.values()],timeout=1).not_done
            pilot.native_card_closures.drain()
            assert len(wire["deliveries"])==(2 if change is None else 1)
            assert not pilot.native_card_closures.pending
        finally:
            release.set()
            close(pilot)


def test_multiple_slow_native_observations_leave_a_control_slot_free(tmp_path,monkeypatch):
    with fixture(tmp_path) as (wire,_,create):
        pilot=create()
        for _ in range(2):
            arm(pilot,source())
        entered,release=threading.Event(),threading.Event()
        observed=[]
        request=pilot.gateway._request
        def observe(route,body,**options):
            if route != "telegram-task":
                return request(route,body,**options)
            observed.append(body["source"])
            entered.set()
            assert release.wait(3)
            return {"source":body["source"],"state":"completed"}
        monkeypatch.setattr(pilot.gateway,"_request",observe)
        try:
            pilot.native_card_closures.poll()
            assert entered.wait(1)
            assert pilot.control_executor.submit(lambda:42,lane="control").result(timeout=1)==42
            assert len(observed)==1 and len(pilot.native_card_closures.pending)==2
            release.set()
            assert not wait([item[-1] for item in pilot.native_card_closures.pending.values()],timeout=2).not_done
            pilot.native_card_closures.drain()
            assert len(wire["deliveries"])==4
        finally:
            release.set()
            close(pilot)
