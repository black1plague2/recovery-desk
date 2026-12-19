"""Five line handoff summary."""
import re
from datetime import date

from .rules import RULE_TEXT, URGENT, SAME_DAY

QUOTE_MAX = 200


def clean_quote(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()[:QUOTE_MAX]


def _who_line(who: dict | None, today: date | None) -> str:
    who = who or {}
    name = who.get("name") or "Unknown patient"
    if who.get("age"):
        name += f" ({who['age']})"
    parts = [name]
    if who.get("eye"):
        parts.append(f"{str(who['eye']).lower()} eye")
    if who.get("surgery_date"):
        try:
            days = ((today or date.today()) - date.fromisoformat(who["surgery_date"])).days
            parts.append(f"day {days} after cataract")
        except ValueError:
            pass
    if who.get("language"):
        parts.append(str(who["language"]))
    return f"1 Who: {', '.join(parts)}"


def build_summary(*, who: dict | None, level: str, rule_id: str, text: str,
                  ack_link: str = "", reply_by: str = "", today: date | None = None) -> str:
    if level == URGENT:
        told = "fixed urgent line (go to eye emergency or call 108; nurse alerted)"
        nxt = f"call the family now. Acknowledge: {ack_link}"
    elif level == SAME_DAY:
        told = "fixed same day line (nurse will reply today)"
        nxt = f"reply from the Kipps Inbox today before {reply_by}."
    else:
        told = "answered from the aftercare sheet"
        nxt = "no action needed."
    return "\n".join([
        _who_line(who, today),
        f"2 Level: {level.upper()}, rule {rule_id} ({RULE_TEXT.get(rule_id, '')})",
        f'3 Patient said: "{clean_quote(text)}"',
        f"4 AI told them: {told}",
        f"5 Next: {nxt}",
    ])


def build_unreached_summary(who: dict | None, today: date | None = None, no_result: bool = False) -> str:
    why = "no result" if no_result else "no answer"
    return "\n".join([
        _who_line(who, today),
        f"2 Unreached: 2 calls, {why}",
        '3 Patient said: "" (no message today)',
        "4 AI told them: nothing, no call was answered",
        "5 Next: call the family from the nurse list today.",
    ])
