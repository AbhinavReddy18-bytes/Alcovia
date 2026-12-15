# Alcovia

I built a FastAPI and SQLite demo that takes a student from payment or a trial grant through parent onboarding, first login, and adaptive in-app questions.

[Watch my Loom walkthrough](https://www.loom.com/share/8eebe391020b4177805c3a41579f97de)

## Run locally

I tested on Python 3.13 on macOS. GitHub Actions runs on Python 3.11. Use either version from the repository folder.

```sh
python3.13 -m venv .venv  # python3.11 also works
source .venv/bin/activate
python -m pip install -r requirements.txt
ALCOVIA_DB="$(mktemp -d)/alcovia-demo.sqlite3" \
ALCOVIA_DEMO_START=2026-12-15T18:00:00+05:30 \
python -m uvicorn app:app --no-access-log
```

## Try the demo

1. Create `mac-test-student` with a mock payment or a trial grant. Use fictional contacts. [API docs](http://127.0.0.1:8000/docs) · [Admin panel](http://127.0.0.1:8000/demo/admin)
2. In the admin panel, advance the clock by **240 minutes** to **10 p.m. IST**, then by **600 minutes** to **8 a.m. IST**. The reminder I queued overnight appears in the student’s notification history at 8 a.m.
3. Open the parent form from that history and submit it. This queues the mock APK messages. Simulate a successful login with `POST /demo/app/students/{student_id}/first-login`, then open the student page. For a different student, use their ID in the URL. [Student onboarding](http://127.0.0.1:8000/demo/app/students/mac-test-student/onboarding)

## Assumptions I made

- I use one enrollment per student ID, expire parent links after seven days, and default to three reminders before escalating to the CRO at the next due check. SQLite preserves the clock, stage, and notification history across restarts.
- I use saved answers and editable rules to decide which question comes next. Each student keeps the version of the question tree they started with.
- I use a mock outbox and a placeholder APK URL. Set `ALCOVIA_APK_URL` to point to a real build. I treat first successful login as the activation event. The demo routes are for local use.
- I added a mock delivery endpoint to simulate failures for a recipient and channel. Retries wait 5 and then 15 minutes, respect quiet hours, and appear in notification history.

Run `python -m unittest discover -s tests -v` to verify the HTTP flows.
