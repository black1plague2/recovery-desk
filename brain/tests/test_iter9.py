"""Iteration 9: automatic calls. A finished check in is the only contact, no double ring, no lost alert, caps."""
import json
import socket
import urllib.error
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from brain.app import Settings, _cap, create_app
from brain.caller import CampaignCaller, FakeCaller
from brain.days import IST
from brain.kipps import FakeKipps
from brain.rehydrate import rehydrate
from brain.silence import FAILED, Attempt, with_leads
from brain.store import Store

H = {"X-Brain-Key": "secret"}
PHONE = "9876543210"
WA = "919876543210"  # how Kipps stores it
ONCALL, BACKUP = "9111111111", "9222222222"
T0 = datetime(2026, 12, 12, 13, 5, tzinfo=IST)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("network used in a test")
    monkeypatch.setattr(socket, "create_connection", boom)
    monkeypatch.setattr(socket, "getaddrinfo", boom)


def at(hh, mm=0, day=12):
    return datetime(2026, 12, day, hh, mm, tzinfo=IST)


class Clock:
    def __init__(self, t=T0):
        self.t = t

    def __call__(self):
        return self.t


def build(patients=1, clock=None, **kw):
    clock = clock or Clock()
    store, kipps, caller = Store(clock=clock), FakeKipps(), FakeCaller()
    phones = [PHONE, "9333333333", "9444444444", "9555555555"][:patients]
    for i, phone in enumerate(phones):
        store.add_enrol(f"RD {i + 1}", f"Patient {i + 1}", phone, "Right", "2026-12-11", "Hindi")
        store.enrol(f"RD {i + 1}", phone)
    settings = Settings(brain_key="secret", nurse_key="nk", nurse_roster=[ONCALL, BACKUP], **kw)
    return TestClient(create_app(settings, store, kipps, caller, clock)), store, kipps, caller, clock


def run(c):
    return c.post("/tasks/silence", headers=H).json()


def ladder(c):
    return c.post("/tasks/ladder", headers=H).json()


def triage_urgent(c, phone=WA):
    return c.post("/fn/triage", headers=H, json={"phone": phone, "question_type": "symptom",
                                                  "symptoms": ["vision_sudden_loss"], "unsure": False})


def alert_of(c, store, phone=WA):
    triage_urgent(c, phone)
    return store.alerts()[-1]["id"]


def tags(kipps, phone=WA):
    return set(kipps.contacts[phone]["tags"])


# B1: the request to Kipps
def test_call_request_uses_the_node_and_the_phone_key():
    cc = CampaignCaller("KEY", "camp-1")
    req = cc.build_request(PHONE, "Ramesh", "Hindi", 2)
    assert req.full_url == "https://backend.kipps.ai/campaign/webhook/camp-1/dndnode_1/inbound/"
    assert json.loads(req.data) == {"phone": "+919876543210", "first_name": "Ramesh", "language": "Hindi", "day": 2}
    other = CampaignCaller("KEY", "camp-1", node="dndnode_7").build_request(PHONE, "R", "English", 1)
    assert other.full_url.endswith("/camp-1/dndnode_7/inbound/")


def test_nurse_request_uses_its_own_node_and_the_phone_key():
    sent = []
    cc = CampaignCaller("KEY", "", nurse_campaign="nc", node="dndnode_3")
    cc._send = lambda req: sent.append(req) or {"status": "ok", "contact_id": "c-9", "campaign_id": "nc"}
    cc.start_nurse_call(ONCALL, "a1", ["x"])
    assert sent[0].full_url.endswith("/campaign/webhook/nc/dndnode_3/inbound/")
    assert json.loads(sent[0].data)["phone"] == "+91" + ONCALL and "phone_number" not in json.loads(sent[0].data)


def test_contact_id_is_never_a_call_id():
    cc = CampaignCaller("KEY", "camp-1")
    cc._send = lambda req: {"status": "ok", "contact_id": "same-every-time", "campaign_id": "camp-1"}
    first, second = cc.start_call(PHONE, "R", "Hindi", 1), cc.start_call(PHONE, "R", "Hindi", 1)
    assert "same-every-time" not in (first, second) and first != second


def test_nodes_come_from_settings_and_env(monkeypatch):
    monkeypatch.setenv("KIPPS_CALL_NODE", "dndnode_5")
    monkeypatch.setenv("KIPPS_NURSE_NODE", "dndnode_6")
    s = Settings.from_env()
    assert (s.call_node, s.nurse_node) == ("dndnode_5", "dndnode_6")
    monkeypatch.delenv("KIPPS_CALL_NODE")
    monkeypatch.delenv("KIPPS_NURSE_NODE")
    assert (Settings.from_env().call_node, Settings.from_env().nurse_node) == ("dndnode_1", "dndnode_1")
    app = create_app(Settings(brain_key="k", kipps_api_key="k", calls_live=True, call_campaign="c", nurse_campaign="n",
                              call_node="dndnode_5", nurse_node="dndnode_6"), Store(), FakeKipps())
    assert (app.state.caller.node, app.state.nurse_caller.node) == ("dndnode_5", "dndnode_6")


