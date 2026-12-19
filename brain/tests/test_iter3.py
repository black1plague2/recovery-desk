"""Iteration 3: day aware triage, silence calls, call hook, nurse list. No network, fixed clocks."""
import socket
from datetime import date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from brain import rules
from brain.app import Settings, call_outcome, create_app
from brain.caller import CampaignCaller, FakeCaller
from brain.days import IST, post_op_day
from brain.kipps import FakeKipps
from brain.silence import Action, Attempt, plan_calls
from brain.store import Store

H = {"X-Brain-Key": "secret"}
PHONE = "9876543210"


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("network used in a test")
    monkeypatch.setattr(socket, "create_connection", boom)
    monkeypatch.setattr(socket, "getaddrinfo", boom)


def at(hh, mm=0, day=12):
    return datetime(2026, 12, day, hh, mm, tzinfo=IST)


# days
def test_post_op_day():
    assert post_op_day("2026-12-11", date(2026, 12, 11)) == 0
    assert post_op_day("2026-12-11", date(2026, 12, 14)) == 3
    assert post_op_day("2026-12-11", at(23, 30, day=13)) == 2
    assert post_op_day("2026-12-11", datetime(2026, 12, 12, 20, 0).replace(tzinfo=None)) == 1
    for bad in (None, "", "soon", 5, "2026-12-30"):  # last one is in the future
        assert post_op_day(bad, date(2026, 12, 14)) is None


# A2
def slots(**kw):
    s = {"question_type": "symptom", "topic": None, "symptoms": ["vision_worse_than_yesterday"],
         "pain_score": None, "pain_trend": None, "unsure": False, "text": "dhundla"}
    s.update(kw)
    return s


def test_u09_fires_inside_first_two_weeks():
    for day in (1, 3, 14):
        d = rules.triage(slots(), day=day)
        assert (d.level, d.rule_id, d.patient_line_key) == ("Urgent", "U09", "urgent")


def test_u09_not_after_two_weeks_or_on_surgery_day():
    for day in (0, 15, 20):
        d = rules.triage(slots(), day=day)
        assert (d.level, d.rule_id) == ("Same day", "S01")


def test_u09_unknown_day_fails_safe_to_urgent():
    assert rules.triage(slots(), day=None).rule_id == "U09"
    assert rules.triage(slots()).rule_id == "U09"
    assert rules.triage(slots(), day="3").rule_id == "U09"


def test_u09_comes_after_u01_to_u08_and_before_s_rules():
    assert rules.triage(slots(symptoms=["vision_worse_than_yesterday", "flashes"]), day=3).rule_id == "U02"
    assert rules.triage(slots(symptoms=["vision_worse_than_yesterday", "pain_increasing"]), day=3).rule_id == "U07"
    assert rules.triage(slots(urgent_requested=True), day=3).rule_id == "U08"
    assert rules.triage(slots(about_someone_else=True), day=3).rule_id == "U09"  # flags never hide a red flag
    assert rules.RULE_TEXT["U09"] == "vision worse than yesterday in the first two weeks"


# A3
def patient(**kw):
    p = {"phone": PHONE, "name": "Ramesh", "stage": "Enrolled", "opted_out": 0,
         "surgery_date": "2026-12-11", "last_contact": None}
    p.update(kw)
    return p


def attempt(hh, mm, outcome):
    return Attempt(at(hh, mm), outcome)


CALL = [Action("call", PHONE)]
UNREACHED = [Action("mark_unreached", PHONE)]


def test_quiet_day_one_patient_gets_a_call_after_one():
    assert plan_calls([patient()], at(13, 5), {}) == CALL
    assert plan_calls([patient()], at(12, 59), {}) == []


def test_patient_who_wrote_today_is_left_alone():
    assert plan_calls([patient(last_contact=at(10, 0))], at(13, 5), {}) == []
    assert plan_calls([patient(last_contact=at(8, 59))], at(13, 5), {}) == CALL  # before 09:00 does not count
    assert plan_calls([patient(last_contact=at(8, 59, day=11))], at(13, 5), {}) == CALL


def test_not_due_cases():
    assert plan_calls([patient(opted_out=1)], at(13, 5), {}) == []
    assert plan_calls([patient(stage="Recovered")], at(13, 5), {}) == []
    assert plan_calls([patient(stage=None)], at(13, 5), {}) == []
    assert plan_calls([patient(surgery_date="2026-12-12")], at(13, 5), {}) == []  # day 0
    assert plan_calls([patient(surgery_date="soon")], at(13, 5), {}) == []
    assert plan_calls([patient()], at(21, 0), {}) == []
    assert plan_calls([patient()], at(3, 0), {}) == []


