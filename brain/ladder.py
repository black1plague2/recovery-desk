"""Plan urgent nurse calls using stored alerts, attempts and a supplied clock."""
from dataclasses import dataclass
from datetime import datetime, timedelta

from .silence import FAILED


SAME_EVENT = timedelta(minutes=30)  # a later urgent message from the same family rings again


@dataclass(frozen=True)
class Action:
    kind: str
    alert_id: str
    nurse_phone: str
    step: int


def plan_ladder(alerts, nurse_calls, now, roster=()) -> list[Action]:
    actions = []
    if not roster:
        return actions
    led: dict = {}  # family phone -> when the alert that leads its ladder was created
    for alert in alerts:  # oldest first
        if alert["acked_at"]:
            continue
        phone, created = alert.get("phone"), datetime.fromisoformat(alert["created_at"])
        if phone and phone in led and created - led[phone] < SAME_EVENT:
            continue  # more messages about the same emergency: one ladder, not one per message
        led[phone] = created
        mine = [c for c in nurse_calls if c["alert_id"] == alert["id"]]
        first = next((c for c in mine if c["step"] == 1), None)
        if not first:
            if now - datetime.fromisoformat(alert["created_at"]) >= timedelta(minutes=5):
                actions.append(Action("call_nurse", alert["id"], roster[0], 1))
        elif len(roster) > 1 and not any(c["step"] == 2 for c in mine):
            timed_out = first["outcome"] is None and now - datetime.fromisoformat(first["started_at"]) >= timedelta(minutes=3)
            if first["outcome"] in FAILED or timed_out:
                actions.append(Action("call_nurse", alert["id"], roster[1], 2))
            elif first["outcome"] == "answered":  # picked up but never pressed accept: try the backup after 10 minutes
                since = datetime.fromisoformat(first.get("ended_at") or first["started_at"])
                if now - since >= timedelta(minutes=10):
                    actions.append(Action("call_nurse", alert["id"], roster[1], 2))
    return actions