def test_recent_leads_reads_pages_and_parses_times():
    cc, urls = CampaignCaller("KEY", "camp-1"), []

    def send(req):
        urls.append(req.full_url)
        assert req.get_method() == "GET" and req.get_header("Authorization") == "Api-Key KEY"
        if len(urls) == 1:
            return {"next": "http://10.0.0.5/campaign/leads/?campaign=camp-1&page=2",
                    "results": [{"phone_number": "+919876543210", "created_at": "2026-12-12T07:40:00.123456Z"}]}
        return {"next": None, "results": [{"phone_number": "919111111111", "created_at": "2026-12-12T08:00:00Z"}]}
    cc._send = send
    assert cc.recent_leads() == [("9876543210", datetime(2026, 12, 12, 7, 40, 0, 123456, tzinfo=timezone.utc)),
                                 ("9111111111", datetime(2026, 12, 12, 8, 0, tzinfo=timezone.utc))]
    assert urls == ["https://backend.kipps.ai/campaign/leads/?campaign=camp-1",
                    "https://backend.kipps.ai/campaign/leads/?campaign=camp-1&page=2"]


def test_recent_leads_raises_on_errors_odd_paths_and_endless_pages():
    cc = CampaignCaller("KEY", "camp-1")

    def down(req):
        raise TimeoutError("slow")
    cc._send = down
    with pytest.raises(TimeoutError):
        cc.recent_leads()
    cc._send = lambda req: {"next": "https://other.test/api/v1/contacts/", "results": []}
    with pytest.raises(ValueError):
        cc.recent_leads()
    seen = []
    cc._send = lambda req: seen.append(1) or {"next": "?page=2", "results": []}
    with pytest.raises(ValueError):
        cc.recent_leads()
    assert len(seen) == 20
    cc._send = lambda req: {"results": [{"phone_number": PHONE}]}  # no created_at
    with pytest.raises(KeyError):
        cc.recent_leads()


def test_fake_caller_has_leads():
    caller = FakeCaller()
    assert caller.leads == [] and caller.recent_leads() == []
    caller.leads.append((PHONE, T0))
    assert caller.recent_leads() == [(PHONE, T0)]


# B2: only a finished check in is contact
def test_success_without_a_touch_is_not_confirmed_and_logs_no_touch():
    c, store, kipps, caller, clock = build()
    run(c)
    r = c.post("/hook/call", json={"phone": PHONE, "status": "SUCCESS"}, headers=H).json()
    assert r == {"ok": True, "outcome": "not_confirmed"}
    assert store.calls()[0]["outcome"] == "not_confirmed" and "not_confirmed" in FAILED
    kinds = [e["kind"] for e in store.events()]
    assert "touch" not in kinds and "call_not_confirmed" in kinds


def test_not_confirmed_is_retried_once_then_goes_to_the_nurse():
    c, store, kipps, caller, clock = build()
    run(c)
    c.post("/hook/call", json={"phone": PHONE, "status": "SUCCESS"}, headers=H)
    clock.t = at(13, 20)
    assert run(c) == {"actions": []}
    clock.t = at(13, 40)
    assert len(run(c)["actions"]) == 1 and len(caller.calls) == 2
    c.post("/hook/call", json={"phone": PHONE, "status": "SUCCESS"}, headers=H)
    clock.t = at(13, 41)
    assert run(c)["actions"] == [{"action": "mark_unreached", "phone": PHONE}]
    assert {"unreached", "needs-nurse"} <= tags(kipps)


def test_success_with_a_touch_after_the_call_began_is_answered():
    c, store, kipps, caller, clock = build()
    run(c)
    clock.t = at(13, 9)
    store.log_event(PHONE, "triage", "Routine", "R01")
    r = c.post("/hook/call", json={"phone": PHONE, "status": "SUCCESS"}, headers=H).json()
    assert r["outcome"] == "answered"


def test_a_touch_from_before_the_call_does_not_confirm_it():
    c, store, kipps, caller, clock = build()
    clock.t = at(8, 0)
    store.log_event(PHONE, "touch")  # before the 09:00 day start, so the patient is still quiet at 13:05
    clock.t = at(13, 5)
    run(c)
    r = c.post("/hook/call", json={"phone": PHONE, "status": "SUCCESS"}, headers=H).json()
    assert r["outcome"] == "not_confirmed"


def test_no_result_at_all_still_gives_one_retry_then_the_nurse():
    c, store, kipps, caller, clock = build()
    assert len(run(c)["actions"]) == 1
    clock.t = at(13, 20)
    assert run(c)["actions"] == []
    clock.t = at(13, 36)
    assert len(run(c)["actions"]) == 1 and len(caller.calls) == 2
    clock.t = at(14, 10)
    assert run(c)["actions"] == [{"action": "mark_unreached", "phone": PHONE}]
    assert len(caller.calls) == 2