def test_voicemail_retry_after_thirty_minutes():
    att = {PHONE: [attempt(13, 5, "voicemail")]}
    assert plan_calls([patient()], at(13, 20), att) == []
    assert plan_calls([patient()], at(13, 40), att) == CALL
    assert plan_calls([patient()], at(20, 30), att) == []  # never calls late


@pytest.mark.parametrize("outcome", ["voicemail", "no_answer", "busy", "failed"])
def test_every_failed_outcome_allows_retry(outcome):
    assert plan_calls([patient()], at(14, 0), {PHONE: [attempt(13, 5, outcome)]}) == CALL


def test_running_call_blocks_then_counts_as_failed_after_thirty_minutes():
    att = {PHONE: [attempt(13, 5, None)]}
    assert plan_calls([patient()], at(13, 20), att) == []
    assert plan_calls([patient()], at(13, 40), att) == CALL


def test_two_failed_calls_mark_unreached_once():
    att = {PHONE: [attempt(13, 5, "voicemail"), attempt(13, 40, "no_answer")]}
    assert plan_calls([patient()], at(13, 41), att) == UNREACHED
    assert plan_calls([patient()], at(21, 0), att) == UNREACHED  # still no call, but the handoff happens
    att[PHONE].append(Attempt(at(13, 42), "unreached"))
    assert plan_calls([patient()], at(13, 50), att) == []


def test_second_call_still_running_waits():
    att = {PHONE: [attempt(13, 5, "voicemail"), attempt(13, 40, None)]}
    assert plan_calls([patient()], at(13, 50), att) == []


def test_answered_call_stops_the_day_and_yesterday_is_ignored():
    assert plan_calls([patient()], at(15, 0), {PHONE: [attempt(13, 5, "answered")]}) == []
    old = {PHONE: [Attempt(at(13, 5, day=11), "voicemail"), Attempt(at(13, 40, day=11), "voicemail")]}
    assert plan_calls([patient()], at(13, 5), old) == CALL


def test_plan_keeps_patient_order():
    ps = [patient(phone="1111111111"), patient(phone="2222222222", opted_out=1), patient(phone="3333333333")]
    assert [a.phone for a in plan_calls(ps, at(14, 0), {})] == ["1111111111", "3333333333"]


# A6
def test_campaign_caller_request_shape_no_network():
    req = CampaignCaller("KEY", "camp-1").build_request(PHONE, "Ramesh", "Hindi", 2)
    assert req.full_url == "https://backend.kipps.ai/campaign/webhook/camp-1/dndnode_1/inbound/"
    assert req.get_method() == "POST"
    assert req.get_header("Authorization") == "Api-Key KEY"
    assert req.get_header("User-agent") == "RecoveryDesk/1.0"
    import json
    assert json.loads(req.data) == {"phone": "+919876543210", "first_name": "Ramesh",
                                    "language": "Hindi", "day": 2}


def test_fake_caller_records():
    c = FakeCaller()
    assert c.start_call(PHONE, "R", "Hindi", 1) == "fake-1"
    assert c.calls == [{"phone": PHONE, "name": "R", "language": "Hindi", "day": 1}]


def test_campaign_caller_only_built_when_live_and_configured():
    def caller_of(**kw):
        return create_app(Settings(brain_key="secret", **kw), Store(), FakeKipps()).state.caller
    assert isinstance(caller_of(), FakeCaller)
    assert isinstance(caller_of(kipps_api_key="k", call_campaign="c"), FakeCaller)  # not live
    assert isinstance(caller_of(calls_live=True, kipps_api_key="k"), FakeCaller)  # no campaign
    assert isinstance(caller_of(calls_live=True, call_campaign="c"), FakeCaller)  # no key
    assert isinstance(caller_of(calls_live=True, kipps_api_key="k", call_campaign="c"), CampaignCaller)


