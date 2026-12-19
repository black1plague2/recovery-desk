"""Silence is a symptom: who is due a check in call. Pure: time is a parameter.

Day runs from 09:00 IST. A patient who has not written by 13:00 IST gets a call; a failed call is retried
30 minutes after it ended; after 2 failed calls the nurse list gets them. No calls from 20:00 to 08:00 IST."""
from dataclasses import dataclass
from datetime import datetime, time, timedelta

from .days import IST, post_op_day

FAILED = ("voicemail", "no_answer", "busy", "failed", "not_confirmed")  # last: picked up, no finished check in
DAY_START, CALL_FROM, CALL_UNTIL = time(9, 0), time(13, 0), time(20, 0)
RETRY_AFTER, MAX_ATTEMPTS = timedelta(minutes=30), 2
LEAD_MATCH = timedelta(minutes=2)  # a lead this close to a local attempt is the same call
CONTACT_KINDS = ("touch", "triage", "enrol")


@dataclass(frozen=True)
class Attempt:
    started_at: datetime
    outcome: str | None  # None while running; "answered"; one of FAILED; "unreached" marks the nurse handoff
    ended_at: datetime | None = None


@dataclass(frozen=True)
class Action:
    kind: str  # "call" or "mark_unreached"
    phone: str


def day_start(now: datetime) -> datetime:
    return datetime.combine(now.astimezone(IST).date(), DAY_START, IST)


def last_contacts(events) -> dict:
    """phone -> time of the latest touch, triage or enrol event (from Store.events())."""
    out: dict = {}
    for e in events:
        if e["kind"] in CONTACT_KINDS and e["phone"]:
            ts = datetime.fromisoformat(e["ts"])
            if e["phone"] not in out or ts > out[e["phone"]]:
                out[e["phone"]] = ts
    return out


def _today(attempts, start):
    return sorted((a for a in attempts if a.started_at >= start), key=lambda a: a.started_at)


def with_leads(attempts, leads, now: datetime, count_from=None) -> dict:
    """attempts plus today's Kipps leads that no local attempt explains (a restart loses local rows), as
    running attempts. Leads before count_from are ignored, so hand made test calls use up nothing."""
    start = max(day_start(now), count_from) if count_from else day_start(now)
    out = {phone: list(rows) for phone, rows in attempts.items()}
    for phone, made in leads:
        if made >= start and not any(abs(made - a.started_at) <= LEAD_MATCH for a in attempts.get(phone, ())):
            out.setdefault(phone, []).append(Attempt(made, None))
    return out


def calls_today(attempts, now: datetime) -> int:
    """Calls placed today by everyone (the nurse handoff marker is not a call)."""
    return sum(1 for rows in attempts.values() for a in _today(rows, day_start(now)) if a.outcome != "unreached")


def no_result_today(attempts, now: datetime) -> bool:
    """True when any call today never reported a result (a missing webhook), for an honest summary."""
    return any(a.outcome is None for a in _today(attempts, day_start(now)))


def quiet_today(patients, now: datetime, attempts) -> list:
    """Patients who should have written by now and have not (after 13:00 IST). Each patient is a dict with
    phone, stage, opted_out, surgery_date and last_contact (datetime or None). Answered or already
    handed to the nurse: not quiet."""
    if now.astimezone(IST).time() < CALL_FROM:
        return []
    start = day_start(now)
    out = []
    for p in patients:
        if p.get("opted_out") or p.get("stage") in (None, "Recovered"):
            continue
        day = post_op_day(p.get("surgery_date"), now)
        if day is None or day < 1:
            continue
        if p.get("last_contact") and p["last_contact"] >= start:
            continue
        if any(a.outcome in ("answered", "unreached") for a in _today(attempts.get(p["phone"], ()), start)):
            continue
        out.append(p)
    return out


def plan_calls(patients, now: datetime, attempts) -> list[Action]:
    """attempts: phone -> list of Attempt (any day; older ones are ignored)."""
    start = day_start(now)
    may_call = now.astimezone(IST).time() < CALL_UNTIL  # 13:00 start already rules out the early hours
    actions = []
    for p in quiet_today(patients, now, attempts):
        mine = _today(attempts.get(p["phone"], ()), start)
        last = mine[-1] if mine else None
        # retry runs from when a failed call ended; a call with no result yet counts from its start
        since = None
        if last:
            since = (last.ended_at or last.started_at) if last.outcome in FAILED else last.started_at
        gap = now - since if last else None
        if mine and mine[-1].outcome not in FAILED and gap < RETRY_AFTER:
            continue  # a call is still running
        if len(mine) >= MAX_ATTEMPTS:
            actions.append(Action("mark_unreached", p["phone"]))
        elif may_call and (not mine or gap >= RETRY_AFTER):
            actions.append(Action("call", p["phone"]))
    return actions