def test_touch_or_triage_after_not_confirmed_takes_the_patient_off_the_quiet_list():
    for kind in ("touch", "triage"):
        c, store, kipps, caller, clock = build()
        run(c)
        c.post("/hook/call", json={"phone": PHONE, "status": "SUCCESS"}, headers=H)
        assert [r["list"] for r in c.get("/nurse/today", headers=H).json()["rows"]] == ["quiet"]
        clock.t = at(13, 10)
        if kind == "touch":
            c.post("/fn/touch", json={"phone": PHONE}, headers=H)
        else:
            c.post("/fn/triage", json={"phone": PHONE, "question_type": "instruction", "topic": "T06",
                                                 "symptoms": "", "unsure": False}, headers=H)
        assert "quiet" not in [r["list"] for r in c.get("/nurse/today", headers=H).json()["rows"]]
        clock.t = at(14, 0)
        assert run(c) == {"actions": []} and len(caller.calls) == 1


@pytest.mark.parametrize("answered,problem", [(4, False), ("4", "false"), (7, "False"), (4.0, False)])
def test_checkin_complete_counts_as_contact(answered, problem):
    c, store, kipps, caller, clock = build()
    body = {"phone": WA, "questions_answered": answered, "any_problem": problem}
    assert c.post("/fn/checkin", json=body, headers=H).json() == {"ok": True}
    assert any(e["kind"] == "touch" and e["phone"] == PHONE for e in store.events())
    assert kipps.contacts[WA]["custom_fields"]["last_reply_at"] == "2026-12-12"
    assert run(c) == {"actions": []}


@pytest.mark.parametrize("body", [
    {"phone": WA, "questions_answered": 3, "any_problem": False},
    {"phone": WA, "questions_answered": 4, "any_problem": True},
    {"phone": WA, "questions_answered": 4, "any_problem": "true"},
    {"phone": WA, "questions_answered": 4},
    {"phone": WA, "any_problem": False},
    {"phone": WA, "questions_answered": "many", "any_problem": False},
    {"phone": WA, "questions_answered": None, "any_problem": False},
    {"phone": WA, "questions_answered": 4, "any_problem": "maybe"},
    {"questions_answered": 4, "any_problem": False},
    {},
])
def test_checkin_incomplete_is_no_contact(body):
    c, store, kipps, caller, clock = build()
    assert c.post("/fn/checkin", json=body, headers=H).json() == {"ok": False}
    kinds = [e["kind"] for e in store.events()]
    assert "touch" not in kinds and "checkin_incomplete" in kinds and kipps.contacts == {}
    assert len(run(c)["actions"]) == 1  # still quiet


def test_checkin_needs_the_key_and_touch_is_unchanged():
    c, store, kipps, caller, clock = build()
    assert c.post("/fn/checkin", json={}).status_code == 401
    assert c.post("/fn/checkin", json={}, headers={"X-Brain-Key": "bad"}).status_code == 401
    assert c.post("/fn/touch", json={"phone": PHONE}, headers=H).json() == {"ok": True}


# B3: never ring twice
def test_a_lead_kipps_knows_about_blocks_a_repeat_after_a_restart():
    c, store, kipps, caller, clock = build()
    caller.leads = [(PHONE, at(13, 1))]  # placed before the restart: no local row
    assert run(c) == {"actions": []} and caller.calls == []
    clock.t = at(13, 40)  # no result for 30 minutes: counts as failed, one retry
    assert len(run(c)["actions"]) == 1


def test_two_leads_today_hand_over_to_the_nurse_without_a_call():
    c, store, kipps, caller, clock = build()
    caller.leads = [(PHONE, at(13, 0)), (PHONE, at(13, 31))]
    clock.t = at(14, 5)  # the second lead has had its 30 minutes
    assert run(c)["actions"] == [{"action": "mark_unreached", "phone": PHONE}]
    assert caller.calls == []


def test_lead_that_matches_a_local_attempt_is_not_counted_twice():
    c, store, kipps, caller, clock = build()
    assert len(run(c)["actions"]) == 1
    caller.leads = [(PHONE, at(13, 4))]  # the same call, seen from Kipps
    clock.t = at(13, 40)
    assert len(run(c)["actions"]) == 1 and len(caller.calls) == 2  # a retry, not the nurse
    att = with_leads({PHONE: [Attempt(at(13, 0), None)]}, [(PHONE, at(13, 2)), (PHONE, at(13, 3))], at(14, 0))
    assert len(att[PHONE]) == 2  # one inside two minutes is the same call, one outside is another