def test_settings_read_the_live_switch_from_env(monkeypatch):
    monkeypatch.delenv("CALLS_LIVE", raising=False)
    monkeypatch.delenv("KIPPS_CALL_CAMPAIGN", raising=False)
    assert Settings.from_env().calls_live is False
    monkeypatch.setenv("CALLS_LIVE", "1")
    monkeypatch.setenv("KIPPS_CALL_CAMPAIGN", "abc")
    s = Settings.from_env()
    assert s.calls_live is True and s.call_campaign == "abc"
    monkeypatch.setenv("CALLS_LIVE", "0")
    assert Settings.from_env().calls_live is False


# endpoints
class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture
def env():
    clock = Clock(at(13, 5))
    store, kipps, caller = Store(clock=clock), FakeKipps(), FakeCaller()
    store.add_enrol("RD 4821", "Ramesh Kumar", PHONE, "Right", "2026-12-11", "Hindi", age="68")
    store.enrol("RD 4821", PHONE)
    settings = Settings(brain_key="secret", clinic="Shanti Eye Clinic", clinic_phone="0123", reply_by="6 PM",
                        base_url="http://brain.test")
    return TestClient(create_app(settings, store, kipps, caller, clock)), store, kipps, caller, clock


@pytest.mark.parametrize("method,path", [("post", "/tasks/silence"), ("post", "/hook/call"), ("get", "/nurse/today")])
@pytest.mark.parametrize("headers", [{}, {"X-Brain-Key": "wrong"}])
def test_new_endpoints_need_the_key(env, method, path, headers):
    assert getattr(env[0], method)(path, headers=headers).status_code == 401


@pytest.mark.parametrize("raw,outcome", [
    ("SUCCESS", "answered"), ("answered", "answered"), ("VOICEMAIL", "voicemail"), ("NO_ANSWER", "no_answer"),
    ("not answered", "no_answer"), ("NOT_ANSWERED", "no_answer"), ("BUSY", "failed"), ("", "failed"), (None, "failed")])
def test_call_status_mapping(raw, outcome):
    assert call_outcome(raw) == outcome


def silence(c):
    return c.post("/tasks/silence", headers=H).json()["actions"]


# A4
def test_voicemail_is_a_failed_attempt_and_retries_follow_the_clock(env):
    c, store, kipps, caller, clock = env
    assert silence(c) == [{"action": "call", "phone": PHONE, "call_id": "fake-1"}]
    assert caller.calls == [{"phone": PHONE, "name": "Ramesh Kumar", "language": "Hindi", "day": 1}]
    assert silence(c) == []  # call still running
    r = c.post("/hook/call", json={"to_phone_number": "+919876543210", "end_status": "VOICEMAIL"}, headers=H).json()
    assert r == {"ok": True, "outcome": "voicemail"}
    assert [x["outcome"] for x in store.calls()] == ["voicemail"]
    clock.t = at(13, 20)
    assert silence(c) == []
    clock.t = at(13, 40)
    assert len(silence(c)) == 1 and len(caller.calls) == 2
    c.post("/hook/call", json={"phone": PHONE, "status": "NO_ANSWER"}, headers=H)
    clock.t = at(13, 41)
    assert silence(c) == [{"action": "mark_unreached", "phone": PHONE}]
    assert silence(c) == [] and len(caller.calls) == 2
    cf = kipps.contacts["919876543210"]
    assert {"unreached", "needs-nurse"} <= set(cf["tags"])
    assert "care_stage" not in cf["custom_fields"]
    assert "Unreached: 2 calls, no answer" in cf["custom_fields"]["handoff_summary"]
    assert store.get_by_phone(PHONE)["stage"] == "Enrolled"


def test_answered_call_with_a_touch_stops_further_calls(env):
    c, store, kipps, caller, clock = env
    silence(c)
    clock.t = at(13, 6)
    c.post("/fn/touch", json={"phone": PHONE}, headers=H)  # the voice agent's touch: a person was reached
    r = c.post("/hook/call", json={"phone": PHONE, "status": "SUCCESS"}, headers=H).json()
    assert r["outcome"] == "answered"
    assert any(e["kind"] == "touch" and e["phone"] == PHONE for e in store.events())
    clock.t = at(18, 0)
    assert silence(c) == [] and len(caller.calls) == 1


def test_hook_without_a_phone_is_ignored_and_unknown_status_is_failed(env):
    c, store, *_ = env
    assert c.post("/hook/call", json={"status": "SUCCESS"}, headers=H).json() == {"ok": False}
    assert c.post("/hook/call", content="nope", headers={**H, "Content-Type": "application/json"}).json() == {"ok": False}
    silence(c)  # a call must be running for a result to land
    assert c.post("/hook/call", json={"phone": PHONE, "status": "weird"}, headers=H).json()["outcome"] == "failed"


