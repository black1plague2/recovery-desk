"""FastAPI endpoints for the Kipps API Functions. Run: uvicorn brain.app:create_app --factory"""
import hmac
import http.client
import json
import os
import secrets
import threading
import urllib.error
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from urllib.parse import quote

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from . import ladder, lines, rules, silence
from .silence import no_result_today
from .caller import CampaignCaller, FakeCaller
from .days import IST, post_op_day
from .kipps import FakeKipps, HttpKipps
from .nurse import attempts_by_phone, nurse_today, render_html, render_nurse_page
from .rehydrate import rehydrate
from .stages import Stage, advance
from .store import Store, norm_phone
from .summary import build_summary, build_unreached_summary


def _cap(value, default: int) -> int:
    """A call limit: a bad or negative value falls back to the default; 0 means no calls."""
    try:
        n = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return n if n >= 0 else default


def _since(value):
    """CALLS_COUNT_FROM as an aware datetime (no zone means IST); None when empty or bad."""
    try:
        t = datetime.fromisoformat(str(value).strip())
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=IST)


def _unsure(exc) -> bool:
    """Kipps may have placed the call anyway: a timeout, a dropped connection, a server error
    or a reply we could not read."""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code >= 500
    return isinstance(exc, (TimeoutError, ConnectionError, urllib.error.URLError, http.client.HTTPException,
                            json.JSONDecodeError))


NURSE_TAGS = ("nurse-called", "nurse-called-2")
ALERT_TAGS = ("urgent",) + NURSE_TAGS
NURSE_FROM, NURSE_UNTIL = time(9, 0), time(19, 55)  # Kipps places campaign calls only from 9 AM to 8 PM


@dataclass
class Settings:
    brain_key: str = ""
    clinic: str = "Shanti Eye Clinic"
    clinic_phone: str = ""
    hindi_script: str = "roman"  # "deva" sends the Devanagari lines
    nurse_phone: str = ""
    oncall_phone: str = ""
    base_url: str = "http://localhost:8000"
    reply_by: str = "6 PM"
    kipps_api_key: str = ""
    db_path: str = "brain.sqlite3"
    calls_live: bool = False  # live calls cost Kipps credits: off unless CALLS_LIVE=1
    call_campaign: str = ""
    nurse_key: str = ""
    nurse_roster: list[str] = field(default_factory=list)
    nurse_campaign: str = ""
    call_node: str = "dndnode_1"  # the trigger node id in the Kipps campaign
    nurse_node: str = "dndnode_1"
    calls_count_from: str = ""  # ISO time: leads before it do not count as attempts
    max_calls_per_run: int = 2
    max_calls_per_day: int = 6
    max_nurse_calls_per_run: int = 2
    max_nurse_calls_per_day: int = 6

    @classmethod
    def from_env(cls):
        e = os.environ.get
        return cls(brain_key=e("BRAIN_KEY", ""), clinic=e("CLINIC_NAME", cls.clinic),
                   clinic_phone=e("CLINIC_PHONE", ""), hindi_script=e("HINDI_SCRIPT", "roman"), nurse_phone=e("NURSE_PHONE", ""),
                   oncall_phone=e("ONCALL_PHONE", ""), base_url=e("BRAIN_BASE_URL", cls.base_url),
                   reply_by=e("REPLY_BY_TIME", cls.reply_by), kipps_api_key=e("KIPPS_API_KEY", ""),
                   db_path=e("BRAIN_DB", cls.db_path), calls_live=e("CALLS_LIVE") == "1",
                   call_campaign=e("KIPPS_CALL_CAMPAIGN", ""), nurse_key=e("NURSE_KEY", ""),
                   nurse_roster=[p for x in e("NURSE_ROSTER", "").split(",") if (p := norm_phone(x))],
                   nurse_campaign=e("KIPPS_NURSE_CAMPAIGN", ""),
                   call_node=e("KIPPS_CALL_NODE") or "dndnode_1", nurse_node=e("KIPPS_NURSE_NODE") or "dndnode_1",
                   calls_count_from=e("CALLS_COUNT_FROM", ""),
                   max_calls_per_run=_cap(e("MAX_CALLS_PER_RUN"), 2), max_calls_per_day=_cap(e("MAX_CALLS_PER_DAY"), 6),
                   max_nurse_calls_per_run=_cap(e("MAX_NURSE_CALLS_PER_RUN"), 2),
                   max_nurse_calls_per_day=_cap(e("MAX_NURSE_CALLS_PER_DAY"), 6))


