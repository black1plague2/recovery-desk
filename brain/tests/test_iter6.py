"""Iteration 6: the nurse call ladder. No network, fixed clocks."""
import json
import socket
from pathlib import Path
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from brain.app import Settings, create_app
from brain.caller import CampaignCaller, FakeCaller
from brain.days import IST
from brain.kipps import FakeKipps, HttpKipps
from brain.ladder import plan_ladder
from brain.nurse import nurse_today, render_nurse_page
from brain.store import Store

FIX = {f["id"]: f for f in json.loads((Path(__file__).parent / "fixtures" / "messages.json").read_text(encoding="utf-8"))}
H = {"X-Brain-Key": "secret"}
ONCALL, BACKUP = "9111111111", "9222222222"
T0 = datetime(2026, 12, 13, 10, 0, tzinfo=IST)  # inside the hours in which Kipps places calls


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("network used in a test")
    monkeypatch.setattr(socket, "create_connection", boom)
    monkeypatch.setattr(socket, "getaddrinfo", boom)


class Clock:
    def __init__(self, t=T0):
        self.t = t

    def __call__(self):
        return self.t


def alert(acked=False, created=T0):
    return {"id": "a1", "phone": "9000000001", "created_at": created.isoformat(),
            "acked_at": T0.isoformat() if acked else None}


def nurse_call(step, started, outcome=None):
    return {"alert_id": "a1", "step": step, "started_at": started.isoformat(), "outcome": outcome}


def plan(alerts, calls, minutes, roster=(ONCALL, BACKUP)):
    return [(a.nurse_phone, a.step) for a in plan_ladder(alerts, calls, T0 + timedelta(minutes=minutes), roster)]


# D2: the pure plan
def test_step_one_waits_five_minutes():
    assert plan([alert()], [], 4) == []
    assert plan([alert()], [], 5) == [(ONCALL, 1)]
    assert plan([alert()], [], 300) == [(ONCALL, 1)]  # any hour


def test_step_two_after_failed_step_one():
    for outcome in ("voicemail", "no_answer", "busy", "failed"):
        assert plan([alert()], [nurse_call(1, T0 + timedelta(minutes=5), outcome)], 6) == [(BACKUP, 2)]


def test_step_two_after_three_minutes_without_result():
    first = [nurse_call(1, T0 + timedelta(minutes=5))]
    assert plan([alert()], first, 7) == []
    assert plan([alert()], first, 8) == [(BACKUP, 2)]


def test_answered_step_one_does_not_go_to_backup_before_ten_minutes():
    assert plan([alert()], [nurse_call(1, T0 + timedelta(minutes=5), "answered")], 14) == []


def test_acked_alert_gets_nothing():
    assert plan([alert(acked=True)], [], 10) == []
    assert plan([alert(acked=True)], [nurse_call(1, T0, "voicemail")], 10) == []


def test_one_number_roster_has_no_step_two_and_empty_roster_is_off():
    assert plan([alert()], [nurse_call(1, T0, "voicemail")], 10, roster=(ONCALL,)) == []
    assert plan([alert()], [], 10, roster=()) == []


def test_each_step_once():
    both = [nurse_call(1, T0, "voicemail"), nurse_call(2, T0 + timedelta(minutes=6))]
    assert plan([alert()], both, 60) == []
    assert plan([alert()], [nurse_call(1, T0 + timedelta(minutes=5))], 6) == []


# store and settings
def test_nurse_calls_table_unique_ids_and_alert_summary():
    store = Store(clock=Clock())
    a = store.create_alert("9000000001", "U01", "line1\nline2\nline3")
    assert store.alert(a)["summary"] == "line1\nline2\nline3"
    i1, i2 = store.add_nurse_call("p", a, ONCALL, 1), store.add_nurse_call("p", a, ONCALL, 1)
    assert i1 != i2 and len(store.nurse_calls()) == 2
    store.finish_nurse_call(ONCALL, "voicemail", i1)
    assert store.finish_nurse_call(ONCALL, "voicemail", i1)[0] == "duplicate"


def test_roster_from_env(monkeypatch):
    monkeypatch.delenv("NURSE_ROSTER", raising=False)
    assert Settings.from_env().nurse_roster == []
    monkeypatch.setenv("NURSE_ROSTER", "+91 91111 11111, 9222222222,,")
    assert Settings.from_env().nurse_roster == [ONCALL, BACKUP]


# app level
@pytest.fixture
def env():
    clock = Clock()
    store, caller = Store(clock=clock), FakeCaller()
    settings = Settings(brain_key="secret", nurse_key="nk", nurse_roster=[ONCALL, BACKUP])
    c = TestClient(create_app(settings, store, FakeKipps(), caller, clock))
    return c, store, caller, clock