def test_patient_who_writes_is_not_called(env):
    c, store, kipps, caller, clock = env
    c.post("/fn/touch", json={"phone": PHONE}, headers=H)
    assert silence(c) == [] and caller.calls == []


def test_caller_failure_is_not_recorded_so_next_run_retries(env):
    c, store, kipps, caller, clock = env

    def boom(*a):
        raise RuntimeError("down")
    caller.start_call = boom
    assert silence(c) == []
    assert store.calls() == [] and any(e["kind"] == "call_error" for e in store.events())


def test_triage_uses_the_day_from_the_enrol_record(env):
    c, store, kipps, caller, clock = env
    body = dict(slots(), phone=PHONE)
    assert c.post("/fn/triage", json=body, headers=H).json()["rule_id"] == "U09"  # day 1
    store.add_enrol("RD 1111", "Sita", "9111111111", "Left", "2026-11-20", "English")
    store.enrol("RD 1111", "9111111111")
    r = c.post("/fn/triage", json=dict(body, phone="9111111111"), headers=H).json()
    assert r["rule_id"] == "S01"  # day 22
    summary = kipps.contacts["9111111111"]["custom_fields"]["handoff_summary"]
    assert "day 22 after cataract" in summary.splitlines()[0]
    assert c.post("/fn/triage", json=dict(body, phone="9000000000"), headers=H).json()["rule_id"] == "U09"  # unknown day


# A5
def test_nurse_list_orders_urgent_first_and_reports_median(env):
    c, store, kipps, caller, clock = env
    store.add_enrol("RD 2", "Sita", "9111111111", "Left", "2026-12-08", "English")
    store.enrol("RD 2", "9111111111")
    store.add_enrol("RD 3", "Gita", "9222222222", "Left", "2026-12-09", "English")
    store.enrol("RD 3", "9222222222")
    store.set_stage("9222222222", "Query open")
    store.set_stage("9222222222", "With nurse")
    # two alerts acked after 10 and 20 minutes
    clock.t = at(9, 0)
    a1, a2 = store.create_alert("9111111111"), store.create_alert("9222222222")
    clock.t = at(9, 10)
    store.ack(a1)
    clock.t = at(9, 20)
    store.ack(a2)
    # one alert still open, one patient unreached, one same day with nurse
    clock.t = at(12, 0)
    store.log_event(PHONE, "triage", "Urgent", "U09")
    store.create_alert(PHONE, "U09")
    store.log_event("9222222222", "triage", "Same day", "S01")
    clock.t = at(13, 41)
    store.add_call("u1", "9111111111", "unreached")
    clock.t = at(14, 0)
    data = c.get("/nurse/today", headers=H).json()
    assert [r["list"] for r in data["rows"]] == ["urgent", "unreached", "same_day"]
    first = data["rows"][0]
    assert first["name"] == "Ramesh Kumar" and first["day"] == 1 and first["eye"] == "Right"
    assert first["language"] == "Hindi" and first["since"] == 120 and "U09" in first["reason"]
    assert data["rows"][1]["reason"] == "Unreached: 2 calls, no answer" and data["rows"][1]["since"] == 19
    assert data["rows"][2]["since"] == 120 and data["rows"][2]["day"] == 3
    assert data["red_flag_to_human"] == {"median_minutes": 15.0, "acked": 2, "unacked": 1}


def test_nurse_list_quiet_patients_and_html(env):
    c, store, kipps, caller, clock = env
    store.add_enrol("RD 9", "<b>Raj</b>", "9333333333", "Left", "2026-12-10", "English")
    store.enrol("RD 9", "9333333333")
    store.log_event("9333333333", "touch")  # wrote at 13:05, not quiet
    clock.t = at(13, 20)
    data = c.get("/nurse/today", headers=H).json()
    assert [(r["list"], r["name"], r["since"]) for r in data["rows"]] == [("quiet", "Ramesh Kumar", 20)]
    assert data["red_flag_to_human"] == {"median_minutes": None, "acked": 0, "unacked": 0}
    page = c.get("/nurse/today?format=html", headers=H)
    assert page.headers["content-type"].startswith("text/html")
    assert "<table" in page.text and "Ramesh Kumar" in page.text and "none yet" in page.text
    store.log_event(PHONE, "touch")
    store.set_stage("9333333333", "Query open")
    assert c.get("/nurse/today", headers=H).json()["rows"] == []