def test_old_leads_and_calls_count_from():
    c, store, kipps, caller, clock = build()
    caller.leads = [(PHONE, at(13, 0, day=11)), (PHONE, at(8, 59))]
    assert len(run(c)["actions"]) == 1  # yesterday and before 09:00 do not count
    c, store, kipps, caller, clock = build(calls_count_from="2026-12-12T13:02:00+05:30")
    caller.leads = [(PHONE, at(13, 0))]  # a hand made test call
    assert len(run(c)["actions"]) == 1
    c, store, kipps, caller, clock = build(calls_count_from="not a time")
    caller.leads = [(PHONE, at(13, 0))]
    assert run(c) == {"actions": []}  # a bad value is ignored, so the lead counts


def test_calls_count_from_is_read_from_env(monkeypatch):
    monkeypatch.setenv("CALLS_COUNT_FROM", "2026-12-12T13:02:00+05:30")
    assert Settings.from_env().calls_count_from == "2026-12-12T13:02:00+05:30"
    monkeypatch.delenv("CALLS_COUNT_FROM")
    assert Settings.from_env().calls_count_from == ""


def test_leads_unavailable_places_no_call():
    c, store, kipps, caller, clock = build()

    def down():
        raise TimeoutError("kipps slow")
    caller.recent_leads = down
    assert run(c) == {"actions": [], "leads_unavailable": True}
    assert caller.calls == [] and store.calls() == []
    assert any(e["kind"] == "leads_unavailable" for e in store.events())


def test_leads_are_not_read_in_a_dry_run():
    clock = Clock()
    store, caller = Store(clock=clock), FakeCaller()
    store.add_enrol("RD 1", "R", PHONE, "Right", "2026-12-11", "Hindi")
    store.enrol("RD 1", PHONE)

    def boom():
        raise AssertionError("leads read in a dry run")
    caller.recent_leads = boom
    c = TestClient(create_app(Settings(brain_key="secret"), store, FakeKipps(), caller, clock, dry_run=True))
    assert run(c) == {"actions": [{"action": "call", "phone": PHONE}], "dry_run": True}


@pytest.mark.parametrize("exc", [TimeoutError("t"), ConnectionError("c"), urllib.error.URLError("u"),
                                 urllib.error.HTTPError("u", 503, "bad gateway", {}, None)])
def test_unsure_send_errors_are_recorded_as_running(exc):
    c, store, kipps, caller, clock = build()

    def fail(*a):
        raise exc
    caller.start_call = fail
    r = run(c)
    assert r["actions"] == [{"action": "call", "phone": PHONE, "call_id": None, "uncertain": True}]
    assert [x["outcome"] for x in store.calls()] == [None]
    clock.t = at(13, 10)
    assert run(c) == {"actions": []}  # never rung twice


@pytest.mark.parametrize("exc", [RuntimeError("x"), ValueError("x"), urllib.error.HTTPError("u", 400, "bad", {}, None)])
def test_sure_send_errors_are_not_recorded(exc):
    c, store, kipps, caller, clock = build()

    def fail(*a):
        raise exc
    caller.start_call = fail
    assert run(c) == {"actions": []}
    assert store.calls() == [] and any(e["kind"] == "call_error" for e in store.events())


def test_unsure_nurse_call_is_recorded_and_a_sure_failure_is_not():
    c, store, kipps, caller, clock = build()
    a = store.create_alert("9000000001", "U01", "s")
    clock.t = at(13, 11)

    def fail(*a):
        raise TimeoutError("t")
    caller.start_nurse_call = fail
    r = ladder(c)
    assert r["actions"][0]["uncertain"] is True and r["actions"][0]["call_id"] is None
    assert [(x["alert_id"], x["step"], x["outcome"]) for x in store.nurse_calls()] == [(a, 1, None)]
    c, store, kipps, caller, clock = build()
    store.create_alert("9000000001", "U01", "s")
    clock.t = at(13, 11)

    def refused(*a):
        raise urllib.error.HTTPError("u", 401, "no", {}, None)
    caller.start_nurse_call = refused
    assert ladder(c) == {"actions": []} and store.nurse_calls() == []


def test_two_enrol_rows_with_one_phone_give_one_call():
    c, store, kipps, caller, clock = build()
    store.add_enrol("RD 99", "Same phone", PHONE, "Left", "2026-12-10", "English")
    store.enrol("RD 99", PHONE)
    assert len(store.active_patients()) == 2
    assert len(run(c)["actions"]) == 1 and len(caller.calls) == 1


def test_stop_stored_in_kipps_is_seen_before_a_call():
    c, store, kipps, caller, clock = build()
    kipps.upsert_contact(WA, {"enrol_code": "RD 1", "care_stage": "Enrolled", "language": "Hindi", "consent": False},
                         ["postop", "opted-out"])
    assert run(c) == {"actions": []}  # rehydrate ran although the last one was seconds ago
    assert caller.calls == [] and store.is_opted_out(PHONE)


