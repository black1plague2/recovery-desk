"""Restore enrolled patients, today's replies and open urgent alerts from Kipps after local storage is lost."""
import re

from .days import IST
from .silence import day_start, last_contacts
from .store import norm_phone

ACK_LINK = re.compile(r"/ack/([A-Za-z0-9_-]+)")


def _restore_alert(store, phone, fields, tags, roster):
    summary = fields.get("handoff_summary") or ""
    link = ACK_LINK.search(summary)
    code = str(fields.get("enrol_code") or "")
    alert_id = link.group(1) if link else "restored-" + (re.sub(r"\W+", "-", code) if code else phone)
    if store.alert(alert_id) is None:
        store.create_alert(phone, fields.get("last_rule"), summary, alert_id)
    if store.alert(alert_id)["acked_at"]:
        return
    # a nurse call tag means that step was already rung: do not ring it again
    for tag, step in (("nurse-called", 1), ("nurse-called-2", 2)):
        if tag in tags and not any(c["alert_id"] == alert_id and c["step"] == step for c in store.nurse_calls()):
            store.add_nurse_call(None, alert_id, roster[step - 1] if len(roster) >= step else "", step)


def rehydrate(store, kipps, now=None, roster=()) -> int:
    now = now or store.clock()
    try:
        contacts = kipps.list_contacts(tag=None)  # one scan: patients (postop) and open alerts (urgent)
    except Exception as exc:
        print(f"rehydrate_failed {type(exc).__name__}", flush=True)
        store.log_event("", "rehydrate_failed", detail=type(exc).__name__)
        return 0

    start, today = day_start(now), now.astimezone(IST).date()
    contact_at = last_contacts(store.events())
    restored, unknown = 0, 0
    for contact in contacts:
        fields = contact.get("custom_fields") or {}
        tags = [t.get("name") for t in contact.get("tags") or []]
        phone = norm_phone(contact.get("phone_number"))
        if "urgent" in tags and phone:
            _restore_alert(store, phone, fields, tags, roster)
        code = fields.get("enrol_code")
        if not code or "postop" not in tags:
            continue
        consent = fields.get("consent")
        stopped = "opted-out" in tags or consent is False or str(consent).lower() == "false"
        result = store.restore_enrol(code, contact.get("phone_number"), fields.get("care_stage"),
                                     fields.get("language"), stopped)
        if result == "conflict":
            store.log_event("", "rehydrate_conflict")
            print("rehydrate_conflict", flush=True)
        elif result == "unknown":
            unknown += 1
        elif result == "restored":
            restored += 1
            # a family that wrote today must not be called after a restart
            replied = str(fields.get("last_reply_at") or "")[:10] == today.isoformat()
            known = contact_at.get(phone)  # a contact the store saw today keeps its own time (before 9 AM: no reply)
            if replied and now >= start and not (known and known.astimezone(IST).date() == today):
                store.log_event(phone, "touch")
    if unknown:
        store.log_event("", "rehydrate_unknown", detail=str(unknown))
    return restored