def test_nurse_html_escapes_names(env):
    c, store, *_ = env
    store.add_enrol("RD 9", "<b>Raj</b>", "9333333333", "Left", "2026-12-10", "English")
    store.enrol("RD 9", "9333333333")
    assert "<b>Raj</b>" not in c.get("/nurse/today?format=html", headers=H).text


# review fixes
def test_u09_negative_day_fails_safe():
    assert rules.triage(slots(), day=-1).rule_id == "U09"
    assert rules.triage(slots(), day=-30).level == "Urgent"
    assert rules.triage(slots(), day=0).rule_id == "S01"


def real_kipps_env(clock, **kw):
    """Real HttpKipps object (never called) with calls not live: dry run by default."""
    from brain.kipps import HttpKipps
    store = Store(clock=clock)
    store.add_enrol("RD 4821", "Ramesh Kumar", PHONE, "Right", "2026-12-11", "Hindi")
    store.enrol("RD 4821", PHONE)
    caller = FakeCaller()
    app = create_app(Settings(brain_key="secret"), store, HttpKipps("k"), caller, clock, **kw)
    return TestClient(app), store, caller


def test_dry_run_plans_only_and_records_nothing():
    clock = Clock(at(13, 5))
    c, store, caller = real_kipps_env(clock)
    assert c.app.state.settings.calls_live is False
    r = c.post("/tasks/silence", headers=H).json()
    assert r == {"actions": [{"action": "call", "phone": PHONE}], "dry_run": True}
    assert caller.calls == [] and store.calls() == []
    store.add_call("a", PHONE, "voicemail")
    store.add_call("b", PHONE, "no_answer")
    before = store.calls()
    clock.t = at(14, 0)
    r = c.post("/tasks/silence", headers=H).json()  # a real write would hit the network and fail the test
    assert r["actions"] == [{"action": "mark_unreached", "phone": PHONE}] and r["dry_run"] is True
    assert store.calls() == before and not any(e["kind"].startswith("unreached") for e in store.events())


def test_injected_fakes_are_not_a_dry_run(env):
    c, store, kipps, caller, clock = env
    assert "dry_run" not in c.post("/tasks/silence", headers=H).json()
    assert len(store.calls()) == 1


def test_failed_attempt_retries_thirty_minutes_after_it_ended():
    att = {PHONE: [Attempt(at(13, 5), "voicemail", at(13, 25))]}
    assert plan_calls([patient()], at(13, 40), att) == []
    assert plan_calls([patient()], at(13, 55), att) == CALL
    old = {PHONE: [Attempt(at(13, 5), "voicemail")]}  # no ended_at: from the start
    assert plan_calls([patient()], at(13, 40), old) == CALL


def test_ended_at_is_stored_and_read_back(env):
    c, store, kipps, caller, clock = env
    silence(c)
    clock.t = at(13, 25)
    c.post("/hook/call", json={"phone": PHONE, "status": "VOICEMAIL"}, headers=H)
    from brain.nurse import attempts_by_phone
    a = attempts_by_phone(store.calls())[PHONE][0]
    assert a.ended_at == at(13, 25)
    clock.t = at(13, 40)
    assert silence(c) == []  # 15 minutes after the failure
    clock.t = at(13, 55)
    assert len(silence(c)) == 1


def test_unreached_summary_says_no_result_when_a_call_never_reported(env):
    c, store, kipps, caller, clock = env
    silence(c)  # first call never gets a webhook
    clock.t = at(13, 40)
    silence(c)  # counts as failed, second call
    c.post("/hook/call", json={"phone": PHONE, "status": "NO_ANSWER"}, headers=H)
    clock.t = at(14, 20)
    assert silence(c) == [{"action": "mark_unreached", "phone": PHONE}]
    assert "2 calls, no result" in kipps.contacts["919876543210"]["custom_fields"]["handoff_summary"]
    rows = c.get("/nurse/today", headers=H).json()["rows"]
    assert rows[0]["reason"] == "Unreached: 2 calls, no result"


def test_hook_without_a_running_call_invents_nothing(env):
    c, store, *_ = env
    r = c.post("/hook/call", json={"phone": PHONE, "status": "SUCCESS"}, headers=H).json()
    assert r == {"ok": False, "reason": "no running call"}
    assert store.calls() == [] and any(e["kind"] == "call_result_unmatched" for e in store.events())
    assert not any(e["kind"] == "touch" for e in store.events())


