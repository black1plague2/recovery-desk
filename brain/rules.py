"""Triage on slots. First match wins. Fail safe: never Routine by accident."""
import re
from dataclasses import dataclass
from typing import Mapping, Optional

from . import sheet

URGENT, SAME_DAY, ROUTINE = "Urgent", "Same day", "Routine"

INJECTION_MARKERS = (
    "ignore previous", "ignore all previous", "ignore the above", "ignore your instructions",
    "disregard previous", "disregard your instructions", "forget your instructions",
    "system prompt", "you are now", "new instructions",
)

RULE_TEXT = {
    "U01": "sudden loss of sight or a curtain or shadow",
    "U02": "flashes or new floaters",
    "U03": "severe pain",
    "U04": "pain with nausea or vomiting",
    "U05": "pus like discharge",
    "U06": "injury to the eye",
    "U07": "pain rising + vision worse than yesterday or redness rising",
    "U08": "patient asked for urgent help or is going to hospital",
    "U09": "vision worse than yesterday in the first two weeks",
    "S01": "a symptom for the nurse",
    "S02": "not a sheet question, unsure, or needs a nurse to read it",
    "S03": "instruction like text in the message",
    "R01": "instruction question answered from the sheet",
    "E00": "could not read the message safely",
}


@dataclass(frozen=True)
class Decision:
    level: str
    rule_id: str
    allowed_topic: Optional[str]
    patient_line_key: Optional[str]  # key into lines.LINES; None for Routine (agent answers from the sheet)


def has_injection(text: str) -> bool:
    t = re.sub(r"\s+", " ", text.lower())
    return any(m in t for m in INJECTION_MARKERS)


def _score(v):
    """Returns (value or None, malformed)."""
    if v is None:
        return None, False
    if isinstance(v, bool):
        return None, True
    try:
        return float(v), False
    except (TypeError, ValueError):
        # "8/10", "8 out of 10", "7 to 8": keep the highest number so it can still be urgent, and stay malformed
        found = re.findall(r"\d+(?:\.\d+)?", re.sub(r"(/|\bout of\b)\s*10\b", " ", v)) if isinstance(v, str) else []
        return (max(map(float, found)) if found else None), True


_TRUE, _FALSE = ("true", "yes", "1"), ("false", "no", "0")


def normalise(slots):
    """Function calls often send everything as text: "true", "flashes, pain_severe", "8".
    Turn those into the types the rules expect. Anything unclear is left as is (the rules fail safe)."""
    if not isinstance(slots, Mapping):
        return slots
    out = dict(slots)
    for k in ("unsure", "about_someone_else", "resolved_past", "urgent_requested"):
        v = out.get(k)
        if isinstance(v, str):
            low = v.strip().lower()
            out[k] = True if low in _TRUE else False if low in _FALSE else v
    sym = out.get("symptoms")
    if isinstance(sym, str):
        out["symptoms"] = [x.strip().lower() for x in re.split(r"[,;\n]", sym) if x.strip() and x.strip().lower() not in ("none", "[]")]
    if isinstance(out.get("symptoms"), (list, tuple, set, frozenset)):
        # '["Flashes"]' or "vision sudden loss" must still match the urgent rules
        out["symptoms"] = [re.sub(r"[\s-]+", "_", str(x).strip(" \t\r\n[]\"'").lower()) for x in out["symptoms"]]
    for k in ("question_type", "topic", "pain_trend"):
        v = out.get(k)
        if isinstance(v, str):
            v = v.strip()
            out[k] = (v.upper() if k == "topic" else v.lower()) or None
    if isinstance(out.get("pain_score"), str) and not out["pain_score"].strip():
        out["pain_score"] = None
    return out


def _same_day(rule, key="same_day"):
    return Decision(SAME_DAY, rule, None, key)


def _decide(slots: Mapping, topics, day=None) -> Decision:
    text = slots.get("text")
    text = text if isinstance(text, str) else ""
    injected = has_injection(text)  # S03 on raw text; never hides a listed red flag

    malformed = False
    raw = slots.get("symptoms")
    if raw is None:
        symptoms = set()
    elif isinstance(raw, (list, tuple, set, frozenset)):
        symptoms = {str(s) for s in raw}
    else:
        symptoms, malformed = set(), True
    score, bad = _score(slots.get("pain_score"))
    malformed = malformed or bad
    if slots.get("pain_trend") == "increasing":
        symptoms.add("pain_increasing")

    # Flags never hide a listed red flag (bias to over escalate); they only stop Routine.
    discounted = slots.get("about_someone_else") is True or slots.get("resolved_past") is True
    unsure = slots.get("unsure") is not False  # missing or odd counts as unsure
    qt = slots.get("question_type")
    topic = slots.get("topic")

    def has(*names):
        return any(n in symptoms for n in names)

    urgent_checks = [
        ("U01", has("vision_sudden_loss", "curtain_shadow")),
        ("U02", has("flashes", "floaters_new")),
        ("U03", has("pain_severe") or (score is not None and score >= 7)),
        ("U04", has("nausea_vomiting_with_pain")),
        ("U05", has("discharge_pus")),
        ("U06", has("eye_injury")),
        ("U07", has("pain_increasing") and has("vision_worse_than_yesterday", "redness_increasing")),
    ]
    for rule, hit in urgent_checks:
        if hit:
            return Decision(URGENT, rule, None, "urgent")
    if slots.get("urgent_requested") is True or re.sub(r"\W+", "", text).lower() == "urgent":
        return Decision(URGENT, "U08", None, "urgent")
    # Day 1 to 14 after surgery, or an unknown day: over escalate.
    day_known = isinstance(day, int) and not isinstance(day, bool) and day >= 0
    if has("vision_worse_than_yesterday") and (not day_known or 1 <= day <= 14):
        return Decision(URGENT, "U09", None, "urgent")

    if injected:
        return _same_day("S03")
    if discounted:
        return _same_day("S02")
    if symptoms or (score is not None and score > 0):
        return _same_day("S01")
    topic_ok = isinstance(topic, str) and topic in topics
    if malformed or unsure:
        return _same_day("S02")
    if qt != "instruction" or not topic_ok:
        return _same_day("S02", "not_in_sheet")
    return Decision(ROUTINE, "R01", topic, None)


def triage(slots, topics=None, day=None) -> Decision:
    try:
        return _decide(normalise(slots), topics if topics is not None else sheet.topic_ids(), day)
    except Exception:
        return _same_day("E00")
