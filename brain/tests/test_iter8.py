"""Iteration 8: family edge cases (code spelling, code in use, opted out triage, phone formats)."""
import socket
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from brain import lines
from brain.app import Settings, create_app
from brain.caller import FakeCaller
from brain.days import IST
from brain.kipps import FakeKipps
from brain.store import Store, norm_phone

H = {"X-Brain-Key": "secret"}
FIRST = "919876543210"
SECOND = "919111111111"
T0 = datetime(2026, 12, 13, 13, 5, tzinfo=IST)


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


def seeded(language="Hindi"):
    store = Store(clock=lambda: T0)
    store.add_enrol("RD 4821", "Ramesh", "", "Right", "2026-12-11", language)
    return store


def client(store, kipps, *, hindi_script="roman", caller=None, clock=None):
    settings = Settings(brain_key="secret", clinic="Shanti Eye Clinic", hindi_script=hindi_script)
    return TestClient(create_app(settings, store, kipps, caller or FakeCaller(), clock or (lambda: T0)))


# F2: loose enrol code spellings and unknown codes
@pytest.mark.parametrize("spelling", [
    "RD 4821", "RD4821", "rd 4821", "Rd-4821", "RD  4821", "START RD 4821", "RD ४८२१",
])
def test_enrol_code_spellings_normalise_to_rd_4821(spelling):
    store, kipps = seeded(), FakeKipps()
    r = client(store, kipps).post("/fn/enrol", headers=H, json={"phone": FIRST, "code": spelling}).json()
    assert r["ok"] is True and r["language"] == "hi"
    assert store.get_by_phone(FIRST)["code"] == "RD 4821"
    assert kipps.contacts[FIRST]["custom_fields"]["enrol_code"] == "RD 4821"


def test_unknown_code_still_returns_not_found():
    store, kipps = seeded(), FakeKipps()
    r = client(store, kipps).post("/fn/enrol", headers=H, json={"phone": FIRST, "code": "RD 9999"}).json()
    assert r["ok"] is False and r["language"] == "en"
    assert "check the code" in r["patient_line"]
    assert store.events()[-1]["kind"] == "enrol_failed"


# F3: second phone for an already bound card
@pytest.mark.parametrize("card_lang,hindi_script,expected_lang,expected_part", [
    ("English", "roman", "en", "already linked to another WhatsApp number"),
    ("Hindi", "roman", "hi", "parivaar ke kisi aur WhatsApp number"),
    ("Hindi", "deva", "hi", "आपके परिवार के किसी और WhatsApp नंबर से जुड़ा है"),
])
def test_second_phone_gets_code_in_use_in_card_language(card_lang, hindi_script, expected_lang, expected_part):
    store, kipps = seeded(language=card_lang), FakeKipps()
    c = client(store, kipps, hindi_script=hindi_script)
    assert c.post("/fn/enrol", headers=H, json={"phone": FIRST, "code": "RD 4821"}).json()["ok"]
    r = c.post("/fn/enrol", headers=H, json={"phone": SECOND, "code": "rd4821"}).json()
    assert r["ok"] is False and r["language"] == expected_lang
    assert expected_part in r["patient_line"]
    assert "Shanti Eye Clinic" in r["patient_line"] and "{" not in r["patient_line"]
    assert store.get_by_phone(FIRST)["code"] == "RD 4821"
    assert store.get_by_phone(SECOND) is None
    assert SECOND not in kipps.contacts
    assert any(e["kind"] == "enrol_code_in_use" and e["phone"] == "9111111111" for e in store.events())


# F4: opted out family is still triaged, silence calls stay off
def test_opted_out_family_still_triaged_and_silence_stays_off():
    clock = Clock()
    store, kipps, caller = Store(clock=clock), FakeKipps(), FakeCaller()
    store.add_enrol("RD 4821", "Ramesh", "", "Right", "2026-12-11", "Hindi")
    c = client(store, kipps, caller=caller, clock=clock)
    assert c.post("/fn/enrol", headers=H, json={"phone": FIRST, "code": "RD 4821"}).json()["ok"]
    assert c.post("/fn/stop", headers=H, json={"phone": FIRST, "language": "Hindi"}).json()["ok"]
    assert store.is_opted_out(FIRST)

    r = c.post("/fn/triage", headers=H, json={
        "phone": FIRST, "question_type": "symptom", "symptoms": ["vision_sudden_loss"],
        "unsure": False, "text": "cannot see"}).json()
    assert (r["level"], r["rule_id"]) == ("Urgent", "U01")
    assert r["patient_line"] == lines.patient_line("urgent", "hi", clinic="Shanti Eye Clinic")
    assert len(store.alerts()) == 1 and store.alerts()[0]["rule_id"] == "U01"
    assert {"opted-out", "needs-nurse", "urgent"} <= set(kipps.contacts[FIRST]["tags"])
    assert store.is_opted_out(FIRST)

    assert c.post("/tasks/silence", headers=H).json()["actions"] == []
    clock.t = T0 + timedelta(days=1)  # next day after 13:00 IST: only opt out prevents the call
    assert c.post("/tasks/silence", headers=H).json()["actions"] == []
    assert caller.calls == []


# F4 / item 4: phone formats map to the same family
def test_phone_formats_treated_as_same_family():
    formats = ["+91 90000 04821", "919000004821", "09000004821", "9000004821"]
    assert {norm_phone(p) for p in formats} == {"9000004821"}
    store, kipps = seeded(), FakeKipps()
    c = client(store, kipps)
    assert c.post("/fn/enrol", headers=H, json={"phone": "+91 90000 04821", "code": "RD 4821"}).json()["ok"]
    for phone in formats:
        assert store.get_by_phone(phone)["code"] == "RD 4821"
    assert c.post("/fn/enrol", headers=H, json={"phone": "09000004821", "code": "RD 4821"}).json()["ok"]
    r = c.post("/fn/triage", headers=H, json={
        "phone": "9000004821", "question_type": "symptom",
        "symptoms": ["vision_worse_than_yesterday"], "unsure": False, "text": "dhundla"}).json()
    assert (r["level"], r["rule_id"]) == ("Urgent", "U09")
    assert "Ramesh" in kipps.contacts["9000004821"]["custom_fields"]["handoff_summary"]


# F5: new lines are ASCII for en and Roman hi, and fill clinic cleanly
def test_code_in_use_lines_ascii_and_clinic_filled():
    for lang in ("en", "hi"):
        assert lines.LINES["code_in_use"][lang].isascii()
    assert "hi_deva" in lines.LINES["code_in_use"]
    for lang in ("en", "hi", "hi_deva"):
        text = lines.patient_line("code_in_use", lang, clinic="Shanti Eye Clinic")
        assert "Shanti Eye Clinic" in text and "{" not in text