def test_live_run_with_calls_refreshes_every_time_and_idle_runs_do_not():
    c, store, kipps, caller, clock = build()
    seen = []
    original = kipps.list_contacts
    kipps.list_contacts = lambda tag="postop": seen.append(tag) or original(tag)
    assert len(run(c)["actions"]) == 1 and len(seen) == 1
    clock.t = at(13, 10)
    assert run(c) == {"actions": []} and len(seen) == 1  # nothing to call: no refresh


def test_triage_and_enrol_write_last_reply_at_and_rehydrate_restores_the_touch():
    c, store, kipps, caller, clock = build()
    c.post("/fn/enrol", json={"phone": WA, "code": "RD 1"}, headers=H)
    assert kipps.contacts[WA]["custom_fields"]["last_reply_at"] == "2026-12-12"
    c.post("/fn/triage", json={"phone": WA, "question_type": "symptom", "symptoms": ["pain_increasing"]}, headers=H)
    assert kipps.contacts[WA]["custom_fields"]["last_reply_at"] == "2026-12-12"
    c.post("/fn/triage", json={"phone": WA, "question_type": "instruction", "topic": "T06",
                                "symptoms": "", "unsure": False}, headers=H)
    assert kipps.contacts[WA]["custom_fields"]["last_reply_at"] == "2026-12-12"
    fresh = Store(clock=clock)  # a restart: everything local is gone
    fresh.add_enrol("RD 1", "Patient 1", "", "Right", "2026-12-11", "Hindi")
    assert rehydrate(fresh, kipps) == 1
    assert [e["kind"] for e in fresh.events() if e["phone"] == PHONE] == ["touch"]
    assert rehydrate(fresh, kipps) == 1
    assert [e["kind"] for e in fresh.events() if e["phone"] == PHONE] == ["touch"]  # once
    c2 = TestClient(create_app(Settings(brain_key="secret"), fresh, kipps, FakeCaller(), clock))
    assert run(c2) == {"actions": []}  # the family wrote today: not called


def test_rehydrate_does_not_make_a_touch_for_an_old_reply():
    store, kipps = Store(clock=Clock()), FakeKipps()
    store.add_enrol("RD 1", "P", "", "Right", "2026-12-11", "Hindi")
    kipps.upsert_contact(WA, {"enrol_code": "RD 1", "last_reply_at": "2026-12-11"}, ["postop"])
    assert rehydrate(store, kipps) == 1
    assert not any(e["kind"] == "touch" for e in store.events())


# alerts that survive a restart
def kipps_alert(kipps, summary="l1\nl2\nl3\nhttp://brain.test/ack/abc123", extra=(), phone="919000000001", **fields):
    kipps.upsert_contact(phone, dict({"handoff_summary": summary, "last_rule": "U01"}, **fields),
                         ["needs-nurse", "urgent", *extra])


def test_open_alert_is_restored_with_its_own_id_and_rule():
    clock = Clock()
    store, kipps = Store(clock=clock), FakeKipps()
    kipps_alert(kipps)
    rehydrate(store, kipps, clock())
    a = store.alert("abc123")
    assert a["phone"] == "9000000001" and a["rule_id"] == "U01" and "l2" in a["summary"]
    assert a["created_at"] == T0.astimezone(timezone.utc).isoformat(timespec="seconds") and a["acked_at"] is None
    rehydrate(store, kipps, clock())
    assert len(store.alerts()) == 1  # not twice


def test_restored_alert_without_a_link_gets_a_stable_id():
    store, kipps = Store(clock=Clock()), FakeKipps()
    store.add_enrol("RD 4821", "R", "", "Right", "2026-12-11", "Hindi")
    kipps_alert(kipps, summary="no link here", enrol_code="RD 4821")
    rehydrate(store, kipps)
    rehydrate(store, kipps)
    assert [a["id"] for a in store.alerts()] == ["restored-RD-4821"]


def test_alert_already_in_the_store_is_left_alone():
    store, kipps = Store(clock=Clock()), FakeKipps()
    store.create_alert("9000000001", "U05", "mine", "abc123")
    kipps_alert(kipps)
    rehydrate(store, kipps)
    assert [(a["id"], a["rule_id"]) for a in store.alerts()] == [("abc123", "U05")]


def test_restored_nurse_tags_stop_a_second_ring_of_the_same_step():
    clock = Clock(at(13, 0))
    c, store, kipps, caller, _ = build(clock=clock)
    kipps_alert(kipps, extra=["nurse-called"])
    rehydrate(store, kipps, clock(), [ONCALL, BACKUP])
    assert [(r["step"], r["nurse_phone"], r["outcome"]) for r in store.nurse_calls()] == [(1, ONCALL, None)]
    clock.t = at(13, 10)
    r = ladder(c)  # step 1 was rung before the restart: only the backup is due
    assert [(x["step"], x["nurse_phone"]) for x in r["actions"]] == [(2, BACKUP)]
    assert [x["step"] for x in store.nurse_calls()] == [1, 2]
    kipps_alert(kipps, summary="l\nhttp://x/ack/zzz", extra=["nurse-called", "nurse-called-2"], phone="919000000002")
    rehydrate(store, kipps, clock(), [ONCALL, BACKUP])
    assert sorted((x["alert_id"], x["step"]) for x in store.nurse_calls() if x["alert_id"] == "zzz") == [
        ("zzz", 1), ("zzz", 2)]
    assert ladder(c)["actions"] == []