class AsciiJSONResponse(JSONResponse):
    """Hindi goes out as \\u escapes: plain ASCII survives any decoding on the way to Kipps."""
    media_type = "application/json; charset=utf-8"

    def render(self, content) -> bytes:
        return json.dumps(content, ensure_ascii=True, separators=(",", ":")).encode("ascii")


def _lang(value) -> str:
    return "hi" if str(value or "").strip().lower() in ("hi", "hindi", "hinglish", "हिंदी", "हिन्दी") else "en"


CALL_STATUS = {"SUCCESS": "answered", "ANSWERED": "answered", "VOICEMAIL": "voicemail",
               "NO_ANSWER": "no_answer", "NOT_ANSWERED": "no_answer"}


def call_outcome(raw) -> str:
    return CALL_STATUS.get(str(raw or "").strip().upper().replace(" ", "_"), "failed")


def create_app(settings: Settings | None = None, store: Store | None = None, kipps=None,
               caller=None, now=None, dry_run=None) -> FastAPI:
    """now: a callable returning an aware datetime; tests pass a fixed one (default: the store's clock).
    dry_run: /tasks/silence only plans. Default: calls are not live and Kipps is the real client."""
    settings = settings or Settings.from_env()
    store = store or Store(settings.db_path)
    now = now or store.clock
    if kipps is None:
        kipps = HttpKipps(settings.kipps_api_key) if settings.kipps_api_key else FakeKipps()
    if dry_run is None:
        dry_run = not settings.calls_live and not isinstance(kipps, FakeKipps)
    injected_caller = caller is not None
    # live, but that campaign is missing: plan only, so nobody is marked as called when no phone rang
    real = not injected_caller and not isinstance(kipps, FakeKipps)
    silence_dry = dry_run or (real and not settings.call_campaign)
    ladder_dry = dry_run or (real and not settings.nurse_campaign)
    if caller is None:
        live = settings.calls_live and settings.call_campaign and settings.kipps_api_key
        caller = (CampaignCaller(settings.kipps_api_key, settings.call_campaign, node=settings.call_node)
                  if live else FakeCaller())
    if injected_caller:
        nurse_caller = caller
    elif settings.calls_live and settings.nurse_campaign and settings.kipps_api_key:
        nurse_caller = CampaignCaller(settings.kipps_api_key, "", nurse_campaign=settings.nurse_campaign,
                                      node=settings.nurse_node)
    else:
        nurse_caller = FakeCaller()
    app = FastAPI(title="Clinic Brain", default_response_class=AsciiJSONResponse)
    app.state.store, app.state.kipps, app.state.settings = store, kipps, settings
    app.state.caller = caller
    app.state.nurse_caller = nurse_caller
    app.state.last_rehydrate = now()
    silence_lock = threading.Lock()
    ladder_lock = threading.Lock()

    def require_key(x_brain_key: str | None = Header(default=None)):
        # constant time compare; no key configured means everything is refused
        if not settings.brain_key or x_brain_key is None or not hmac.compare_digest(
                x_brain_key.encode(), settings.brain_key.encode()):
            raise HTTPException(status_code=401, detail="unauthorized")

    def fill(key, lang):
        if lang == "hi" and settings.hindi_script == "deva":
            lang = "hi_deva"
        return lines.patient_line(key, lang, clinic=settings.clinic, time=settings.reply_by,
                                  clinic_phone=settings.clinic_phone)

    def kipps_write(phone, fields, tags, first_name="", remove_tags=()) -> bool:
        phone = str(phone or "").lstrip("+")  # Kipps stores phones without the plus
        try:
            if remove_tags:
                kipps.upsert_contact(phone, fields, tags, first_name, remove_tags=list(remove_tags))
            else:
                kipps.upsert_contact(phone, fields, tags, first_name)
            return True
        except Exception as exc:  # a Kipps outage must never change what the patient is told
            detail = type(exc).__name__
            if hasattr(exc, "code"):
                body = ""
                try:
                    body = exc.read().decode("utf-8", "replace")[:300]
                except Exception:
                    pass
                detail = f"{detail} {exc.code} {body}"
            print(f"kipps_error {detail}", flush=True)
            store.log_event(phone, "kipps_error", detail=detail[:300])
            return False

    async def body_of(request: Request) -> dict:
        try:
            data = await request.json()
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    @app.post("/fn/enrol", dependencies=[Depends(require_key)])
    async def fn_enrol(request: Request):
        data = await body_of(request)
        phone = str(data.get("phone") or "")
        code = str(data.get("code") or "")
        rec = store.enrol(code, phone)
        if rec is None:
            existing = store.get_by_code(code) if norm_phone(phone) else None
            if existing and existing["stage"] is not None:
                lang = _lang(existing["language"])
                store.log_event(phone, "enrol_code_in_use")
                return {"ok": False, "language": lang, "patient_line": fill("code_in_use", lang)}
            store.log_event(phone, "enrol_failed")
            return {"ok": False, "language": "en", "patient_line": fill("code_not_found", "en")}
        lang = _lang(rec["language"])
        store.log_event(phone, "enrol", detail=rec["name"] and "ok")
        kipps_write(phone, {
            "procedure": "Cataract", "eye": rec["eye"], "surgery_date": rec["surgery_date"],
            "language": "Hindi" if lang == "hi" else "English", "care_stage": rec["stage"],
            "enrol_code": rec["code"], "consent": True,
            "last_reply_at": now().astimezone(IST).date().isoformat()}, ["postop"], rec["name"] or "",
            remove_tags=["opted-out", "unreached"])
        return {"ok": True, "language": lang, "patient_line": fill("consent", lang)}

    @app.post("/fn/stop", dependencies=[Depends(require_key)])
    async def fn_stop(request: Request):
        data = await body_of(request)
        phone = str(data.get("phone") or "")
        store.opt_out(phone)
        store.log_event(phone, "opt_out")
        kipps_write(phone, {"consent": False}, ["opted-out"])
        return {"ok": True, "patient_line": fill("opted_out", _lang(data.get("language")))}

    def record_touch(phone):
        store.log_event(phone, "touch")
        kipps_write(phone, {"last_reply_at": now().astimezone(IST).date().isoformat()}, [])

    @app.post("/fn/touch", dependencies=[Depends(require_key)])
    async def fn_touch(request: Request):
        record_touch(str((await body_of(request)).get("phone") or ""))
        return {"ok": True}

    @app.post("/fn/checkin", dependencies=[Depends(require_key)])
    async def fn_checkin(request: Request):
        """The voice agent's end of call report. Only a finished check in (4 or more answers, no problem) counts."""
        data = await body_of(request)
        phone = str(data.get("phone") or "")
        try:
            answered = int(float(str(data.get("questions_answered")).strip()))
        except (ValueError, OverflowError):
            answered = 0
        problem = data.get("any_problem")
        clear = problem is False or str(problem).strip().lower() == "false"
        if not norm_phone(phone) or answered < 4 or not clear:
            store.log_event(phone, "checkin_incomplete")
            return {"ok": False}
        record_touch(phone)
        return {"ok": True}

    @app.post("/fn/triage", dependencies=[Depends(require_key)])
    async def fn_triage(request: Request):
        data = await body_of(request)
        phone = str(data.get("phone") or "")
        # Names only, never values: shows whether Kipps sends the sender number on its own.
        print(f"triage_in body_keys={sorted(data)} headers={sorted(request.headers.keys())}", flush=True)
        rec = store.get_by_phone(phone)
        today = now().astimezone(IST).date()
        d = rules.triage(data, day=post_op_day(rec["surgery_date"], today) if rec else None)
        lang = _lang(rec["language"] if rec else data.get("language"))
        text = data.get("text") if isinstance(data.get("text"), str) else ""
        ack_link, alert_id = "", None
        already_open = any(now() - datetime.fromisoformat(a["created_at"]) < ladder.SAME_EVENT
                           for a in store.open_alerts(phone))
        if d.level == rules.URGENT:
            alert_id = secrets.token_urlsafe(12)
            ack_link = f"{settings.base_url.rstrip('/')}/ack/{alert_id}"
        summary = build_summary(who=rec, level=d.level, rule_id=d.rule_id, text=text,
                                ack_link=ack_link, reply_by=settings.reply_by, today=today)
        if alert_id:
            store.create_alert(phone, d.rule_id, summary, alert_id)
        store.log_event(phone, "triage", d.level, d.rule_id, summary.splitlines()[2])
        print(f"triage {d.level} {d.rule_id} phone_end={phone[-4:] or 'none'} enrolled={bool(rec)}", flush=True)
        if rec:
            stage = Stage(rec["stage"])
            if d.level == rules.URGENT:
                stage = advance(stage, Stage.QUERY_OPEN, Stage.URGENT)
            elif d.level == rules.SAME_DAY:
                stage = advance(stage, Stage.QUERY_OPEN, Stage.WITH_NURSE)
            elif stage in (Stage.ENROLLED, Stage.RESOLVED):
                stage = advance(stage, Stage.QUERY_OPEN, Stage.RESOLVED)
            store.set_stage(phone, stage)
        else:
            stage = None
        if d.level != rules.ROUTINE and phone:
            fields = {"triage_level": d.level, "last_rule": d.rule_id, "handoff_summary": summary}
            if stage:
                fields["care_stage"] = stage.value
            fields["last_reply_at"] = today.isoformat()
            tags = ["needs-nurse"] + (["urgent"] if d.level == rules.URGENT else [])
            # a new urgent alert starts a new nurse ladder, unless one is already running for this family
            fresh = d.level == rules.URGENT and not already_open
            kipps_write(phone, fields, tags, remove_tags=NURSE_TAGS if fresh else ())
        elif stage and phone:
            kipps_write(phone, {"care_stage": stage.value, "last_reply_at": today.isoformat()}, [])
        # The agent sees only what it may say: never the nurse summary or the ack link.
        return {"level": d.level, "rule_id": d.rule_id, "allowed_answer_topic": d.allowed_topic,
                "patient_line": fill(d.patient_line_key, lang) if d.patient_line_key else None}

    def patients():
        contacts = silence.last_contacts(store.events())
        return [dict(p, last_contact=contacts.get(p["phone"])) for p in store.active_patients()]

    @app.post("/tasks/silence", dependencies=[Depends(require_key)])
    def task_silence():
        """For Cloud Scheduler: call the quiet patients, hand the unreachable ones to the nurse."""
        if not silence_lock.acquire(blocking=False):
            return {"actions": [], "busy": True}
        try:
            return run_silence()
        finally:
            silence_lock.release()

    def refresh(t):
        app.state.last_rehydrate = t  # set first: a failed refresh waits for the next 10 minute slot
        rehydrate(store, kipps, t, settings.nurse_roster)

    def one_per_phone(plan):
        seen, out = set(), []
        for a in plan:
            if a.phone not in seen:
                seen.add(a.phone)
                out.append(a)
        return out

    def run_silence():
        t = now()
        can_refresh = bool(settings.kipps_api_key or isinstance(kipps, FakeKipps))
        fresh = False
        if can_refresh and t - app.state.last_rehydrate >= timedelta(minutes=10):
            refresh(t)
            fresh = True
        plan = one_per_phone(silence.plan_calls(patients(), t, attempts_by_phone(store.calls())))
        if silence_dry:  # calls are not live: report the plan, record and write nothing
            return {"actions": [{"action": a.kind, "phone": a.phone} for a in plan], "dry_run": True}
        if not plan:
            return {"actions": []}
        try:  # Kipps knows every call it placed, also the ones a restart made us forget
            leads = caller.recent_leads()
        except Exception as exc:
            print(f"leads_unavailable {type(exc).__name__}", flush=True)
            store.log_event("", "leads_unavailable", detail=type(exc).__name__)
            return {"actions": [], "leads_unavailable": True}
        count_from = _since(settings.calls_count_from)

        def planned():
            people = patients()
            merged = silence.with_leads(attempts_by_phone(store.calls()), leads, t, count_from)
            return {p["phone"]: p for p in people}, merged, one_per_phone(silence.plan_calls(people, t, merged))

        by_phone, attempts, plan = planned()
        if can_refresh and not fresh and any(a.kind == "call" for a in plan):
            refresh(t)  # a STOP stored in Kipps must be seen before anyone is called
            by_phone, attempts, plan = planned()
        run_cap, day_cap = _cap(settings.max_calls_per_run, 2), _cap(settings.max_calls_per_day, 6)
        used = silence.calls_today(attempts, t)
        done, made, capped = [], 0, 0
        for act in plan:
            p = by_phone[act.phone]
            if act.kind == "call":
                if store.is_opted_out(act.phone):  # may have written STOP since the plan was made
                    continue
                if made >= run_cap or used + made >= day_cap:
                    capped += 1
                    continue
                lang = "Hindi" if _lang(p["language"]) == "hi" else "English"
                try:
                    call_id = caller.start_call(act.phone, p["name"] or "", lang, post_op_day(p["surgery_date"], t))
                except Exception as exc:
                    print(f"call_error {type(exc).__name__}", flush=True)
                    store.log_event(act.phone, "call_error", detail=type(exc).__name__)
                    if not _unsure(exc):  # not recorded, so the next run tries again
                        continue
                    store.add_call(None, act.phone)  # Kipps may have placed it: never ring twice
                    made += 1
                    done.append({"action": "call", "phone": act.phone, "call_id": None, "uncertain": True})
                    continue
                store.add_call(call_id, act.phone)
                made += 1
                done.append({"action": "call", "phone": act.phone, "call_id": call_id})
            else:
                summary = build_unreached_summary(p, t.astimezone(IST).date(),
                                                  no_result_today(attempts.get(act.phone, ()), t))
                # care_stage is left alone: only tags and the summary change
                if not kipps_write("91" + act.phone,  # Kipps keeps WhatsApp contacts as 91XXXXXXXXXX
                                   {"handoff_summary": summary}, ["unreached", "needs-nurse"], p["name"] or ""):
                    store.log_event(act.phone, "unreached_write_failed")  # no marker, so the next run retries
                    continue
                store.add_call(None, act.phone, "unreached")
                store.log_event(act.phone, "unreached")
                done.append({"action": "mark_unreached", "phone": act.phone})
        return {"actions": done, "capped": capped} if capped else {"actions": done}

    def call_fields(data):
        phone = str(data.get("phone") or data.get("to_phone_number") or "")
        call_id = next((str(data[k]) for k in ("call_id", "id", "lead_id") if data.get(k)), None)
        outcome = call_outcome(data.get("status") or data.get("call_status") or data.get("end_status"))
        return phone, call_id, outcome

    @app.post("/hook/call", dependencies=[Depends(require_key)])
    async def hook_call(request: Request):
        phone, call_id, outcome = call_fields(await body_of(request))
        if not norm_phone(phone):
            known = store.find_call(call_id) if call_id else None
            if not known:
                return {"ok": False}
            phone = known["phone"]
        # A pick up is not a person: only a touch or triage from the voice agent, after the call began, counts.
        contact_at: dict = {}
        for e in store.events():
            if e["kind"] in ("touch", "triage"):
                contact_at.setdefault(e["phone"], []).append(datetime.fromisoformat(e["ts"]))
        final = []

        def settle(row):
            started = datetime.fromisoformat(row["started_at"])
            sure = outcome != "answered" or any(ts >= started for ts in contact_at.get(row["phone"], ()))
            final.append(outcome if sure else "not_confirmed")
            return final[0]

        result = store.finish_call(phone, outcome, call_id, settle)
        if result == "unmatched":
            store.log_event(phone, "call_result_unmatched")
            return {"ok": False, "reason": "no running call"}
        if result == "duplicate":
            return {"ok": True, "duplicate": True}
        store.log_event(phone, "call_" + final[0])
        return {"ok": True, "outcome": final[0]}

    def ack_alert(alert_id) -> bool:
        alert = store.alert(alert_id)
        if not alert:
            return False
        store.ack(alert_id)
        for other in store.open_alerts(alert["phone"]):  # the nurse takes on the family, not one message
            store.ack(other["id"])
        store.log_event("", "ack", detail=alert_id)
        if not alert["acked_at"] and alert["phone"]:  # first ack: the contact stops being an open alert in Kipps
            kipps_write("91" + alert["phone"], {}, [], remove_tags=ALERT_TAGS)
        return True

    @app.post("/tasks/ladder", dependencies=[Depends(require_key)])
    def task_ladder():
        if not ladder_lock.acquire(blocking=False):
            return {"actions": [], "busy": True}
        try:
            t = now()
            roster = [p for x in settings.nurse_roster if (p := norm_phone(x))]
            plan = ladder.plan_ladder(store.alerts(), store.nurse_calls(), t, roster)
            actions = [{"action": a.kind, "alert_id": a.alert_id, "nurse_phone": a.nurse_phone, "step": a.step}
                       for a in plan]
            if ladder_dry:
                return {"actions": actions, "dry_run": True}
            if plan and not NURSE_FROM <= t.astimezone(IST).time() < NURSE_UNTIL:
                # Kipps would accept the request and ring nobody: keep the alert for the morning
                return {"actions": [], "outside_hours": len(plan)}
            run_cap, day_cap = _cap(settings.max_nurse_calls_per_run, 2), _cap(settings.max_nurse_calls_per_day, 6)
            done, made, capped = [], 0, 0
            for act, action in zip(plan, actions):
                alert = store.alert(act.alert_id)
                if not alert or alert["acked_at"]:
                    continue
                rows = store.nurse_calls()
                today = t.astimezone(IST).date()
                used = sum(1 for r in rows if datetime.fromisoformat(r["started_at"]).astimezone(IST).date() == today)
                if made >= run_cap or used >= day_cap:
                    capped += 1
                    continue
                if any(r["nurse_phone"] == act.nurse_phone
                       and t - datetime.fromisoformat(r["started_at"]) < timedelta(minutes=3) for r in rows):
                    continue  # that nurse was just rung for another alert: this one stays open for the next run
                tag = NURSE_TAGS[act.step - 1]
                if alert["phone"]:  # marks the step in Kipps so a restart does not ring it again; ring either way
                    kipps_write("91" + alert["phone"], {}, [tag])
                try:
                    call_id = nurse_caller.start_nurse_call(act.nurse_phone, act.alert_id,
                                                            (alert["summary"] or "").splitlines()[:3])
                except Exception as exc:
                    print(f"nurse_call_error {type(exc).__name__}", flush=True)
                    if not _unsure(exc):
                        if alert["phone"]:  # no phone rang: a restart must not think it did
                            kipps_write("91" + alert["phone"], {}, [], remove_tags=[tag])
                        continue
                    store.add_nurse_call(None, act.alert_id, act.nurse_phone, act.step)
                    made += 1
                    done.append(dict(action, call_id=None, uncertain=True))
                    continue
                store.add_nurse_call(call_id, act.alert_id, act.nurse_phone, act.step)
                made += 1
                done.append(dict(action, call_id=call_id))
            return {"actions": done, "capped": capped} if capped else {"actions": done}
        finally:
            ladder_lock.release()

    @app.post("/hook/nurse_call", dependencies=[Depends(require_key)])
    async def hook_nurse_call(request: Request):
        data = await body_of(request)
        phone, call_id, outcome = call_fields(data)
        accepted = data.get("accepted") is True or str(data.get("accepted")).strip().lower() in ("true", "yes", "1")
        if accepted:
            outcome = "answered"  # the nurse said yes during the call, so there is no call status yet
        alert_id = str(data.get("alert_id") or "")
        acked = bool(accepted and alert_id and ack_alert(alert_id))  # even when no running call matches
        if not norm_phone(phone) and not call_id:
            return {"ok": True, "acked": True} if acked else {"ok": False}
        result, call = store.finish_nurse_call(phone, outcome, call_id)
        if result == "unmatched":
            return {"ok": True, "acked": True} if acked else {"ok": False, "reason": "no running call"}
        if accepted:  # also when the result came first: never answer ok for a yes that was not saved
            ack_alert(call["alert_id"])
        if result == "duplicate":
            return {"ok": True, "duplicate": True}
        return {"ok": True, "outcome": outcome}

    @app.get("/nurse/today", dependencies=[Depends(require_key)])
    def nurse_list(format: str = "json"):
        data = nurse_today(patients(), store.alerts(), store.calls(), store.events(), now(), nurse_calls=store.nurse_calls())
        return HTMLResponse(render_html(data)) if format == "html" else data

    def require_nurse_key(nurse_key: str):
        if not settings.nurse_key or not hmac.compare_digest(nurse_key.encode(), settings.nurse_key.encode()):
            raise HTTPException(status_code=404, detail="not found")

    @app.get("/nurse/{nurse_key}/today", dependencies=[Depends(require_nurse_key)])
    def nurse_page(nurse_key: str):
        data = nurse_today(patients(), store.alerts(), store.calls(), store.events(), now(), include_alert_ids=True,
                           nurse_calls=store.nurse_calls())
        return HTMLResponse(render_nurse_page(data, nurse_key), headers={"Cache-Control": "no-store"})

    @app.post("/nurse/{nurse_key}/ack/{alert_id}", dependencies=[Depends(require_nurse_key)])
    def nurse_ack(nurse_key: str, alert_id: str):
        ack_alert(alert_id)
        return RedirectResponse(f"/nurse/{quote(nurse_key, safe='')}/today", status_code=303)

    @app.get("/ack/{alert_id}")
    def ack(alert_id: str):
        if not ack_alert(alert_id):
            raise HTTPException(status_code=404, detail="unknown alert")
        return {"ok": True}

    return app
