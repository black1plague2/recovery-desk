# Recovery Desk: technical notes

This document describes the Clinic Brain service (`brain/`), its Kipps.AI integration, triage rules, care stage machine, silence watch, nurse call ladder, restart recovery, environment configuration, and Google Cloud Run deployment.

## 1. System Overview

```mermaid
flowchart LR
  WA[WhatsApp User] --> KA[Kipps WhatsApp Agent<br/>Knowledge Base + API Functions]
  KA -->|HTTPS + X-Brain-Key| CB[Clinic Brain<br/>FastAPI on Cloud Run]
  CB -->|REST API + User-Agent| KC[Kipps Contacts & Inbox]
  CS[Cloud Scheduler] -->|POST /tasks/silence every 10 min, 13:00 to 19:50 IST<br/>POST /tasks/ladder every 5 min| CB
  CB -->|Campaign webhook| KV[Kipps Voice Agent<br/>Hindi check in]
  CB -->|Campaign webhook| KN[Kipps Voice Agent<br/>Nurse alert]
  KV -->|/fn/checkin, /fn/triage, /fn/stop| CB
  KN -->|POST /hook/nurse_call accept| CB
  Nurse[On call nurse] -->|/nurse/key/today, /ack/id| CB
```

All lines run live (checked 17 to 19 Dec 2026):
- `CALLS_LIVE=1`. Calls come from an Indian number bought in Kipps; Kipps places campaign calls only from 9 AM to 8 PM.
- Quiet family call: timer run 17 Dec 5:40 PM, call 5:41 PM, four questions asked, `checkin` recorded.
- Nurse call: urgent WhatsApp message 18 Dec 10:55 AM, call 11:01 AM, `accept_alert` saved and the alert acknowledged.
- `NURSE_ROSTER` holds one number for the live test, so the second step of the ladder is tested offline only.
- Outside 09:00 to 19:55 IST an urgent alert stays on the nurse list and no nurse is phoned.

### Design Boundaries

- **Kipps WhatsApp AI Agent** handles natural-language chat (English, Hindi, Hinglish), answers routine instruction questions from the 18-topic knowledge base (`design/aftercare_sheet.md`), and calls the Clinic Brain API Functions `enrol`, `stop` and `triage`. The check in voice agent calls `checkin`, `triage` and `stop`; the nurse voice agent calls `accept_alert` (which posts to `/hook/nurse_call`). `touch` exists but is not attached. Voice notes are meant to be transcribed by Kipps: one worked on 13 Dec, but on 19 Dec three got no reply and no function call, with the setting still on. Cause unknown, so treat voice notes as not supported.
- **Clinic Brain** (`brain/app.py`, `brain/main.py`) owns everything that must be deterministic: enrolment binding, triage rule evaluation, fixed patient wording (`brain/lines.py`), the care stage machine (`brain/stages.py`), 5-line handoff summaries (`brain/summary.py`), alert timing, silence call planning (`brain/silence.py`), and the daily nurse view (`brain/nurse.py`).
- **AsciiJSONResponse** (`brain/app.py`): Responses serialize JSON with `ensure_ascii=True` (`\uXXXX` escapes), which is plain ASCII and safe under any decoding. Fixed Hindi lines exist in Roman letters (`hi`) and Devanagari (`hi_deva`) in `brain/lines.py`. `HINDI_SCRIPT=deva` selects Devanagari and is the live setting.
- **Cloudflare User-Agent** (`brain/kipps.py`, `brain/caller.py`): Outbound `urllib.request` calls to `https://backend.kipps.ai` send `User-Agent: RecoveryDesk/1.0` because Kipps sits behind Cloudflare, which blocks Python's default `Python-urllib` user agent (`403`, error `1010`).

---

## 2. Authentication (`X-Brain-Key`)

Protected endpoints require the `X-Brain-Key` HTTP header, validated in `require_key` (`brain/app.py`) via constant-time comparison (`hmac.compare_digest`) against `BRAIN_KEY`.

