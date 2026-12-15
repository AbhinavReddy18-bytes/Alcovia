# Alcovia

Run locally with Python 3.11 or 3.13 (CI uses 3.11).

```sh
python3.11 -m venv .venv  # use python3.13 if you installed 3.13
source .venv/bin/activate
pip install -r requirements.txt
ALCOVIA_DEMO_START=2026-12-15T18:00:00+05:30 uvicorn app:app --no-access-log
```

Open the [admin panel](http://127.0.0.1:8000/demo/admin) for the pipeline, outbox, trial grants, configuration, and demo clock. Use [API docs](http://127.0.0.1:8000/docs). With fictional contacts, trigger a payment or trial and open the parent link from the student’s notification history. Advance the demo clock by 240 minutes to 10 p.m. IST, then by 600 minutes to 8 a.m. The reminder appears at 8 a.m. Submit the form to queue APK messages, then simulate a successful Android login with the demo first-login endpoint. In production, the Android authentication backend would emit this event after successful login. An APK link click is insufficient to confirm installation. Set `ALCOVIA_APK_URL` to use a real build.

After simulating first login, open the [student onboarding page for `mac-test-student`](http://127.0.0.1:8000/demo/app/students/mac-test-student/onboarding). The link requires the app to be running locally and that student ID to exist. For another student, replace `mac-test-student` in the URL with their ID. Edit questions and their conditions through the demo admin API. The student keeps the question tree they started with. Branching uses stored answers and deterministic rules. An LLM could draft copy for review.

SQLite preserves the clock, stage, and notification history across restarts. One enrollment per student ID. Parent links expire after seven days. By default, three reminders go out before the next due check escalates to the CRO. Before triggering a notification, use the mock delivery API to simulate failures for a recipient and channel. The worker retries after 5 and 15 minutes, respects quiet hours, and records attempts in notification history. Demo routes are for local use. Run `python -m unittest discover -s tests -v` to verify the HTTP flows.