def test_main_restores_alerts_at_startup_through_rehydrate():
    store, kipps = Store(clock=Clock()), FakeKipps()
    kipps_alert(kipps)
    assert rehydrate(store, kipps, roster=[ONCALL]) == 0 and store.alert("abc123")


def test_ack_by_link_removes_the_alert_tags_and_keeps_needs_nurse():
    c, store, kipps, caller, clock = build()
    a = alert_of(c, store)
    kipps.upsert_contact(WA, {}, ["nurse-called", "nurse-called-2"])
    assert {"urgent", "needs-nurse", "nurse-called"} <= tags(kipps)
    assert c.get(f"/ack/{a}").json() == {"ok": True}
    assert not tags(kipps) & {"urgent", "nurse-called", "nurse-called-2"} and "needs-nurse" in tags(kipps)


def test_ack_from_the_nurse_page_removes_the_alert_tags():
    c, store, kipps, caller, clock = build()
    a = alert_of(c, store)
    assert c.post(f"/nurse/nk/ack/{a}", follow_redirects=False).status_code == 303
    assert not tags(kipps) & {"urgent", "nurse-called"} and "needs-nurse" in tags(kipps)


def test_ack_from_the_nurse_call_removes_the_alert_tags():
    c, store, kipps, caller, clock = build()
    a = alert_of(c, store)
    clock.t = T0 + timedelta(minutes=6)
    ladder(c)
    assert "nurse-called" in tags(kipps)
    c.post("/hook/nurse_call", headers=H, json={"phone": ONCALL, "status": "success", "accepted": True})
    assert store.alert(a)["acked_at"]
    assert not tags(kipps) & {"urgent", "nurse-called", "nurse-called-2"} and "needs-nurse" in tags(kipps)


def test_a_new_urgent_triage_clears_the_old_nurse_called_tags():
    c, store, kipps, caller, clock = build()
    alert_of(c, store)
    kipps.upsert_contact(WA, {}, ["nurse-called", "nurse-called-2"])
    clock.t += timedelta(minutes=31)
    triage_urgent(c)
    assert "urgent" in tags(kipps) and not tags(kipps) & {"nurse-called", "nurse-called-2"}


def test_nurse_step_is_tagged_before_the_call_and_a_failed_tag_still_rings():
    c, store, kipps, caller, clock = build()
    alert_of(c, store)
    seen = []
    original = caller.start_nurse_call
    caller.start_nurse_call = lambda *a: seen.append(set(tags(kipps))) or original(*a)
    clock.t = T0 + timedelta(minutes=6)
    ladder(c)
    assert "nurse-called" in seen[0] and "nurse-called-2" not in seen[0]
    clock.t = T0 + timedelta(minutes=10)
    ladder(c)
    assert "nurse-called-2" in seen[1]
    c, store, kipps, caller, clock = build()
    alert_of(c, store)
    kipps.fail = True
    clock.t = T0 + timedelta(minutes=6)
    assert len(ladder(c)["actions"]) == 1 and len(caller.nurse_calls) == 1  # an urgent alert matters more


def test_one_nurse_number_is_not_rung_for_two_alerts_within_three_minutes():
    c, store, kipps, caller, clock = build()
    store.create_alert("9000000001", "U01", "one")
    store.create_alert("9000000002", "U01", "two")
    clock.t = T0 + timedelta(minutes=6)
    r = ladder(c)
    assert len(r["actions"]) == 1 and len(caller.nurse_calls) == 1
    clock.t += timedelta(minutes=2)
    assert ladder(c)["actions"] == []
    clock.t += timedelta(minutes=2)  # three minutes on: the second alert is rung, the first alert's backup too
    assert sorted(x["step"] for x in ladder(c)["actions"]) == [1, 2] and len(caller.nurse_calls) == 3


def test_hook_with_an_alert_id_acks_without_a_running_call():
    c, store, kipps, caller, clock = build()
    a = store.create_alert("9000000001", "U01", "s")
    r = c.post("/hook/nurse_call", headers=H, json={"alert_id": a, "accepted": "true"}).json()
    assert r["ok"] is True and store.alert(a)["acked_at"]
    b = store.create_alert("9000000002", "U01", "s")
    r = c.post("/hook/nurse_call", headers=H, json={"alert_id": b, "phone": ONCALL, "accepted": "yes"}).json()
    assert r["ok"] is True and store.alert(b)["acked_at"]
    d = store.create_alert("9000000003", "U01", "s")
    assert c.post("/hook/nurse_call", headers=H, json={"alert_id": d, "phone": ONCALL}).json()["ok"] is False
    assert c.post("/hook/nurse_call", headers=H, json={"alert_id": "nope", "accepted": True}).json()["ok"] is False
    assert store.alert(d)["acked_at"] is None


