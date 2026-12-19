"""The nurse's list for today. Pure: events, alerts and calls come in as rows."""
import html
import statistics
from datetime import datetime
from urllib.parse import quote

from .days import IST, post_op_day
from .rules import RULE_TEXT
from .silence import Attempt, CALL_FROM, FAILED, last_contacts, no_result_today, quiet_today


def _ts(s):
    return datetime.fromisoformat(s) if s else None


def attempts_by_phone(calls) -> dict:
    out: dict = {}
    for c in calls:
        out.setdefault(c["phone"], []).append(Attempt(_ts(c["started_at"]), c["outcome"], _ts(c.get("ended_at"))))
    return out


def _last_triage(events, phone, level):
    hits = [e for e in events if e["kind"] == "triage" and e["phone"] == phone and e["level"] == level]
    return hits[-1] if hits else None


def ladder_state(alert_id, nurse_calls) -> str:
    """Where the nurse call ladder stands for one unacknowledged alert ("" when no nurse call was made)."""
    mine = sorted((c for c in nurse_calls if c["alert_id"] == alert_id), key=lambda c: c["step"])
    if not mine:
        return ""
    last = mine[-1]
    if last["outcome"] is None:
        return "calling on call nurse" if last["step"] == 1 else "calling backup"
    if last["outcome"] in FAILED:
        return "nurse did not pick up"
    return "nurse answered, waiting for acknowledgement"


def nurse_today(patients, alerts, calls, events, now: datetime, include_alert_ids=False, nurse_calls=()) -> dict:
    by_phone = {p["phone"]: p for p in patients}
    today = now.astimezone(IST).date()

    def row(kind, phone, reason, since):
        p = by_phone.get(phone, {})
        return {"list": kind, "name": p.get("name") or "Unknown patient", "phone": phone,
                "day": post_op_day(p.get("surgery_date"), now), "eye": p.get("eye"),
                "language": p.get("language"), "reason": reason,
                "since": max(0, int((now - since).total_seconds() // 60)) if since else None}

    rows = []
    for a in sorted((a for a in alerts if not a["acked_at"]), key=lambda a: a["created_at"]):
        rid = a.get("rule_id") or ""
        urgent = row("urgent", a["phone"], f"Urgent, rule {rid}: {RULE_TEXT.get(rid, '')}".rstrip(": "),
                     _ts(a["created_at"]))
        state = ladder_state(a["id"], nurse_calls)
        if state:
            urgent["ladder"] = state
        if include_alert_ids:
            urgent["alert_id"] = a["id"]
        rows.append(urgent)
    contacts = last_contacts(events)
    attempts = attempts_by_phone(calls)
    for c in calls:
        started = _ts(c["started_at"])
        if (c["outcome"] == "unreached" and started.astimezone(IST).date() == today
                and not (contacts.get(c["phone"]) and contacts[c["phone"]] > started)):
            why = "no result" if no_result_today(attempts.get(c["phone"], ()), now) else "no answer"
            rows.append(row("unreached", c["phone"], f"Unreached: 2 calls, {why}", started))
    for p in patients:
        if p.get("stage") == "With nurse":
            t = _last_triage(events, p["phone"], "Same day")
            rid = t["rule_id"] if t else ""
            rows.append(row("same_day", p["phone"], f"Same day, rule {rid}: {RULE_TEXT.get(rid, '')}".rstrip(": "),
                            _ts(t["ts"]) if t else None))
    due = datetime.combine(today, CALL_FROM, IST)
    for p in quiet_today(patients, now, attempts_by_phone(calls)):
        rows.append(row("quiet", p["phone"], "No reply today, check in call due", due))

    minutes = [(_ts(a["acked_at"]) - _ts(a["created_at"])).total_seconds() / 60
               for a in alerts if a["acked_at"] and _ts(a["acked_at"]).astimezone(IST).date() == today]
    return {"rows": rows, "red_flag_to_human": {
        "median_minutes": round(statistics.median(minutes), 1) if minutes else None,
        "acked": len(minutes), "unacked": sum(1 for a in alerts if not a["acked_at"])}}


def render_html(data: dict) -> str:
    cols = ("name", "day", "eye", "language", "reason", "since")
    head = "".join(f"<th>{c}</th>" for c in ("Name", "Day", "Eye", "Language", "Reason", "Minutes"))
    def cell(r, c):
        text = str(r[c] if r[c] is not None else "")
        return text + (f" ({r['ladder']})" if c == "reason" and r.get("ladder") else "")

    body = "".join("<tr>" + "".join(f"<td>{html.escape(cell(r, c))}</td>" for c in cols) + "</tr>"
                   for r in data["rows"])
    f = data["red_flag_to_human"]
    median = "none yet" if f["median_minutes"] is None else f"{f['median_minutes']} minutes"
    return ("<!doctype html><html><head><meta charset=\"utf-8\"><title>Nurse list for today</title></head><body>"
            "<h1>Nurse list for today</h1>"
            f"<table border=\"1\" cellpadding=\"4\"><tr>{head}</tr>{body}</table>"
            f"<p>Red flag to human: median {median}, {f['acked']} acknowledged, {f['unacked']} waiting.</p>"
            "</body></html>")


def render_nurse_page(data: dict, nurse_key: str) -> str:
    def esc(value):
        return html.escape(str(value if value is not None else ""), quote=True)

    labels = {"urgent": "Urgent", "unreached": "Unreached", "same_day": "Same day", "quiet": "Quiet"}
    cards = []
    for r in data["rows"]:
        phone = esc(r["phone"])
        phone_url = esc(quote(str(r["phone"] or ""), safe="+"))
        day = esc(r["day"]) if r["day"] is not None else "unknown"
        since = f"{esc(r['since'])} minutes" if r["since"] is not None else "unknown"
        button = ""
        ladder = f'<p>Call ladder: {esc(r["ladder"])}</p>' if r.get("ladder") else ""
        if r["list"] == "urgent":
            path = f"/nurse/{quote(nurse_key, safe='')}/ack/{quote(str(r['alert_id']), safe='')}"
            button = f'<form method="post" action="{esc(path)}"><button type="submit">I am on it</button></form>'
        cards.append(f'<article><h2>{esc(labels[r["list"]])}: {esc(r["name"])}</h2>'
                     f'<p>Day {day} | Eye: {esc(r["eye"])} | Language: {esc(r["language"])}</p>'
                     f'<p>{esc(r["reason"])}</p>{ladder}<p>Since: {since}</p>'
                     f'<a href="tel:{phone_url}">{phone}</a>{button}</article>')
    f = data["red_flag_to_human"]
    median = "none yet" if f["median_minutes"] is None else f"{esc(f['median_minutes'])} minutes"
    return ('<!doctype html><html><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            '<meta name="robots" content="noindex"><meta http-equiv="refresh" content="60">'
            '<title>Nurse list for today</title><style>'
            'body{font:16px sans-serif;line-height:1.4;margin:0 auto;padding:16px;max-width:600px}'
            'article{border:1px solid #888;border-radius:8px;padding:12px;margin:12px 0}'
            'h2{font-size:1.2em}a,button{display:inline-block;padding:12px;font-size:1em}'
            'button{cursor:pointer}form{margin-top:8px}</style></head><body>'
            '<h1>Nurse list for today</h1>' + ''.join(cards) +
            f'<footer>Red flag to human: median {median}, {esc(f["acked"])} acknowledged, '
            f'{esc(f["unacked"])} waiting.</footer></body></html>')
