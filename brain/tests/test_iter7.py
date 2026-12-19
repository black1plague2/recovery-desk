"""Iteration 7: re-enrol clears the opt out everywhere, and a backup call when the nurse answers but never accepts."""
import socket
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from brain.app import Settings, create_app
from brain.caller import FakeCaller
from brain.days import IST
from brain.kipps import FakeKipps, HttpKipps
from brain.ladder import plan_ladder
from brain.rehydrate import rehydrate
from brain.store import Store

H = {"X-Brain-Key": "secret"}
PHONE = "919876543210"
ONCALL, BACKUP = "9111111111", "9222222222"
T0 = datetime(2026, 12, 13, 3, 0, tzinfo=IST)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("network used in a test")
    monkeypatch.setattr(socket, "create_connection", boom)
    monkeypatch.setattr(socket, "getaddrinfo", boom)


def seeded():
    store = Store(clock=lambda: T0)
    store.add_enrol("RD 1", "Ramesh", "", "Right", "2026-12-11", "English")
    return store


def client(store, kipps):
    return TestClient(create_app(Settings(brain_key="secret"), store, kipps, FakeCaller(), lambda: T0))


# E2: STOP, START, restart
def test_stop_then_enrol_then_restart_keeps_the_family_active():
    store, kipps = seeded(), FakeKipps()
    c = client(store, kipps)
    assert c.post("/fn/enrol", headers=H, json={"phone": PHONE, "code": "RD 1"}).json()["ok"]
    c.post("/fn/stop", headers=H, json={"phone": PHONE})
    assert "opted-out" in kipps.contacts[PHONE]["tags"]
    assert c.post("/fn/enrol", headers=H, json={"phone": PHONE, "code": "RD 1"}).json()["ok"]
    contact = kipps.contacts[PHONE]
    assert "opted-out" not in contact["tags"] and "postop" in contact["tags"]
    assert contact["custom_fields"]["consent"] is True
    fresh = seeded()  # restart: empty local store, rehydrate from Kipps
    assert rehydrate(fresh, kipps) == 1
    assert fresh.get_by_phone("9876543210")["opted_out"] == 0
    assert not fresh.is_opted_out("9876543210")


def test_enrol_also_removes_the_unreached_tag():
    store, kipps = seeded(), FakeKipps()
    kipps.upsert_contact(PHONE, {}, ["postop", "unreached", "needs-nurse"])
    client(store, kipps).post("/fn/enrol", headers=H, json={"phone": PHONE, "code": "RD 1"})
    assert kipps.contacts[PHONE]["tags"] == ["postop", "needs-nurse"]


def test_http_upsert_removes_tags_from_the_merged_list(monkeypatch):
    client_ = HttpKipps("test-key")
    sent = []
    monkeypatch.setattr(client_, "find_contact", lambda phone: {"id": 7, "tags": [{"name": "postop"}, {"name": "opted-out"}]})
    monkeypatch.setattr(client_, "_send", lambda req: sent.append((req.method, req.data)))
    client_.upsert_contact(PHONE, {"consent": True}, ["postop"], remove_tags=["opted-out"])
    method, data = sent[0]
    assert method == "PATCH" and b'"tags": ["postop"]' in data


# E3: backup call after an answered but unaccepted call
def alert(acked=False):
    return {"id": "a1", "phone": "9000000001", "created_at": T0.isoformat(),
            "acked_at": T0.isoformat() if acked else None}


def answered(ended=True):
    start = T0 + timedelta(minutes=5)
    return {"alert_id": "a1", "step": 1, "started_at": start.isoformat(), "outcome": "answered",
            "ended_at": (start + timedelta(minutes=1)).isoformat() if ended else None}


def plan(alerts, calls, minutes, roster=(ONCALL, BACKUP)):
    return [(a.nurse_phone, a.step) for a in plan_ladder(alerts, calls, T0 + timedelta(minutes=minutes), roster)]


def test_answered_not_accepted_goes_to_backup_ten_minutes_after_it_ended():
    assert plan([alert()], [answered()], 6 + 9) == []
    assert plan([alert()], [answered()], 6 + 10) == [(BACKUP, 2)]


def test_missing_ended_at_counts_from_the_start():
    assert plan([alert()], [answered(ended=False)], 5 + 9) == []
    assert plan([alert()], [answered(ended=False)], 5 + 10) == [(BACKUP, 2)]


def test_acked_meanwhile_or_one_number_roster_or_step_two_made_gives_nothing():
    assert plan([alert(acked=True)], [answered()], 60) == []
    assert plan([alert()], [answered()], 60, roster=(ONCALL,)) == []
    step2 = dict(answered(), step=2, outcome=None)
    assert plan([alert()], [answered(), step2], 60) == []