def test_stop_does_not_silence_the_nurse():
    c, store, kipps, caller, clock = build()
    c.post("/fn/enrol", json={"phone": WA, "code": "RD 1"}, headers=H)
    c.post("/fn/stop", json={"phone": WA}, headers=H)
    assert store.is_opted_out(PHONE)
    triage_urgent(c)
    clock.t = T0 + timedelta(minutes=6)
    assert len(ladder(c)["actions"]) == 1 and len(caller.nurse_calls) == 1


def test_kipps_write_drops_the_leading_plus():
    c, store, kipps, caller, clock = build()
    c.post("/fn/touch", json={"phone": "+" + WA}, headers=H)
    assert WA in kipps.contacts and "+" + WA not in kipps.contacts


# B4: caps
def test_bad_caps_fall_back_and_zero_is_kept(monkeypatch):
    assert [_cap(v, 2) for v in ("3", 3, "0", 0, "-1", -5, "abc", None, "")] == [3, 3, 0, 0, 2, 2, 2, 2, 2]
    for name, value in (("MAX_CALLS_PER_RUN", "x"), ("MAX_CALLS_PER_DAY", "-2"), ("MAX_NURSE_CALLS_PER_RUN", "0"),
                        ("MAX_NURSE_CALLS_PER_DAY", "9")):
        monkeypatch.setenv(name, value)
    s = Settings.from_env()
    assert (s.max_calls_per_run, s.max_calls_per_day, s.max_nurse_calls_per_run, s.max_nurse_calls_per_day) == (2, 6, 0, 9)
    for name in ("MAX_CALLS_PER_RUN", "MAX_CALLS_PER_DAY", "MAX_NURSE_CALLS_PER_RUN", "MAX_NURSE_CALLS_PER_DAY"):
        monkeypatch.delenv(name)
    s = Settings.from_env()
    assert (s.max_calls_per_run, s.max_calls_per_day, s.max_nurse_calls_per_run, s.max_nurse_calls_per_day) == (2, 6, 2, 6)
    c, store, kipps, caller, clock = build(patients=3, max_calls_per_run=-1)
    assert len(run(c)["actions"]) == 2  # the negative value became the default of 2


def test_per_run_cap_leaves_the_rest_quiet_for_the_next_run():
    c, store, kipps, caller, clock = build(patients=3)
    r = run(c)
    assert len(r["actions"]) == 2 and r["capped"] == 1 and len(caller.calls) == 2
    rows = c.get("/nurse/today", headers=H).json()["rows"]
    assert [x["list"] for x in rows].count("quiet") == 3  # none of them reached yet, the capped one stays listed
    r = run(c)
    assert len(r["actions"]) == 1 and "capped" not in r and len(caller.calls) == 3


def test_per_day_cap_counts_every_call_including_ones_from_leads():
    c, store, kipps, caller, clock = build(patients=2, max_calls_per_day=3)
    caller.leads = [("9000000001", at(10, 0)), ("9000000002", at(11, 0))]
    r = run(c)
    assert len(r["actions"]) == 1 and r["capped"] == 1
    assert len(caller.calls) == 1


def test_zero_means_no_calls_but_the_handoff_is_never_capped():
    c, store, kipps, caller, clock = build(patients=2, max_calls_per_run=0)
    store.add_call("a", PHONE, "voicemail")
    store.add_call("b", PHONE, "no_answer")
    clock.t = at(14, 0)
    r = run(c)
    assert r["actions"] == [{"action": "mark_unreached", "phone": PHONE}] and r["capped"] == 1
    assert caller.calls == []
    c, store, kipps, caller, clock = build(max_calls_per_day=0)
    assert run(c) == {"actions": [], "capped": 1}


def test_nurse_caps_per_run_and_per_day():
    c, store, kipps, caller, clock = build(max_nurse_calls_per_run=1)
    for i in range(3):
        store.create_alert(f"900000000{i}", "U01", "s")
    clock.t = T0 + timedelta(minutes=6)
    r = ladder(c)
    assert len(r["actions"]) == 1 and r["capped"] == 2
    c, store, kipps, caller, clock = build(max_nurse_calls_per_day=1, max_nurse_calls_per_run=5)
    store.create_alert("9000000001", "U01", "s")
    store.create_alert("9000000002", "U01", "s")
    clock.t = T0 + timedelta(minutes=6)
    r = ladder(c)
    assert len(r["actions"]) == 1 and r["capped"] == 1
    c, store, kipps, caller, clock = build(max_nurse_calls_per_run=0)
    store.create_alert("9000000001", "U01", "s")
    clock.t = T0 + timedelta(minutes=6)
    assert ladder(c) == {"actions": [], "capped": 1} and caller.nurse_calls == []