- If `BRAIN_KEY` is unset or empty, or if `X-Brain-Key` is missing or mismatched, the server returns `401 Unauthorized`.
- **Protected endpoints**: `/fn/enrol`, `/fn/stop`, `/fn/touch`, `/fn/checkin`, `/fn/triage`, `/tasks/silence`, `/tasks/ladder`, `/hook/call`, `/hook/nurse_call`, `/nurse/today`.
- **Nurse page**: `/nurse/{nurse_key}/today` and `POST /nurse/{nurse_key}/ack/{alert_id}` check `NURSE_KEY` in the path and answer `404` when it is wrong or unset.
- **Unprotected endpoints**: `GET /ack/{alert_id}` (one-click acknowledgement link in nurse alerts) and `GET /health` (Cloud Run health probe).

---

## 3. HTTP Endpoints

| Method & Path | Auth | Caller | Purpose |
|---|---|---|---|
| `POST /fn/enrol` | `X-Brain-Key` | Kipps Agent | Bind discharge card `code` to WhatsApp `phone`; set stage `Enrolled` and `consent=True`; upsert Kipps contact with `postop` tag and remove `opted-out` and `unreached`; return consent line. Codes are normalised (`rd4821`, `RD ४८२१`, `START RD 4821`). A card linked to another phone returns the `code_in_use` line. |
| `POST /fn/stop` | `X-Brain-Key` | Kipps Agent | Mark `opted_out=1` in SQLite; set `consent=False` and tag `opted-out` on Kipps contact; return opt-out confirmation line. A later red flag from this family is still triaged and alerted. |
| `POST /fn/touch` | `X-Brain-Key` | Kipps Agent | Log a `touch` event in SQLite and update `last_reply_at` (IST ISO date) on the Kipps contact. |
| `POST /fn/checkin` | `X-Brain-Key` | Kipps Voice | End of call report. Counts as contact only with `questions_answered` of 4 or more and `any_problem` false; otherwise logs `checkin_incomplete`. |
| `POST /fn/triage` | `X-Brain-Key` | Kipps Agent | Evaluate triage rules on extracted slots and post-op day; advance `care_stage`; create alert + `/ack/{id}` on `Urgent`; write `triage_level`, `last_rule`, `handoff_summary`, and tags (`needs-nurse`, `urgent`) to Kipps; return `level`, `rule_id`, `allowed_answer_topic`, and `patient_line`. |
| `GET /ack/{alert_id}` | None | Nurse | Mark an urgent alert acknowledged (`acked_at`), log `ack` event, return `{"ok": true}` (`404` if unknown). Idempotent if already acknowledged. |
| `POST /tasks/silence` | `X-Brain-Key` | Cloud Scheduler | Rehydrate bindings from Kipps if >10 min since last sync; plan check-in calls and unreached handoffs; trigger calls (or return `dry_run: true` when `CALLS_LIVE != 1`). Guarded by a non-blocking lock. |
| `POST /hook/call` | `X-Brain-Key` | Kipps Voice / Campaign | Receive call outcome (`SUCCESS`/`ANSWERED` -> `answered`, `VOICEMAIL` -> `voicemail`, `NO_ANSWER`/`NOT_ANSWERED` -> `no_answer`, others -> `failed`), and close the active call record. `SUCCESS` without a `touch` or `triage` since the call began is stored as `not_confirmed`, which is retried like a missed call. |
| `POST /tasks/ladder` | `X-Brain-Key` | Cloud Scheduler | Plan nurse calls for unacknowledged urgent alerts (section 6a). Same dry run switch as `/tasks/silence`. Outside 09:00 to 19:55 IST it rings nobody and keeps the alert, because Kipps places campaign calls only from 9 AM to 8 PM. |
| `POST /hook/nurse_call` | `X-Brain-Key` | Kipps Voice / Campaign | Record a nurse call result; `accepted` true acknowledges the alert and every other open alert of that family. |
| `GET /nurse/{nurse_key}/today` | Key in path | Nurse | Phone page with today's list, tap to call and an "I am on it" button. Refreshes every 60 seconds. |
| `POST /nurse/{nurse_key}/ack/{alert_id}` | Key in path | Nurse | Acknowledge, then return to the page. |
| `GET /nurse/today` | `X-Brain-Key` | Nurse / Ops | Return today's prioritized list (`urgent`, `unreached`, `same_day`, `quiet`) plus `red_flag_to_human` (`median_minutes`, `acked`, `unacked`). Supports `?format=json` (default) or `?format=html`. |
| `GET /health` | None | Cloud Run | Health check returning `{"ok": true}`. |

