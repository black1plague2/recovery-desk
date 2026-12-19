# Clinic Brain (Recovery Desk)
Rules, stages, fixed patient lines and the FastAPI functions that Kipps calls. No network in tests.
1. From the repo root: `py -3.12 -m venv brain\.venv`
2. `brain\.venv\Scripts\python -m pip install -r brain\requirements.txt`
3. `brain\.venv\Scripts\python -m pytest brain\tests -q` (all tests, offline)
4. Run the server: set `BRAIN_KEY`, then `brain\.venv\Scripts\python -m uvicorn brain.main:app`
5. Variable names are in `.env.example`; never commit real values.