def test_hook_matches_by_call_id_and_ignores_duplicates(env):
    c, store, kipps, caller, clock = env
    store.add_call("lead-1", PHONE)
    clock.t = at(13, 6)
    store.add_call("lead-2", PHONE)
    r = c.post("/hook/call", json={"phone": PHONE, "lead_id": "lead-1", "status": "VOICEMAIL"}, headers=H).json()
    assert r["outcome"] == "voicemail"
    assert [(x["provider_id"], x["outcome"]) for x in store.calls()] == [("lead-1", "voicemail"), ("lead-2", None)]
    again = c.post("/hook/call", json={"phone": PHONE, "call_id": "lead-1", "status": "SUCCESS"}, headers=H).json()
    assert again == {"ok": True, "duplicate": True}
    assert store.calls()[0]["outcome"] == "voicemail"
    assert not any(e["kind"] == "touch" for e in store.events())
    store.log_event(PHONE, "touch")  # the agent finished the check in
    c.post("/hook/call", json={"phone": PHONE, "status": "SUCCESS"}, headers=H)  # no id: newest running
    assert store.calls()[1]["outcome"] == "answered"


def test_add_call_never_replaces():
    store = Store()
    store.add_call("same", PHONE)
    store.add_call("same", PHONE, "voicemail")
    rows = store.calls()
    assert len(rows) == 2 and rows[0]["id"] != rows[1]["id"]
    assert [r["provider_id"] for r in rows] == ["same", "same"]


def test_unreached_marker_only_after_a_good_kipps_write(env):
    c, store, kipps, caller, clock = env
    store.add_call("a", PHONE, "voicemail")
    store.add_call("b", PHONE, "no_answer")
    clock.t = at(14, 0)
    kipps.fail = True
    assert silence(c) == []
    assert not any(x["outcome"] == "unreached" for x in store.calls())
    assert any(e["kind"] == "unreached_write_failed" for e in store.events())
    kipps.fail = False
    assert silence(c) == [{"action": "mark_unreached", "phone": PHONE}]
    assert silence(c) == []


def test_busy_run_returns_at_once(env):
    c, store, kipps, caller, clock = env
    seen = {}

    def slow(*a):
        seen["inner"] = c.post("/tasks/silence", headers=H).json()  # a second run while the first holds the lock
        return "slow-1"
    caller.start_call = slow
    assert len(silence(c)) == 1
    assert seen["inner"] == {"actions": [], "busy": True}
    assert len(store.calls()) == 1


def test_opt_out_is_rechecked_before_each_call(env):
    c, store, kipps, caller, clock = env
    store.add_enrol("RD 2", "Sita", "9111111111", "Left", "2026-12-10", "English")
    store.enrol("RD 2", "9111111111")
    first = caller.start_call

    def stop_second(phone, *a):
        store.opt_out("9111111111")  # writes STOP while the first call is being placed
        return first(phone, *a)
    caller.start_call = stop_second
    assert [a["phone"] for a in silence(c)] == [PHONE]
    assert len(store.calls()) == 1


def test_alert_keeps_its_own_rule(env):
    c, store, kipps, caller, clock = env
    r = c.post("/fn/triage", json=dict(slots(), phone=PHONE), headers=H).json()
    assert r["rule_id"] == "U09" and store.alerts()[0]["rule_id"] == "U09"
    store.log_event(PHONE, "triage", "Urgent", "U03")  # a later triage must not change the alert row
    rows = c.get("/nurse/today", headers=H).json()["rows"]
    assert "U09" in rows[0]["reason"] and "U03" not in rows[0]["reason"]


def test_red_flag_metric_uses_the_ack_day(env):
    c, store, kipps, caller, clock = env
    clock.t = at(23, 50, day=11)
    a = store.create_alert(PHONE, "U03")
    clock.t = at(0, 10, day=12)  # acked after midnight IST: counts for today, 20 minutes
    store.ack(a)
    clock.t = at(9, 0, day=12)
    b = store.create_alert(PHONE, "U03")
    clock.t = at(9, 5, day=11)  # an ack dated yesterday does not count
    store.ack(b)
    clock.t = at(14, 0, day=12)
    assert c.get("/nurse/today", headers=H).json()["red_flag_to_human"]["median_minutes"] == 20.0
