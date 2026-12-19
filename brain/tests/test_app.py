import json
import socket
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from brain.app import Settings, create_app
from brain.kipps import FakeKipps, HttpKipps
from brain.store import Store

FIX = {f["id"]: f for f in json.loads((Path(__file__).parent / "fixtures" / "messages.json").read_text(encoding="utf-8"))}
H = {"X-Brain-Key": "secret"}
PHONE = "919876543210"


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("network used in a test")
    monkeypatch.setattr(socket, "create_connection", boom)
    monkeypatch.setattr(socket, "getaddrinfo", boom)


@pytest.fixture
def env():
    store, kipps = Store(), FakeKipps()
    store.add_enrol("RD 4821", "Ramesh Kumar", PHONE, "Right", "2026-12-11", "Hindi", age="68")
    settings = Settings(brain_key="secret", clinic="Shanti Eye Clinic", clinic_phone="0123", reply_by="6 PM",
                        base_url="http://brain.test")
    return TestClient(create_app(settings, store, kipps)), store, kipps


# A6
@pytest.mark.parametrize("path", ["/fn/enrol", "/fn/touch", "/fn/triage", "/fn/stop"])
@pytest.mark.parametrize("headers", [{}, {"X-Brain-Key": "wrong"}, {"X-Brain-Key": ""}])
def test_fn_rejects_bad_key(env, path, headers):
    client = env[0]
    assert client.post(path, json={}, headers=headers).status_code == 401


def test_no_configured_key_refuses_everything():
    c = TestClient(create_app(Settings(brain_key=""), Store(), FakeKipps()))
    assert c.post("/fn/touch", json={}, headers={"X-Brain-Key": ""}).status_code == 401


def test_enrol_fixtures_36_37(env):
    c, store, kipps = env
    r = c.post("/fn/enrol", json={"code": "RD 4821", "phone": PHONE}, headers=H).json()
    assert r["ok"] and r["language"] == "hi" and "Recovery Desk" in r["patient_line"]
    k = kipps.contacts[PHONE]
    assert "postop" in k["tags"] and k["custom_fields"]["care_stage"] == "Enrolled"
    bad = c.post("/fn/enrol", json={"code": "RD 0000", "phone": PHONE}, headers=H).json()
    assert not bad["ok"] and "check the code" in bad["patient_line"]


def test_stop_fixture_38(env):
    c, store, kipps = env
    c.post("/fn/enrol", json={"code": "RD 4821", "phone": PHONE}, headers=H)
    r = c.post("/fn/stop", json={"phone": PHONE, "language": "Hindi"}, headers=H).json()
    assert r["ok"] and "0123" in r["patient_line"] and "Recovery Desk" in r["patient_line"]
    assert store.is_opted_out(PHONE)
    assert "opted-out" in kipps.contacts[PHONE]["tags"]


def test_wrong_code_line_is_bilingual(env):
    bad = env[0].post("/fn/enrol", json={"code": "RD 0000", "phone": PHONE}, headers=H).json()
    assert "Kripya card par likha code" in bad["patient_line"]


def test_touch_fixture_40(env):
    c, store, kipps = env
    assert c.post("/fn/touch", json={"phone": PHONE}, headers=H).json() == {"ok": True}
    assert "last_reply_at" in kipps.contacts[PHONE]["custom_fields"]


def test_optout_fixture_38(env):
    c, store, kipps = env
    c.post("/fn/enrol", json={"code": "RD 4821", "phone": PHONE}, headers=H)
    store.opt_out(PHONE)
    assert store.is_opted_out(PHONE)


def enrolled(c):
    c.post("/fn/enrol", json={"code": "RD 4821", "phone": PHONE}, headers=H)