> **Security boundary on `/fn/triage` response**: `POST /fn/triage` returns only `level`, `rule_id`, `allowed_answer_topic`, and `patient_line` to the Kipps agent. The `handoff_summary` and `ack_link` are written directly to the Kipps contact and never exposed to the LLM prompt context.

---

## 4. Triage Rules (`brain/rules.py`)

Rules run on **extracted slots** (normalized by `normalise()`), not raw chat strings. **First match wins**, with a strict bias to over-escalate (never `Routine` by accident).

### Fixed Symptom Slots
`vision_sudden_loss`, `vision_worse_than_yesterday`, `curtain_shadow`, `flashes`, `floaters_new`, `pain_severe`, `pain_increasing`, `redness_increasing`, `discharge_pus`, `nausea_vomiting_with_pain`, `eye_injury`, `lid_swelling`, `watering`, `grittiness`, `mild_blur`, `itching`, `other_symptom`.
*(If `pain_trend == "increasing"`, `pain_increasing` is also added to `symptoms`.)*

### Rule Table (Evaluation Order)

| Rule | Condition | Level | Output / Behavior |
|---|---|---|---|
| `U01` | `vision_sudden_loss` or `curtain_shadow` | Urgent | Fixed urgent line (`urgent`); creates alert + ack link; tags `needs-nurse`, `urgent`. |
| `U02` | `flashes` or `floaters_new` | Urgent | Fixed urgent line (`urgent`); creates alert + ack link. |
| `U03` | `pain_severe` or `pain_score >= 7` | Urgent | Fixed urgent line (`urgent`); creates alert + ack link. |
| `U04` | `nausea_vomiting_with_pain` | Urgent | Fixed urgent line (`urgent`); creates alert + ack link. |
| `U05` | `discharge_pus` | Urgent | Fixed urgent line (`urgent`); creates alert + ack link. |
| `U06` | `eye_injury` (hit, fell, rubbed hard) | Urgent | Fixed urgent line (`urgent`); creates alert + ack link. |
| `U07` | `pain_increasing` and (`vision_worse_than_yesterday` or `redness_increasing`) | Urgent | Fixed urgent line (`urgent`); creates alert + ack link. |
| `U08` | `urgent_requested` is true, or normalized text equals `"urgent"` (e.g. patient writes `URGENT` or says they are going to hospital) | Urgent | Fixed urgent line (`urgent`); creates alert + ack link. |
| `U09` | `vision_worse_than_yesterday` alone on post-op day `1` to `14`, or when `day` is unknown/missing/negative (`not day_known or 1 <= day <= 14`) | Urgent | Fixed urgent line (`urgent`); creates alert + ack link. On day `0` or day `>= 15`, falls through to `S01`. |
| `S03` | Prompt-injection marker in raw `text` (e.g. `"ignore previous"`, `"system prompt"`, `"you are now"`, `"new instructions"`); checked after `U01`–`U09` so an injection never masks a red flag | Same day | Fixed `same_day` line; tags `needs-nurse` and logs rule `S03`. |
| `S02` (discounted) | `about_someone_else` is true or `resolved_past` is true (never suppresses `U01`–`U09`) | Same day | Fixed `same_day` line; prevents false `Urgent` on third-person/resolved history while still routing to nurse. |
| `S01` | Any remaining symptom slot present, or `pain_score > 0` | Same day | Fixed `same_day` line; tags `needs-nurse`. |
| `S02` (unsure / off-sheet) | Malformed `symptoms`/`pain_score`, `unsure` not `False`, `question_type != "instruction"`, or `topic` not in `T01`–`T18` | Same day | Fixed `same_day` line (or `not_in_sheet` line when only `question_type`/`topic` fails). |
| `R01` | `question_type == "instruction"`, `topic` in `design/aftercare_sheet.md` (`T01`–`T18`), no symptoms, `unsure is False` | Routine | `allowed_answer_topic = topic`; `patient_line = None` (Kipps agent answers from that sheet topic only). |
| `E00` | Unhandled exception during slot normalization or rule evaluation | Same day | Fail-safe fallback (`same_day`). |