# Audit additions
def test_two_urgent_messages_ring_the_nurse_once_and_one_ack_covers_both():
    c, store, kipps, caller, clock = build()
    triage_urgent(c)
    clock.t += timedelta(minutes=2)
    triage_urgent(c)
    clock.t += timedelta(minutes=10)
    assert [a["step"] for a in ladder(c)["actions"]] == [1]
    clock.t += timedelta(minutes=1)
    assert ladder(c) == {"actions": []}
    c.get("/ack/" + store.alerts()[0]["id"])
    assert all(a["acked_at"] for a in store.alerts()) and "urgent" not in tags(kipps)
    clock.t += timedelta(minutes=20)
    assert ladder(c) == {"actions": []} and len(caller.nurse_calls) == 1


def test_a_second_message_keeps_the_nurse_called_tag_of_the_running_ladder():
    c, store, kipps, caller, clock = build()
    triage_urgent(c)
    clock.t += timedelta(minutes=5)
    ladder(c)
    triage_urgent(c)
    assert "nurse-called" in tags(kipps)  # so a restart does not ring the same nurse again


def test_an_urgent_message_half_an_hour_later_rings_again():
    c, store, kipps, caller, clock = build()
    triage_urgent(c)
    clock.t += timedelta(minutes=5)
    ladder(c)
    clock.t += timedelta(minutes=30)
    triage_urgent(c)
    clock.t += timedelta(minutes=5)
    assert (store.alerts()[1]["id"], 1) in [(a["alert_id"], a["step"]) for a in ladder(c)["actions"]]


@pytest.mark.parametrize("hh,mm", [(3, 0), (8, 59), (19, 55), (23, 0)])
def test_nurse_alert_waits_for_the_hours_in_which_kipps_calls(hh, mm):
    clock = Clock(at(hh, mm))
    c, store, kipps, caller, _ = build(clock=clock)
    triage_urgent(c)
    if hh == 19:
        clock.t = at(19, 54)
        store._run("update alerts set created_at=?", (at(19, 40).isoformat(),))
        assert [a["step"] for a in ladder(c)["actions"]] == [1]  # still allowed
        store._run("delete from nurse_calls")
        caller.nurse_calls.clear()
        clock.t = at(19, 55)
    else:
        store._run("update alerts set created_at=?", (at(hh, mm).isoformat(),))
        clock.t = at(hh, mm) + timedelta(minutes=5) if hh != 8 else at(8, 59)
        if hh == 8:
            store._run("update alerts set created_at=?", (at(8, 50).isoformat(),))
    assert ladder(c) == {"actions": [], "outside_hours": 1}
    assert caller.nurse_calls == [] and store.nurse_calls() == []
    clock.t = at(9, 0, day=13)
    assert [a["step"] for a in ladder(c)["actions"]] == [1]  # rung in the morning, not lost


def test_a_refused_nurse_call_leaves_no_tag_behind():
    c, store, kipps, caller, clock = build()
    triage_urgent(c)
    clock.t += timedelta(minutes=5)

    def refuse(*a):
        raise urllib.error.HTTPError("u", 400, "bad", {}, None)
    caller.start_nurse_call = refuse
    ladder(c)
    assert "nurse-called" not in tags(kipps) and "urgent" in tags(kipps)


def test_an_unreadable_reply_counts_as_a_placed_call():
    c, store, kipps, caller, clock = build()

    def garbled(*a):
        raise json.JSONDecodeError("x", "<html>", 0)
    caller.start_call = garbled
    store._run("delete from events")
    assert run(c)["actions"][0]["uncertain"] is True and len(store.calls()) == 1


def test_a_message_before_nine_does_not_cancel_the_check_in_call():
    clock = Clock(at(7, 0))
    c, store, kipps, caller, _ = build(clock=clock)
    kipps.upsert_contact(WA, {"enrol_code": "RD 1"}, ["postop"])
    c.post("/fn/touch", headers=H, json={"phone": WA})
    clock.t = at(13, 5)
    assert [a["action"] for a in run(c)["actions"]] == ["call"]


def test_live_without_a_campaign_only_plans():
    from brain.kipps import HttpKipps
    clock, kipps = Clock(), HttpKipps("k")
    kipps._send = lambda req: {"results": [], "next": None}
    store = Store(clock=clock)
    store.add_enrol("RD 1", "P", PHONE, "Right", "2026-12-11", "Hindi")
    store.enrol("RD 1", PHONE)
    store.create_alert(PHONE, "U01", "s")
    s = Settings(brain_key="secret", kipps_api_key="k", calls_live=True, nurse_roster=[ONCALL])
    c = TestClient(create_app(s, store, kipps, now=clock))
    clock.t += timedelta(minutes=5)
    assert run(c)["dry_run"] and ladder(c)["dry_run"]
    assert store.calls() == [] and store.nurse_calls() == []