def test_triage_stores_summary_on_the_alert(env):
    c, store, caller, clock = env
    store.add_enrol("RD 1", "Asha", "9000000001", "Right", "2026-12-11", "Hindi")
    store.enrol("RD 1", "9000000001")
    c.post("/fn/triage", headers=H, json=dict(FIX[19]["slots"], phone="9000000001")).json()
    alerts = store.alerts()
    assert len(alerts) == 1 and alerts[0]["summary"] and alerts[0]["id"] in alerts[0]["summary"]


def test_endpoints_need_the_key(env):
    c = env[0]
    for path in ("/tasks/ladder", "/hook/nurse_call"):
        assert c.post(path).status_code in (401, 403)
        assert c.post(path, headers={"X-Brain-Key": "bad"}).status_code in (401, 403)


def test_ladder_runs_both_steps_and_hook_acks(env):
    c, store, caller, clock = env
    a = store.create_alert("9000000001", "U01", "one\ntwo\nthree\nfour")
    assert c.post("/tasks/ladder", headers=H).json() == {"actions": []}
    clock.t = T0 + timedelta(minutes=5)
    r = c.post("/tasks/ladder", headers=H).json()
    assert [(x["nurse_phone"], x["step"]) for x in r["actions"]] == [(ONCALL, 1)]
    assert caller.nurse_calls == [{"nurse_phone": ONCALL, "alert_id": a, "summary_lines": ["one", "two", "three"]}]
    assert c.post("/tasks/ladder", headers=H).json()["actions"] == []  # once only
    call_id = r["actions"][0]["call_id"]
    assert c.post("/hook/nurse_call", headers=H, json={"call_id": call_id, "status": "voicemail"}).json()["ok"]
    assert c.post("/hook/nurse_call", headers=H, json={"call_id": call_id, "status": "voicemail"}).json()["duplicate"]
    r = c.post("/tasks/ladder", headers=H).json()
    assert [(x["nurse_phone"], x["step"]) for x in r["actions"]] == [(BACKUP, 2)]
    assert c.post("/tasks/ladder", headers=H).json()["actions"] == []


# D3
def test_accepted_true_acks_and_stops_the_ladder(env):
    c, store, caller, clock = env
    a = store.create_alert("9000000001", "U01", "s")
    clock.t = T0 + timedelta(minutes=5)
    c.post("/tasks/ladder", headers=H)
    r = c.post("/hook/nurse_call", headers=H, json={"phone": "+91" + ONCALL, "status": "success", "accepted": True})
    assert r.json() == {"ok": True, "outcome": "answered"}
    assert store.alert(a)["acked_at"]
    clock.t += timedelta(minutes=30)
    assert c.post("/tasks/ladder", headers=H).json()["actions"] == []


def test_yes_during_the_call_is_answered_without_a_status(env):
    """Live call 17 Dec 7:11 PM: the yes was saved, but the reply said "failed" and the caller apologised."""
    c, store, caller, clock = env
    a = store.create_alert("9000000001", "U01", "s")
    clock.t = T0 + timedelta(minutes=5)
    c.post("/tasks/ladder", headers=H)
    r = c.post("/hook/nurse_call", headers=H, json={"phone": ONCALL, "accepted": True})
    assert r.json() == {"ok": True, "outcome": "answered"}
    assert store.alert(a)["acked_at"] and store.nurse_calls()[0]["outcome"] == "answered"


def test_yes_after_the_result_still_acks(env):
    c, store, caller, clock = env
    a = store.create_alert("9000000001", "U01", "s")
    clock.t = T0 + timedelta(minutes=5)
    call_id = c.post("/tasks/ladder", headers=H).json()["actions"][0]["call_id"]
    c.post("/hook/nurse_call", headers=H, json={"call_id": call_id, "status": "success"})
    assert store.alert(a)["acked_at"] is None
    assert c.post("/hook/nurse_call", headers=H, json={"call_id": call_id, "accepted": True}).json()["ok"]
    assert store.alert(a)["acked_at"]


def test_answered_without_accepted_does_not_ack(env):
    c, store, caller, clock = env
    a = store.create_alert("9000000001", "U01", "s")
    clock.t = T0 + timedelta(minutes=5)
    c.post("/tasks/ladder", headers=H)
    r = c.post("/hook/nurse_call", headers=H, json={"phone": ONCALL, "status": "success"})
    assert r.json()["outcome"] == "answered"
    assert store.alert(a)["acked_at"] is None
    r = c.post("/hook/nurse_call", headers=H, json={"phone": ONCALL, "status": "success", "accepted": False})
    assert r.json() == {"ok": False, "reason": "no running call"}  # already has a result


def test_unmatched_hook_is_not_ok(env):
    c = env[0]
    assert c.post("/hook/nurse_call", headers=H, json={"phone": ONCALL, "status": "success"}).json()["ok"] is False
    assert c.post("/hook/nurse_call", headers=H, json={}).json()["ok"] is False


