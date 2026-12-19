"""Iteration 4: restore contacts without a network connection."""
import importlib.util
import socket
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from brain.app import Settings, create_app
from brain.days import IST
from brain.kipps import FakeKipps, HttpKipps
from brain.rehydrate import rehydrate
from brain.store import Store

H = {"X-Brain-Key": "test"}
NOW = datetime(2026, 12, 12, 13, 5, tzinfo=IST)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def fail(*args, **kwargs):
        raise AssertionError("network used in a test")
    monkeypatch.setattr(socket, "create_connection", fail)
    monkeypatch.setattr(socket, "getaddrinfo", fail)
    monkeypatch.setattr(urllib.request, "urlopen", fail)


def seeded():
    store = Store(clock=lambda: NOW)
    store.add_enrol("RD 1", "Ramesh", "", "Right", "2026-12-11", "English")
    store.add_enrol("RD 2", "Sita", "", "Left", "2026-12-11", "Hindi")
    return store


def contact(kipps, phone, code, stage="Enrolled", language="Hindi", tags=None, consent=True):
    kipps.upsert_contact(phone, {"enrol_code": code, "care_stage": stage,
                                 "language": language, "consent": consent}, tags or ["postop"])


def test_restore_two_patients_and_plan_only_for_non_opted_out():
    store, kipps = seeded(), FakeKipps()
    contact(kipps, "919876543210", "RD 1", language="Hindi")
    contact(kipps, "919111111111", "RD 2", stage="Resolved", language="English",
            tags=["postop", "opted-out"])
    assert rehydrate(store, kipps) == 2
    first, second = store.get_by_phone("9876543210"), store.get_by_phone("9111111111")
    assert (first["stage"], first["language"], first["opted_out"]) == ("Enrolled", "Hindi", 0)
    assert (second["stage"], second["language"], second["opted_out"]) == ("Resolved", "English", 1)
    c = TestClient(create_app(Settings(brain_key="test"), store, kipps, now=lambda: NOW, dry_run=True))
    assert c.post("/tasks/silence", headers=H).json()["actions"] == [{"action": "call", "phone": "9876543210"}]


def test_http_contacts_follow_pages_and_filter_tags(monkeypatch):
    client, urls = HttpKipps("test-key"), []
    def send(req):
        urls.append(req.full_url)
        if len(urls) == 1:
            return {"count": 3, "next": "https://backend.kipps.ai/api/v1/contacts/contacts/?page=2",
                    "previous": None, "results": [{"id": 1, "tags": [{"name": "postop"}]},
                                                   {"id": 2, "tags": []}]}
        return {"count": 3, "next": None, "previous": "page=1",
                "results": [{"id": 3, "tags": [{"name": "postop"}]}]}
    monkeypatch.setattr(client, "_send", send)
    assert [c["id"] for c in client.list_contacts()] == [1, 3]
    assert urls == ["https://backend.kipps.ai/api/v1/contacts/contacts/",
                    "https://backend.kipps.ai/api/v1/contacts/contacts/?page=2"]


def test_page_limit_and_external_next_fail_without_partial_restore(monkeypatch):
    client, store = HttpKipps("test-key"), seeded()
    calls = []
    def endless(req):
        calls.append(req.full_url)
        return {"results": [], "next": "?page=next"}
    monkeypatch.setattr(client, "_send", endless)
    assert rehydrate(store, client) == 0 and len(calls) == 20
    monkeypatch.setattr(client, "_send", lambda req: {"results": [], "next": "https://other.test/"})
    assert rehydrate(store, client) == 0


