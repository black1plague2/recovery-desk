from datetime import date

import pytest

from brain import lines, sheet, stages
from brain.store import Store
from brain.summary import build_summary, clean_quote


def test_sheet_loads_18_topics_en_hi():
    s = sheet.load_sheet()
    assert list(s) == [f"T{i:02d}" for i in range(1, 19)]
    assert all(t.en and t.hi for t in s.values())


def test_lines_filled_and_fixed():
    en = lines.patient_line("same_day", "en", clinic="C", time="6 PM", clinic_phone="123")
    assert "before 6 PM" in en and "call 123" in en and "{" not in en
    hi = lines.patient_line("urgent", "hi", clinic="C")
    assert "108" in hi and "C ki nurse" in hi
    assert "108" in lines.patient_line("urgent", "en", clinic="C")
    assert lines.patient_line("code_not_found", "hi") == lines.patient_line("code_not_found", "en")


# A5
def test_stage_machine():
    S = stages.Stage
    assert stages.move(S.RESOLVED, S.QUERY_OPEN) == S.QUERY_OPEN
    assert stages.move(S.ENROLLED, S.QUERY_OPEN) == S.QUERY_OPEN
    assert stages.move(S.QUERY_OPEN, S.URGENT) == S.URGENT
    assert stages.move(S.URGENT, S.WITH_NURSE) == S.WITH_NURSE
    for s in S:
        if s != S.RECOVERED:
            assert stages.move(s, S.RECOVERED) == S.RECOVERED
    for cur, tgt in [(S.RECOVERED, S.URGENT), (S.RECOVERED, S.QUERY_OPEN), (S.ENROLLED, S.URGENT),
                     (S.ENROLLED, S.RESOLVED), (S.RESOLVED, S.URGENT), (S.WITH_NURSE, S.URGENT)]:
        with pytest.raises(stages.IllegalTransition):
            stages.move(cur, tgt)


def test_summary_five_lines_and_truncation():
    who = {"name": "Ramesh Kumar", "age": "68", "eye": "Right", "surgery_date": "2026-12-11", "language": "Hindi"}
    text = "x" * 500 + "\nsecond line"
    s = build_summary(who=who, level="Urgent", rule_id="U07", text=text, ack_link="http://h/ack/1",
                      today=date(2026, 12, 13))
    lines_ = s.split("\n")
    assert len(lines_) == 5
    assert lines_[0] == "1 Who: Ramesh Kumar (68), right eye, day 2 after cataract, Hindi"
    assert lines_[1].startswith("2 Level: URGENT, rule U07")
    assert lines_[2] == '3 Patient said: "' + "x" * 200 + '"'
    assert "http://h/ack/1" in lines_[4]
    assert len(clean_quote("a" * 300)) == 200


def test_summary_unknown_patient():
    s = build_summary(who=None, level="Same day", rule_id="S01", text="itch", reply_by="6 PM")
    assert s.startswith("1 Who: Unknown patient") and len(s.split("\n")) == 5


def test_store_enrol_events_alerts():
    st = Store()
    st.add_enrol("rd 4821", "Ramesh", "+91 98765 43210", "Right", "2026-12-11", "Hindi")
    assert st.enrol("RD 0000", "9876543210") is None
    assert st.enrol("RD 4821", "") is None
    rec = st.enrol("RD 4821", "+919876543210")
    assert rec["stage"] == "Enrolled" and rec["consent"] == 1
    assert st.enrol("RD 4821", "9111111111") is None  # bound to another phone
    st.opt_out("9876543210")
    assert st.is_opted_out("919876543210")
    st.log_event("9876543210", "triage", "Urgent", "U01")
    assert st.events()[-1]["rule_id"] == "U01"
    a = st.create_alert("9876543210")
    assert st.alert(a)["acked_at"] is None
    assert st.ack(a) and st.alert(a)["acked_at"]
    assert st.ack(a) and not st.ack("nope")


def test_http_kipps_keeps_existing_tags_and_reads_replies(monkeypatch):
    from brain.kipps import HttpKipps
    k, sent = HttpKipps("k"), []

    def fake_send(req):
        sent.append(req)
        if "view-details" in req.full_url:
            assert "%2B91" in req.full_url
            return {"id": "c1", "tags": [{"name": "postop"}]}
        if "whatsapp-conversation" in req.full_url:
            return {"count": 0, "results": []}
        return {}

    monkeypatch.setattr(k, "_send", fake_send)
    k.upsert_contact("+919999999999", {"care_stage": "Urgent"}, ["urgent"])
    import json as _j
    patch = sent[-1]
    assert patch.get_method() == "PATCH" and _j.loads(patch.data)["tags"] == ["postop", "urgent"]
    assert k.has_user_replied("+919999999999") is False


def test_seed_adds_once_and_keeps_bound_codes(tmp_path):
    from brain.main import seed
    from brain.store import Store
    s = Store(str(tmp_path / "t.sqlite3"))
    assert seed(s) == 3
    assert s.enrol("RD 4821", "+919999999999") is not None
    assert seed(s) == 0
    assert s.enrol("RD 4821", "+918888888888") is None


def test_patient_lines_are_plain_ascii():
    # Kipps garbles Devanagari on WhatsApp, so every line we send must be ASCII.
    for key, by_lang in lines.LINES.items():
        for lang in ("en", "hi"):
            if lang in by_lang:
                assert by_lang[lang].isascii(), (key, lang)


def test_no_blank_where_the_clinic_phone_would_go():
    for key, by_lang in lines.LINES.items():
        for lang in by_lang:
            text = lines.patient_line(key, lang, clinic="C", time="6 PM", clinic_phone="")
            assert "{" not in text and "  " not in text and " ya  " not in text and "ke liye par" not in text, (key, lang, text)
    assert "call the clinic" in lines.patient_line("opted_out", "en")
    assert "clinic ko call karein" in lines.patient_line("opted_out", "hi")
    assert "call 123" in lines.patient_line("opted_out", "en", clinic_phone="123")


def test_hindi_script_switch():
    from brain.app import Settings, create_app
    from brain.kipps import FakeKipps
    from brain.store import Store
    from fastapi.testclient import TestClient
    for script, expect in (("deva", "अब आपको"), ("roman", "Ab aapko")):
        c = TestClient(create_app(Settings(brain_key="k", hindi_script=script), Store(), FakeKipps()))
        r = c.post("/fn/stop", json={"phone": "9876543210", "language": "Hindi"}, headers={"X-Brain-Key": "k"}).json()
        assert r["patient_line"].startswith(expect) and "क्लिनिक को कॉल करें" in r["patient_line"] if script == "deva" else r["patient_line"].startswith(expect)
