# Recovery Desk

**Silence is a symptom.** Recovery Desk is a WhatsApp desk for families looking after someone who has just had a cataract operation. It answers everyday care questions from the clinic's own sheet, passes every symptom to a nurse, and notices when a family goes quiet.

Built on Kipps.AI for the Agentic AI Hackathon Season 2, Support track.

![How Recovery Desk fits together](docs/architecture.png)

## The problem

After a cataract operation the patient goes home the same day with a sheet of paper. The family has small questions: when do the drops go in, can she cook, can he bend to pray? Between those questions sit the serious ones: sudden loss of sight, rising pain, pus. The family may not know which is which, and a busy clinic may not notice the family that has stopped writing.

## How it works

**For the family**

* Send `START` and the code on the discharge card on WhatsApp. The desk replies with a short consent note in the language on the card.
* Ask by text in Hindi, English or a mix.
* Care questions get a short answer from the clinic's own sheet of 18 topics.
* Anything about how the eye feels or looks goes to a nurse, and the family gets a fixed safety message written in advance.
* Send `STOP` to opt out. If that family later writes about a warning sign, it still reaches the nurse.

**For the nurse**

* Each case is written on the patient's Kipps contact in five lines: who, how urgent and why, the family's own words, what the desk told them, and what to do next.
* A private phone page lists today's patients, urgent ones first, with a tap to call and an "I am on it" button.
* The page also shows the typical wait from red flag to human.

```mermaid
flowchart LR
  A[Family writes on WhatsApp] --> B[Kipps agent picks out the facts]
  B --> C{Clinic Brain checks the rules}
  C -->|Care question| D[Answer from the clinic sheet]
  C -->|Symptom or unsure| E[Nurse replies the same day]
  C -->|Warning sign| F[Urgent message and nurse list]
```

**When a family goes quiet**

From the day after the operation, a family that has not written by 1 pm is due a call in Hindi. If it is missed there is one more try 30 minutes later, then the family goes on the nurse's list.

```mermaid
flowchart LR
  A[No message by 1 pm] --> B[Check in call is due]
  B --> C{Answered?}
  C -->|Yes| D[Done for today]
  C -->|No| E[One more try after 30 minutes]
  E -->|Still no| F[Nurse list: unreached]
```

**When an urgent case waits**

If nobody on the nurse list has said "I am on it" within 5 minutes, Recovery Desk phones the nurse. It checks every 5 minutes, so the call comes within about 10. The call says an urgent case is waiting and asks for a yes. The yes is saved, and the case is marked as taken. If the nurse does not take it, the next nurse on the list is called.

```mermaid
flowchart LR
  A[Urgent message] --> B[Fixed safety reply and nurse list]
  B --> C{Taken within 5 minutes?}
  C -->|Yes| D[No call needed]
  C -->|No| E[Call the nurse]
  E -->|Says yes| F[Case marked as taken]
  E -->|No answer| G[Call the next nurse]
```

## How Kipps.AI is used

| Kipps part | What it does here |
|---|---|
| WhatsApp agent | Talks to the family and calls our functions `enrol`, `triage` and `stop` |
| Knowledge base | Holds the clinic's aftercare sheet, the only source for care answers |
| Contacts | Keeps the eye, surgery date, language, care stage, urgency and the five line nurse summary, plus tags such as `urgent` and `needs-nurse` |
| Voice agents | Two Hindi callers: a check in call to a quiet family, and a call to the nurse when an urgent case waits |
| Campaigns | Our service starts each call through a Kipps campaign, from an Indian calling number |

Our own service, Clinic Brain, runs on Google Cloud Run. It holds everything that must give the same result every time: the urgency rules, the care stages, the fixed messages and the follow up timing.

One message from a family sets off several steps: pick out the facts, check the rules, move the care stage, write the nurse summary and tags to Kipps Contacts, and reply.

## What runs today

| Part | Status |
|---|---|
| Join with a card code, care answers, warning signs, STOP | Live, tried on a real phone |
| Voice notes | **Not working today.** One worked on 13 Dec and was passed to the nurse in 15 seconds. On 19 Dec three got no reply inside Kipps, and our service never received them. Families should type urgent messages |
| Contact fields, tags, care stage and nurse summary in Kipps | Live |
| Nurse phone page | Live |
| Hindi check in call to a quiet family | Live. A timer checks every 10 minutes and the call starts by itself. Tried on a real phone on 17 and 19 Dec: all four questions asked and the answer saved |
| Calling the nurse when an urgent case waits 5 minutes | Live. Tried on a real phone on 18 Dec: the call came by itself, the nurse's yes was saved and the case marked as taken |
| Second try after a missed check in call, then the nurse list | Built and tested offline. Not yet tried on a real phone |
| Calling a second nurse | Built and tested offline. The live list has one nurse, so a missed nurse call is not repeated and the case stays on the list |

Nurse calls go out only between 9 am and 8 pm, and family check in calls between 1 pm and 8 pm. At night an urgent case still gets the safety reply and waits on the nurse list, but no nurse is phoned until morning. The urgency rules have not yet been checked by an eye doctor.

## Why it is different

* **The model never writes safety advice.** Urgent, same day, consent and opt out messages are fixed text.
* **The model reads, fixed rules decide.** The agent turns a message into facts, such as pain 8 out of 10 or sight worse than yesterday. The same facts always give the same decision.
* **When unsure, it asks a human.** Anything unclear goes to the nurse.
* **Silence counts.** A family that stops writing is a reason to act.

## Safety and privacy

* Recovery Desk does not diagnose or give medical advice. It has not been used with real patients.
* Shanti Eye Clinic, its patients and its aftercare sheet are made up for this project. The sheet is adapted from public NHS leaflets. A real clinic would use its own.
* No keys or real patient data are in this repository.

## Run it yourself

You need Python 3.12. On Windows, from the main folder:

```
py -3.12 -m venv brain\.venv
brain\.venv\Scripts\python -m pip install -r brain\requirements.txt
brain\.venv\Scripts\python -m pytest brain\tests -q
```

On Mac or Linux, use `python3.12 -m venv brain/.venv` and `brain/.venv/bin/python`.

All 306 tests run offline. They make no calls and send no messages. Setup, rules and limits are in the [technical notes](docs/ARCHITECTURE.md).