def test_hook_matches_newest_running_call_for_the_phone(env):
    c, store, caller, clock = env
    a = store.create_alert("9000000001", "U01", "s")
    old = store.add_nurse_call("x", a, ONCALL, 1)
    clock.t += timedelta(minutes=1)
    new = store.add_nurse_call("y", a, ONCALL, 1)
    c.post("/hook/nurse_call", headers=H, json={"phone": ONCALL, "status": "no_answer"})
    rows = {r["id"]: r for r in store.nurse_calls()}
    assert rows[new]["outcome"] == "no_answer" and rows[old]["outcome"] is None


# D4
def real_kipps_app(clock, **kw):
    store = Store(clock=clock)
    caller = FakeCaller()
    settings = Settings(brain_key="secret", nurse_roster=[ONCALL, BACKUP])
    return TestClient(create_app(settings, store, HttpKipps("k"), caller, clock, **kw)), store, caller


def test_dry_run_returns_the_plan_and_records_nothing():
    clock = Clock()
    c, store, caller = real_kipps_app(clock)
    store.create_alert("9000000001", "U01", "s")
    clock.t = T0 + timedelta(minutes=5)
    r = c.post("/tasks/ladder", headers=H).json()
    assert r["dry_run"] is True and r["actions"][0]["nurse_phone"] == ONCALL
    assert caller.nurse_calls == [] and store.nurse_calls() == []


def test_ladder_lock_is_non_blocking(env):
    c, store, caller, clock = env
    # a second request while the lock is held returns busy; simulate by holding it through the plan
    import threading
    store.create_alert("9000000001", "U01", "s")
    clock.t = T0 + timedelta(minutes=5)
    seen = {}

    def slow(*a, **k):
        seen["inner"] = c.post("/tasks/ladder", headers=H).json()
        return "id-1"
    caller.start_nurse_call = slow
    c.post("/tasks/ladder", headers=H)
    assert seen["inner"] == {"actions": [], "busy": True}


def test_campaign_caller_nurse_calls_need_live_and_campaign(monkeypatch):
    # not live: the app builds a FakeCaller for nurse calls
    s = Settings(brain_key="secret", kipps_api_key="k", nurse_campaign="nc", calls_live=False)
    assert isinstance(create_app(s, Store(), FakeKipps()).state.nurse_caller, FakeCaller)
    s = Settings(brain_key="secret", kipps_api_key="k", nurse_campaign="", calls_live=True)
    assert isinstance(create_app(s, Store(), FakeKipps()).state.nurse_caller, FakeCaller)
    s = Settings(brain_key="secret", kipps_api_key="k", nurse_campaign="nc", calls_live=True)
    live = create_app(s, Store(), FakeKipps()).state.nurse_caller
    assert isinstance(live, CampaignCaller) and live.nurse_campaign == "nc"
    # request shape, without sending
    sent = []
    live._send = lambda req: sent.append(req) or {"lead_id": 7}
    assert live.start_nurse_call(ONCALL, "a1", ["one", "two", "three", "four"]) == "7"
    assert sent[0].full_url.endswith("/campaign/webhook/nc/dndnode_1/inbound/")
    assert json.loads(sent[0].data) == {"phone": "+91" + ONCALL, "alert_id": "a1", "summary": "one\ntwo\nthree"}
    with pytest.raises(ValueError):
        CampaignCaller("k", "c").start_nurse_call(ONCALL, "a1", [])


# item 7
def test_nurse_page_shows_ladder_state():
    now = T0 + timedelta(minutes=20)
    a = alert()
    states = [
        ([], ""),
        ([nurse_call(1, T0 + timedelta(minutes=5))], "calling on call nurse"),
        ([nurse_call(1, T0 + timedelta(minutes=5), "voicemail"), nurse_call(2, T0 + timedelta(minutes=6))],
         "calling backup"),
        ([nurse_call(1, T0 + timedelta(minutes=5), "voicemail"),
          nurse_call(2, T0 + timedelta(minutes=6), "no_answer")], "nurse did not pick up"),
    ]
    for calls, text in states:
        data = nurse_today([], [a], [], [], now, include_alert_ids=True, nurse_calls=calls)
        assert data["rows"][0].get("ladder", "") == text
        assert ("Call ladder" in render_nurse_page(data, "nk")) == bool(text)
        if text:
            assert text in render_nurse_page(data, "nk")


def test_nurse_page_over_http_shows_state(env):
    c, store, caller, clock = env
    store.create_alert("9000000001", "U01", "s")
    clock.t = T0 + timedelta(minutes=5)
    c.post("/tasks/ladder", headers=H)
    assert "calling on call nurse" in c.get("/nurse/nk/today").text
    assert "calling on call nurse" in str(c.get("/nurse/today", headers=H, params={"format": "json"}).json())