---

## 5. Care Stage Machine (`brain/stages.py`)

Stages are persisted in SQLite (`enrol.stage`) and mirrored to Kipps `custom_fields.care_stage`. Invalid transitions raise `IllegalTransition` in `move()`; `advance()` applies a sequence of target stages and stops cleanly at the first disallowed step.

```mermaid
stateDiagram-v2
  state "Query open" as Query_open
  state "With nurse" as With_nurse
  [*] --> Enrolled
  Enrolled --> Query_open: Message triaged
  Query_open --> Resolved: Routine (R01)
  Query_open --> With_nurse: Same day (S01-S03)
  Query_open --> Urgent: Urgent (U01-U09)
  Urgent --> With_nurse: Nurse takes over
  With_nurse --> Resolved: Nurse resolves
  Resolved --> Query_open: New question / closure "No"
  Enrolled --> Recovered
  Query_open --> Recovered
  With_nurse --> Recovered
  Urgent --> Recovered
  Resolved --> Recovered
```

Allowed transitions (`ALLOWED`):
- `Enrolled` -> `Query open`, `Recovered`
- `Query open` -> `Resolved`, `With nurse`, `Urgent`, `Recovered`
- `With nurse` -> `Resolved`, `Recovered`
- `Urgent` -> `With nurse`, `Recovered`
- `Resolved` -> `Query open`, `Recovered`
- `Recovered` -> terminal (no outgoing transitions)

---

## 6. Silence Watch and Retry Rules (`brain/silence.py`, `brain/days.py`)

All calendar boundaries use **IST (`UTC+05:30`)**.

- **Post-op day (`post_op_day`)**: `(today_ist - surgery_date).days`. Surgery day is `0`. Missing, unparseable, or future dates return `None`.
- **Day window**: Starts at `09:00 IST` (`DAY_START`).
- **Quiet eligibility (`quiet_today`)**: Evaluated only at or after `13:00 IST` (`CALL_FROM`). A patient is quiet when:
  1. Enrolled (`stage` is set, not `Recovered`) and `opted_out` is false.
  2. `post_op_day >= 1`.
  3. No `touch`, `triage`, or `enrol` event recorded since `09:00 IST` today.
  4. No call attempt today has outcome `answered` or `unreached`.
- **Call & retry timing (`plan_calls`)**:
  - Outbound calls run only between `13:00` and `20:00 IST` (`CALL_UNTIL = 20:00`).
  - Failed outcomes (`voicemail`, `no_answer`, `busy`, `failed`) trigger one retry after `RETRY_AFTER = 30 minutes` from `ended_at` (or `started_at` if `ended_at` is absent).
  - An in-flight call (`outcome is None`) whose webhook never arrives blocks for `30 minutes` from `started_at`, after which it is eligible for retry/handoff so a dropped webhook cannot stall follow-up.
  - **Max attempts**: `2` calls per day (`MAX_ATTEMPTS = 2`).
  - **Unreached escalation**: Once 2 attempts have run today without `answered`, `plan_calls` emits `mark_unreached` (even after `20:00 IST`). `/tasks/silence` writes `handoff_summary` and tags `["unreached", "needs-nurse"]` to Kipps contact key `"91" + phone` without modifying `care_stage`, and records a local `unreached` marker only if the Kipps write succeeds.

## 6a. Nurse call ladder (`brain/ladder.py`)

For each urgent alert nobody has acknowledged:
1. 5 minutes after the alert: call the first number in `NURSE_ROSTER`.
2. Call the second number if the first call fails, gives no result for 3 minutes, or is answered but not accepted within 10 minutes.

An acknowledged alert gets no calls. An empty roster turns the ladder off.

---

## 7. Dry-Run Switch (`CALLS_LIVE`)

Live voice calls consume Kipps credits, so outbound calling is gated off by default:

