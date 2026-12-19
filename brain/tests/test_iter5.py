"""Iteration 5: the nurse page and its acknowledgement, with no network."""
import socket
from datetime import datetime
from html.parser import HTMLParser

import pytest
from fastapi.testclient import TestClient

from brain.app import Settings, create_app
from brain.days import IST
from brain.kipps import FakeKipps
from brain.rules import RULE_TEXT
from brain.store import Store


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("network used in a test")
    monkeypatch.setattr(socket, "create_connection", boom)
    monkeypatch.setattr(socket, "getaddrinfo", boom)


class Clock:
    def __init__(self):
        self.t = datetime(2026, 12, 12, 12, 0, tzinfo=IST)

    def __call__(self):
        return self.t


@pytest.fixture
def env():
    clock = Clock()
    store = Store(clock=clock)
    settings = Settings(brain_key="machine-key", nurse_key="nurse-key")
    client = TestClient(create_app(settings, store, FakeKipps(), now=clock))
    return client, store, clock


def add_patient(store, code, name, phone, eye="Right", language="Hindi"):
    store.add_enrol(code, name, phone, eye, "2026-12-11", language)
    store.enrol(code, phone)


class Tags(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags = []

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))


def test_nurse_key_from_env_and_disabled_by_default(monkeypatch):
    monkeypatch.delenv("NURSE_KEY", raising=False)
    assert Settings.from_env().nurse_key == ""
    client = TestClient(create_app(Settings(), Store(), FakeKipps()))
    assert client.get("/nurse/anything/today").status_code == 404
    assert client.post("/nurse/anything/ack/missing").status_code == 404
    monkeypatch.setenv("NURSE_KEY", "nurse-key")
    assert Settings.from_env().nurse_key == "nurse-key"


def test_nurse_page_rows_order_details_footer_and_machine_format(env):
    client, store, clock = env
    add_patient(store, "1", "Urgent Person", "9000000001")
    add_patient(store, "2", "Unreached Person", "9000000002", "Left", "English")
    add_patient(store, "3", "Same Day Person", "9000000003")
    add_patient(store, "4", "Quiet Person", "9000000004")
    store.log_event("9000000001", "touch")
    store.log_event("9000000003", "touch")
    store.set_stage("9000000003", "With nurse")
    alert = store.create_alert("9000000001", "U09")
    store.log_event("9000000001", "triage", "Urgent", "U03")
    store.log_event("9000000003", "triage", "Same day", "S01")
    clock.t = clock.t.replace(hour=13, minute=41)
    store.add_call("call", "9000000002", "unreached")
    clock.t = clock.t.replace(hour=14, minute=0)
    page = client.get("/nurse/nurse-key/today")
    assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
    body = page.text
    headings = ["Urgent: Urgent Person", "Unreached: Unreached Person",
                "Same day: Same Day Person", "Quiet: Quiet Person"]
    assert [body.index(h) for h in headings] == sorted(body.index(h) for h in headings)
    assert "Day 1" in body and "Eye: Right" in body and "Language: Hindi" in body
    assert RULE_TEXT["U09"] in body and RULE_TEXT["U03"] not in body
    assert "Since: 120 minutes" in body and 'href="tel:9000000001"' in body
    assert f'action="/nurse/nurse-key/ack/{alert}"' in body and "I am on it" in body
    assert body.count('<form ') == 1
    assert "Red flag to human: median none yet, 0 acknowledged, 1 waiting." in body
    machine = client.get("/nurse/today", headers={"X-Brain-Key": "machine-key"}).json()
    assert [r["list"] for r in machine["rows"]] == ["urgent", "unreached", "same_day", "quiet"]
    assert "alert_id" not in machine["rows"][0]
    assert client.get("/nurse/today?format=html", headers={"X-Brain-Key": "machine-key"}).status_code == 200
    assert client.get("/nurse/wrong/today").status_code == 404


def test_ack_redirects_logs_and_updates_median(env):
    client, store, clock = env
    add_patient(store, "1", "Person", "9000000001")
    alert = store.create_alert("9000000001", "U03")
    clock.t = clock.t.replace(minute=20)
    result = client.post(f"/nurse/nurse-key/ack/{alert}", follow_redirects=False)
    assert result.status_code == 303 and result.headers["location"] == "/nurse/nurse-key/today"
    assert store.alert(alert)["acked_at"] is not None
    assert [(e["kind"], e["detail"]) for e in store.events()] == [("ack", alert)]
    page = client.get(result.headers["location"])
    assert "median 20.0 minutes, 1 acknowledged, 0 waiting." in page.text
    assert "I am on it" not in page.text


def test_wrong_key_and_unknown_alert_do_not_change_store(env):
    client, store, _ = env
    alert = store.create_alert("9000000001", "U03")
    before = store.alerts(), store.events()
    assert client.post(f"/nurse/wrong/ack/{alert}", follow_redirects=False).status_code == 404
    result = client.post("/nurse/nurse-key/ack/unknown", follow_redirects=False)
    assert result.status_code == 303 and result.headers["location"] == "/nurse/nurse-key/today"
    assert (store.alerts(), store.events()) == before


def test_page_privacy_refresh_resources_and_escaping(env):
    client, store, _ = env
    add_patient(store, "1", '<script>alert("x")</script>', "9000000001", '<img src=x>', 'Hindi "test"')
    store.create_alert("9000000001", '<script>')
    page = client.get("/nurse/nurse-key/today")
    assert page.headers["cache-control"] == "no-store"
    assert '<script>' not in page.text and '<img src=x>' not in page.text
    assert '&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;' in page.text
    assert '&lt;img src=x&gt;' in page.text and 'Hindi &quot;test&quot;' in page.text
    assert 'rule &lt;script&gt;' in page.text
    parser = Tags()
    parser.feed(page.text)
    assert ("meta", {"name": "robots", "content": "noindex"}) in parser.tags
    assert ("meta", {"http-equiv": "refresh", "content": "60"}) in parser.tags
    assert not any(tag in ("script", "link", "iframe", "img") for tag, _ in parser.tags)
    assert all(not value.lower().startswith(("http:", "https:", "//"))
               for _, attrs in parser.tags for key, value in attrs.items() if key in ("src", "href"))