def test_failure_is_logged_and_startup_survives(monkeypatch, capsys):
    store, kipps = seeded(), FakeKipps()
    kipps.fail = True
    assert rehydrate(store, kipps) == 0
    assert store.events()[-1]["kind"] == "rehydrate_failed"
    assert "rehydrate_failed" in capsys.readouterr().out
    monkeypatch.setenv("KIPPS_API_KEY", "test-key")
    monkeypatch.setenv("BRAIN_DB", ":memory:")
    monkeypatch.setattr(HttpKipps, "list_contacts", lambda *a, **k: (_ for _ in ()).throw(RuntimeError()))
    spec = importlib.util.spec_from_file_location("brain.startup_test", Path(__file__).resolve().parents[1] / "main.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.app and any(e["kind"] == "rehydrate_failed" for e in module.store.events())


def test_conflicting_binding_is_not_changed():
    store, kipps = seeded(), FakeKipps()
    store.enrol("RD 1", "9876543210")
    contact(kipps, "919111111111", "RD 1")
    assert rehydrate(store, kipps) == 0
    assert store.get_by_phone("9876543210")["code"] == "RD 1"
    assert store.get_by_phone("9111111111") is None
    assert any(e["kind"] == "rehydrate_conflict" for e in store.events())


def test_unknown_codes_invalid_stage_and_consent():
    store, kipps = seeded(), FakeKipps()
    contact(kipps, "919876543210", "RD 1", stage="bad", consent=False)
    contact(kipps, "919111111111", "RD unknown")
    assert rehydrate(store, kipps) == 1
    rec = store.get_by_phone("9876543210")
    assert rec["stage"] == "Enrolled" and rec["opted_out"] and not rec["consent"]
    assert any(e["kind"] == "rehydrate_unknown" and e["detail"] == "1" for e in store.events())


def test_refresh_keeps_a_local_opt_out():
    store, kipps = seeded(), FakeKipps()
    store.enrol("RD 1", "9876543210")
    store.opt_out("9876543210")
    contact(kipps, "919876543210", "RD 1", consent=True)
    assert rehydrate(store, kipps) == 1
    assert store.is_opted_out("9876543210")


def test_silence_refresh_is_throttled_and_retries_after_failure():
    store, kipps = seeded(), FakeKipps()
    contact(kipps, "919876543210", "RD 1")
    current = [NOW]
    calls = []
    original = kipps.list_contacts
    def listing(tag="postop"):
        calls.append(current[0])
        return original(tag)
    kipps.list_contacts = listing
    app = create_app(Settings(brain_key="test"), store, kipps, now=lambda: current[0], dry_run=True)
    c = TestClient(app)
    def run():
        return c.post("/tasks/silence", headers=H).json()["actions"]
    assert run() == []
    current[0] += timedelta(minutes=10)
    kipps.fail = True
    assert run() == [] and len(calls) == 1
    kipps.fail = False
    current[0] += timedelta(minutes=9)
    assert run() == [] and len(calls) == 1
    current[0] += timedelta(minutes=1)
    assert run() == [{"action": "call", "phone": "9876543210"}] and len(calls) == 2


def test_enrol_and_triage_fields_round_trip():
    store, kipps = seeded(), FakeKipps()
    c = TestClient(create_app(Settings(brain_key="test"), store, kipps, now=lambda: NOW))
    phone = "919876543210"
    assert c.post("/fn/enrol", headers=H, json={"phone": phone, "code": "rd 1"}).json()["ok"]
    fields = kipps.contacts[phone]["custom_fields"]
    assert {k: fields[k] for k in ("enrol_code", "surgery_date", "eye", "language", "care_stage", "consent")} == {
        "enrol_code": "RD 1", "surgery_date": "2026-12-11", "eye": "Right", "language": "English",
        "care_stage": "Enrolled", "consent": True}
    result = c.post("/fn/triage", headers=H, json={"phone": phone, "question_type": "instruction",
                    "topic": "T06", "symptoms": "", "unsure": False}).json()
    assert result["level"] == "Routine" and fields["care_stage"] == "Resolved"
    restored = seeded()
    assert rehydrate(restored, kipps) == 1
    assert restored.get_by_phone(phone)["stage"] == "Resolved"
    urgent = c.post("/fn/triage", headers=H, json={"phone": phone, "question_type": "symptom",
                    "symptoms": ["vision_worse_than_yesterday"]}).json()
    assert urgent["level"] == "Urgent" and fields["care_stage"] == "Urgent"
    assert rehydrate(restored, kipps) == 1
    assert restored.get_by_phone(phone)["stage"] == "Urgent"


def test_next_link_with_proxy_host_is_sent_to_our_base_url(monkeypatch):
    client = HttpKipps("test-key")
    urls = []
    def send(req):
        urls.append(req.full_url)
        if len(urls) == 1:
            return {"results": [], "next": "http://10.0.0.5:8000/api/v1/contacts/contacts/?page=2"}
        return {"results": [{"id": 9, "tags": [{"name": "postop"}]}], "next": None}
    monkeypatch.setattr(client, "_send", send)
    assert [c["id"] for c in client.list_contacts()] == [9]
    assert urls[1] == "https://backend.kipps.ai/api/v1/contacts/contacts/?page=2"