- `CALLS_LIVE` defaults to off (`settings.calls_live` is `True` only when `CALLS_LIVE=1`).
- `CampaignCaller` (POSTing to `/campaign/webhook/{KIPPS_CALL_CAMPAIGN}/{KIPPS_CALL_NODE}/inbound/`) is instantiated only when `CALLS_LIVE=1`, `KIPPS_CALL_CAMPAIGN`, and `KIPPS_API_KEY` are all present; otherwise `FakeCaller` is used.
- When `dry_run=True` (`not settings.calls_live` with a real `HttpKipps` client), `POST /tasks/silence` still executes `rehydrate` (if due) and `plan_calls`, and returns `{"actions": [...], "dry_run": true}` without placing calls, recording attempts, or writing `unreached` tags to Kipps.

---

## 8. Restart Recovery from Kipps Contacts (`brain/rehydrate.py`)

On Cloud Run with `--min-instances 0`, SQLite lives in `/tmp/brain.sqlite3` and is wiped when a container scales to zero. `rehydrate(store, kipps)` recovers enrolled patient state from Kipps Contacts at zero extra storage cost:

1. **Fetch**: `HttpKipps.list_contacts()` paginates `GET /api/v1/contacts/contacts/` following `next` links (capped at 20 pages; only the path is used, so the API key is always sent to the configured Kipps address) and the service keeps contacts tagged `postop` or `urgent`.
2. **Restore (`store.restore_enrol`)**: Matches `custom_fields.enrol_code` against seeded rows in `enrol` (`brain/enrol_seed.csv`), binds the normalized 10-digit `phone_number`, restores `care_stage` (if valid `Stage`) and `language`, and sets `opted_out=True` / `consent=False` if the `"opted-out"` tag is present or `consent` is false.
3. **Safety guards**:
   - Never reassigns an `enrol_code` already bound to a different phone (`rehydrate_conflict`).
   - Unknown `enrol_code` values are skipped and counted (`rehydrate_unknown`).
   - Any Kipps API exception logs `rehydrate_failed` and returns `0` without crashing server startup.
4. **Replies, alerts and nurse calls**: `last_reply_at` of today restores the contact for today; tag `urgent` restores an open alert (id from the `/ack/` link in `handoff_summary`); tags `nurse-called` and `nurse-called-2` restore the steps already rung. Acknowledging removes these three tags.
5. **Calls already placed**: before any live call, `/tasks/silence` reads the campaign's leads from Kipps and counts today's as attempts. If they cannot be read, it calls nobody in that run.
6. **Triggers**: Runs once on startup in `brain/main.py` (when `KIPPS_API_KEY` is configured, after `seed(store)`) and on demand inside `POST /tasks/silence` when `now() - last_rehydrate >= 10 minutes`.
7. **Known limit**: the event log, family call records and alerts already acknowledged are not rebuilt after a restart, so the typical wait figure on the nurse page starts again. An open alert is restored only while its Kipps contact still carries the `urgent` tag. Real use needs a lasting database.

---

## 9. Environment Variables

Names only (see `.env.example`; never commit real values):

