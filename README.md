# Alcovia

Run locally with Python 3.9+.

```sh
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
uvicorn app:app
```

Open [API docs](http://127.0.0.1:8000/docs). Submit a mock payment with `event_type` set to `payment.succeeded`, or grant a trial. Use fictional contacts and an E.164 phone number. Then fetch the student via the demo admin endpoint to inspect their stage and three queued notifications.

This milestone assumes one onboarding per student ID. SQLite stores the trigger receipt, stage, and mock outbox in a single transaction. Demo routes are unauthenticated and intended for local use. The parent form link and actual delivery are future milestones.