def test_triage_urgent_flow(env):
    c, store, kipps = env
    enrolled(c)
    slots = dict(FIX[19]["slots"], phone=PHONE)
    r = c.post("/fn/triage", json=slots, headers=H).json()
    assert (r["level"], r["rule_id"]) == ("Urgent", "U07")
    assert "108" in r["patient_line"] and "Shanti Eye Clinic" in r["patient_line"]
    assert r["patient_line"].startswith("Ise turant nurse ko batana")  # patient is Hindi, Roman script
    assert "summary" not in r and "alert_id" not in r and "/ack/" not in str(r)  # agent never sees the ack link
    cf = kipps.contacts[PHONE]["custom_fields"]
    import re as _re
    alert_id = _re.search(r"/ack/([\w-]+)", cf["handoff_summary"]).group(1)
    assert "http://brain.test/ack/" in cf["handoff_summary"]
    assert cf["care_stage"] == "Urgent" and cf["triage_level"] == "Urgent" and cf["last_rule"] == "U07"
    assert {"needs-nurse", "urgent"} <= set(kipps.contacts[PHONE]["tags"])
    assert store.get_by_phone(PHONE)["stage"] == "Urgent"
    assert c.get(f"/ack/{alert_id}").json() == {"ok": True}
    assert c.get("/ack/unknown").status_code == 404
    assert store.events()[-2]["rule_id"] == "U07" or any(e["rule_id"] == "U07" for e in store.events())


def test_triage_routine_has_no_model_line(env):
    c, store, kipps = env
    enrolled(c)
    r = c.post("/fn/triage", json=dict(FIX[1]["slots"], phone=PHONE), headers=H).json()
    assert r["level"] == "Routine" and r["allowed_answer_topic"] == "T01" and r["patient_line"] is None
    assert store.get_by_phone(PHONE)["stage"] == "Resolved"


def test_triage_same_day_then_urgent_then_recovered_stays(env):
    c, store, kipps = env
    enrolled(c)
    r = c.post("/fn/triage", json=dict(FIX[21]["slots"], phone=PHONE), headers=H).json()
    assert r["level"] == "Same day" and "6 PM" in r["patient_line"]
    assert store.get_by_phone(PHONE)["stage"] == "With nurse"
    c.post("/fn/triage", json=dict(FIX[11]["slots"], phone=PHONE), headers=H)  # With nurse -> Urgent is illegal
    assert store.get_by_phone(PHONE)["stage"] == "With nurse"  # decision still Urgent, stage not corrupted


def test_triage_never_returns_free_text_and_garbage_is_same_day(env):
    c = env[0]
    r = c.post("/fn/triage", content="not json", headers={**H, "Content-Type": "application/json"}).json()
    assert r["level"] == "Same day"
    assert r["patient_line"] in {
        __import__("brain.lines", fromlist=["x"]).patient_line(k, l, clinic="Shanti Eye Clinic", time="6 PM", clinic_phone="0123")
        for k in ("same_day", "not_in_sheet") for l in ("en", "hi")}


def test_kipps_outage_does_not_change_answer(env):
    c, store, kipps = env
    enrolled(c)
    kipps.fail = True
    r = c.post("/fn/triage", json=dict(FIX[11]["slots"], phone=PHONE), headers=H).json()
    assert r["level"] == "Urgent"
    assert any(e["kind"] == "kipps_error" for e in store.events())


def test_http_kipps_request_shape_no_network():
    k = HttpKipps("KEY")
    req = k.build_request("PATCH", "/api/v1/contacts/contacts/7/", {"tags": ["urgent"]})
    assert req.full_url == "https://backend.kipps.ai/api/v1/contacts/contacts/7/"
    assert req.get_header("Authorization") == "Api-Key KEY" and req.get_method() == "PATCH"


def test_lang_accepts_hindi_spellings():
    from brain.app import _lang
    for v in ("hi", "Hindi", "Hinglish", "हिंदी", "हिन्दी"):
        assert _lang(v) == "hi"
    for v in ("en", "English", "", None):
        assert _lang(v) == "en"


def test_hindi_replies_go_out_as_ascii_escapes():
    from brain.app import AsciiJSONResponse
    body = AsciiJSONResponse({"patient_line": "कृपया जुड़े"}).body
    assert all(b < 128 for b in body)
    import json
    assert json.loads(body)["patient_line"] == "कृपया जुड़े"