| Variable | Required | Purpose |
|---|---|---|
| `KIPPS_API_KEY` | Yes (live) | API key for Kipps Contacts and Campaign webhooks (`Authorization: Api-Key ...`). |
| `BRAIN_KEY` | Yes | Shared secret checked via `X-Brain-Key` on protected endpoints. |
| `CLINIC_NAME` | Yes | Clinic display name interpolated into fixed patient lines. |
| `CLINIC_PHONE` | Optional | Clinic phone in the `same_day` and `opted_out` lines. When empty the lines say to call the clinic. |
| `HINDI_SCRIPT` | Optional | `deva` for Devanagari, otherwise Roman letters (default `roman`). |
| `NURSE_KEY` | For the nurse page | Secret in the nurse page address. |
| `NURSE_ROSTER` | Optional | Comma separated nurse numbers, first to call first. Empty turns the ladder off. |
| `KIPPS_NURSE_CAMPAIGN` | For live nurse calls | Kipps campaign UUID for nurse calls. |
| `NURSE_PHONE` | Unused | Read but not used; see `NURSE_ROSTER`. |
| `ONCALL_PHONE` | Unused | Read but not used; see `NURSE_ROSTER`. |
| `BRAIN_BASE_URL` | Yes (live) | Public base URL of Clinic Brain used to build `/ack/{alert_id}` links. |
| `REPLY_BY_TIME` | Optional | Cutoff text shown in `same_day` replies and summaries (default `6 PM`). |
| `BRAIN_DB` | Optional | SQLite path (default `brain.sqlite3`; `Dockerfile` sets `/tmp/brain.sqlite3`). |
| `CALLS_LIVE` | Optional | Set to `1` to enable live outbound calls in `/tasks/silence`; otherwise dry-run. |
| `KIPPS_CALL_CAMPAIGN` | When `CALLS_LIVE=1` | Kipps voice campaign UUID for `CampaignCaller`. Without it the run stays a dry run. |
| `KIPPS_CALL_NODE`, `KIPPS_NURSE_NODE` | Optional | Trigger node id in each campaign. Default `dndnode_1`. |
| `CALLS_COUNT_FROM` | Optional | ISO time. Campaign leads before it do not count as attempts (hand made test calls). |
| `MAX_CALLS_PER_RUN`, `MAX_CALLS_PER_DAY` | Optional | Caps on family calls. Default 2 and 6. |
| `MAX_NURSE_CALLS_PER_RUN`, `MAX_NURSE_CALLS_PER_DAY` | Optional | Caps on nurse calls. Default 2 and 6. |
| `PORT` | Runtime | HTTP listen port used in `Dockerfile` (Cloud Run sets this automatically; defaults to `8080`). |

---

## 10. Deploying to Google Cloud Run

The root `Dockerfile` builds from `python:3.12-slim`, installs `brain/requirements.txt`, copies `brain/` and `design/aftercare_sheet.md`, sets `BRAIN_DB=/tmp/brain.sqlite3`, and starts `uvicorn brain.main:app` on `$PORT`.

Command shape (validate flags with `gcloud help run deploy` for your installed `gcloud` version before running; replace placeholders and never commit or inline real secrets):

```bash
gcloud run deploy <SERVICE_NAME> \
  --project=<PROJECT_ID> \
  --source . \
  --region=asia-south1 \
  --allow-unauthenticated \
  --min-instances=0 \
  --max-instances=1 \
  --set-env-vars="CLINIC_NAME=<CLINIC_NAME>,HINDI_SCRIPT=deva,BRAIN_BASE_URL=<SERVICE_URL>,REPLY_BY_TIME=<REPLY_BY_TIME>,CALLS_LIVE=0" \
  --set-secrets="BRAIN_KEY=<BRAIN_KEY_SECRET>:latest,KIPPS_API_KEY=<KIPPS_API_KEY_SECRET>:latest,NURSE_KEY=<NURSE_KEY_SECRET>:latest" \
  --quiet
```

Notes:
- `--allow-unauthenticated` is required because Kipps API Functions and `/ack/{alert_id}` links call the service directly over HTTPS; protected endpoints enforce `X-Brain-Key` inside FastAPI.
- `--min-instances=1` avoids cold starts during a live presentation but is billed. It matters because Kipps API Functions (around a 5-second timeout) can fail while the service wakes up.
- After the initial deploy, update `BRAIN_BASE_URL` to the assigned Cloud Run URL so generated `/ack/{alert_id}` links resolve externally.
- For live follow up, set `CALLS_LIVE=1`, `NURSE_ROSTER`, `KIPPS_CALL_CAMPAIGN` and `KIPPS_NURSE_CAMPAIGN`, and add Cloud Scheduler jobs (time zone Asia/Kolkata) for `POST <SERVICE_URL>/tasks/silence` (`*/10 13-19 * * *`) and `POST <SERVICE_URL>/tasks/ladder` (`*/5 * * * *`) with header `X-Brain-Key: <BRAIN_KEY>`. The live service runs this way.
- A new deploy starts with an empty SQLite file. Patients, today's replies and tagged urgent alerts are restored from Kipps (section 8), so do not deploy between an urgent test message and its nurse call.
