import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from urllib.parse import urlencode
from datetime import datetime


@contextmanager
def server(database, start="2026-12-15T10:00:00+05:30"):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    base_url = f"http://127.0.0.1:{port}"
    environment = dict(os.environ, ALCOVIA_DB=str(database), ALCOVIA_DEMO_START=start)
    with tempfile.TemporaryFile() as logs:
        process = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app:app", "--port", str(port)],
            cwd=Path(__file__).resolve().parents[1],
            env=environment,
            stdout=logs,
            stderr=subprocess.STDOUT,
        )
        try:
            for _ in range(100):
                if process.poll() is not None:
                    break
                try:
                    status, _ = request(base_url, "/openapi.json")
                except URLError:
                    time.sleep(0.1)
                    continue
                if status == 200:
                    break
            else:
                status = None
            if process.poll() is not None or status != 200:
                logs.seek(0)
                raise RuntimeError(logs.read().decode())
            yield base_url
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def request(base_url, path, payload=None, method=None, form=False):
    data = None if payload is None else (urlencode(payload) if form else json.dumps(payload)).encode()
    content_type = "application/x-www-form-urlencoded" if form else "application/json"
    http_request = Request(base_url + path, data, {"Content-Type": content_type}, method=method)

    def read(response):
        if response.headers.get_content_type() == "application/json":
            return json.load(response)
        return response.read().decode()

    try:
        with urlopen(http_request, timeout=2) as response:
            return response.status, read(response)
    except HTTPError as error:
        with error:
            return error.code, read(error)


class OnboardingSmokeTest(unittest.TestCase):
    def test_onboarding_triggers_and_replays_across_restart(self):
        payment_path = "/demo/webhooks/payments"
        trial_path = "/demo/admin/trials"
        trial = {
            "event_id": "trial-1",
            "student_id": "trial-student",
            "parent_email": "parent@example.com",
            "parent_phone": "+15551234567",
            "cro_email": "cro@example.com",
        }
        payment = dict(
            trial, event_id="payment-1", student_id="paid-student",
            event_type="payment.succeeded",
        )
        triggers = ((payment_path, payment), (trial_path, trial))

        with tempfile.TemporaryDirectory() as folder:
            database = Path(folder) / "onboarding.sqlite3"
            with server(database) as base_url:
                self.assertEqual(request(base_url, payment_path, dict(
                    payment, event_type="payment.failed"
                ))[0], 422)
                self.assertEqual(request(base_url, "/demo/admin/students/paid-student")[0], 404)
                for path, event in triggers:
                    self.assertEqual(request(base_url, path, event), (200, {
                        "student_id": event["student_id"], "created": True,
                    }))
                    self.assertFalse(request(base_url, path, event)[1]["created"])
                self.assertEqual(request(base_url, payment_path, dict(
                    payment, student_id="another-student"
                ))[0], 409)

            with server(database) as base_url:
                for path, event in triggers:
                    student_id = event["student_id"]
                    self.assertEqual(request(base_url, path, event), (200, {
                        "student_id": student_id, "created": False,
                    }))
                    self.assertEqual(request(base_url, trial_path, dict(
                        trial, event_id=f"new-trial-{student_id}", student_id=student_id,
                    )), (200, {"student_id": student_id, "created": False}))
                    status, snapshot = request(base_url, f"/demo/admin/students/{student_id}")
                    self.assertEqual(status, 200)
                    self.assertEqual(snapshot["enrollment"]["stage"], "awaiting_parent_form")
                    notifications = snapshot["notifications"]
                    self.assertCountEqual(
                        [(row["recipient_role"], row["channel"], row["recipient"], row["status"])
                         for row in notifications],
                        [
                            ("parent", "email", trial["parent_email"], "mock_queued"),
                            ("parent", "sms", trial["parent_phone"], "mock_queued"),
                            ("cro", "email", trial["cro_email"], "mock_queued"),
                        ],
                    )

    def test_parent_form_quiet_hours_escalation_and_expiry(self):
        trial = {
            "event_id": "trial-2", "student_id": "student",
            "parent_email": "parent@example.com", "parent_phone": "+15551234567",
            "cro_email": "cro@example.com",
        }
        with tempfile.TemporaryDirectory() as folder:
            database = Path(folder) / "forms.sqlite3"
            with server(database, start="2026-12-15T18:00:00+05:30") as base:
                self.assertEqual(request(base, "/demo/admin/trials", trial)[0], 200)
                path = "/demo/admin/students/student"
                clock = "/demo/admin/clock/advance"
                settings = "/demo/admin/reminder-settings"
                config = request(base, settings)[1]
                self.assertEqual(config["interval_minutes"], 240)
                self.assertEqual(request(base, settings, dict(config, max_reminders=1), method="PUT")[0], 200)
                original = request(base, path)[1]["notifications"]
                link = next(row["link"] for row in original if row["channel"] == "sms")
                self.assertEqual({row["link"] for row in original if row["recipient_role"] == "parent"}, {link})
                self.assertIn("Parent onboarding", request(base, link)[1])
                self.assertEqual(request(base, "/parent/invalid")[0], 404)
                self.assertEqual(request(base, clock, {"minutes": 240})[0], 200)
                self.assertEqual(len(request(base, path)[1]["notifications"]), 3)

            with server(database) as base:
                path = "/demo/admin/students/student"
                clock = "/demo/admin/clock/advance"
                request(base, clock, {"minutes": 599})
                self.assertEqual(len(request(base, path)[1]["notifications"]), 3)
                instant = request(base, clock, {"minutes": 1})[1]["now"]
                self.assertEqual(instant, int(datetime.fromisoformat("2026-12-16T08:00:00+05:30").timestamp()))
                messages = request(base, path)[1]["notifications"]
                self.assertEqual(len(messages), 6)
                self.assertEqual({row["template"] for row in messages[3:]}, {"parent_form_reminder_1"})
                request(base, clock, {"minutes": 240})
                request(base, clock, {"minutes": 240})
                messages = request(base, path)[1]["notifications"]
                self.assertEqual([row["template"] for row in messages[6:]], ["parent_form_escalation"])
                fields = {"student_name": "Demo Student", "student_phone": "+15551234568"}
                for _ in range(2):
                    self.assertIn("has been submitted", request(base, link, fields, form=True)[1])
                snapshot = request(base, path)[1]
                self.assertEqual(snapshot["enrollment"]["stage"], "awaiting_first_login")
                self.assertCountEqual(
                    [row["recipient_role"] for row in snapshot["notifications"] if row["template"] == "app_download"],
                    ["parent", "student"],
                )
                request(base, clock, {"minutes": 7 * 1440})
                self.assertEqual(request(base, link)[0], 404)
                self.assertEqual(len([
                    row for row in request(base, path)[1]["notifications"]
                    if row["template"].startswith("parent_")
                ]), 6)

    def test_install_reminder_rollover_and_first_login(self):
        trial = {
            "event_id": "install-trial", "student_id": "install-student",
            "parent_email": "parent@example.com", "parent_phone": "+15551234567",
            "cro_email": "cro@example.com",
        }
        path = "/demo/admin/students/install-student"
        clock = "/demo/admin/clock/advance"
        login = "/demo/app/students/install-student/first-login"
        with tempfile.TemporaryDirectory() as folder:
            database = Path(folder) / "install.sqlite3"
            with server(database, start="2026-12-15T18:00:00+05:30") as base:
                self.assertEqual(request(base, login, {})[0], 404)
                self.assertEqual(request(base, "/demo/admin/trials", trial)[0], 200)
                self.assertEqual(request(base, login, {})[0], 409)
                outbox = request(base, path)[1]["notifications"]
                link = next(row["link"] for row in outbox if row["channel"] == "sms")
                self.assertEqual(request(base, link, {
                    "student_name": "Demo", "student_phone": "invalid",
                }, form=True)[0], 422)
                self.assertEqual(request(base, link, {
                    "student_name": "Demo", "student_phone": "",
                }, form=True)[0], 200)
                request(base, clock, {"minutes": 240})
                self.assertEqual(len(request(base, path)[1]["notifications"]), 4)
            with server(database) as base:
                request(base, clock, {"minutes": 599})
                self.assertEqual(len(request(base, path)[1]["notifications"]), 4)
                request(base, clock, {"minutes": 1})
                snapshot = request(base, path)[1]
                self.assertCountEqual([
                    row["recipient_role"] for row in snapshot["notifications"]
                    if row["template"] == "install_reminder_1"
                ], ["parent", "cro"])
                recorded = request(base, login, {})[1]
                self.assertTrue(recorded["recorded"])
            with server(database) as base:
                self.assertEqual(request(base, login, {}), (200, dict(recorded, recorded=False)))
                request(base, clock, {"minutes": 1440})
                snapshot = request(base, path)[1]
                self.assertEqual(snapshot["enrollment"]["stage"], "awaiting_in_app_onboarding")
                self.assertEqual(len(snapshot["notifications"]), 6)

    def test_adaptive_questions_branch_and_preserve_in_progress_tree(self):
        trial = {
            "event_id": "questions-trial", "student_id": "questions-student",
            "parent_email": "parent@example.com", "parent_phone": "+15551234567",
            "cro_email": "cro@example.com",
        }

        def start_student(base, student_id):
            event = dict(trial, event_id=student_id, student_id=student_id)
            self.assertEqual(request(base, "/demo/admin/trials", event)[0], 200)
            outbox = request(base, f"/demo/admin/students/{student_id}")[1]["notifications"]
            link = next(row["link"] for row in outbox if row["channel"] == "sms")
            self.assertEqual(request(base, link, {"student_name": "Demo"}, form=True)[0], 200)
            self.assertEqual(request(base, f"/demo/app/students/{student_id}/first-login", {})[0], 200)

        def answer(base, path, question_id, value):
            return request(base, path, {"question_id": question_id, "value": value})

        with tempfile.TemporaryDirectory() as folder:
            database = Path(folder) / "questions.sqlite3"
            first = "/demo/app/students/questions-student/questions"
            config = "/demo/admin/question-tree"
            with server(database) as base:
                start_student(base, "questions-student")
                page = "/demo/app/students/questions-student/onboarding"
                self.assertIn("competitive exam", request(base, page)[1])
                self.assertEqual(answer(base, first, "exam_goal", "plan")[0], 409)
                result = answer(base, first, "exam", "no")[1]
                self.assertEqual(result["question"]["id"], "interest")
                self.assertEqual(answer(base, first, "exam_goal", "plan")[0], 409)
                self.assertEqual(answer(base, first, "exam", "yes")[0], 409)
                tree = request(base, config)[1]
                tree["questions"][1]["when"] = {"missing": "yes"}
                self.assertEqual(request(base, config, tree, method="PUT")[0], 422)
                tree["questions"][1]["when"] = {"exam": "yes"}
                tree["questions"][0]["prompt"] = "Are you preparing for an exam this year?"
                tree["questions"][2]["prompt"] = "What interest should we start with?"
                self.assertEqual(request(base, config, tree, method="PUT")[0], 200)
            with server(database) as base:
                self.assertEqual(request(base, first)[1], result)
                self.assertEqual(answer(base, first, "exam", "no")[1], result)
                self.assertEqual(answer(base, first, "interest", "habits")[1],
                                 {"completed": True, "question": None})
                enrollment = request(base, "/demo/admin/students/questions-student")[1]["enrollment"]
                self.assertEqual(enrollment["stage"], "onboarded")
                start_student(base, "exam-student")
                second = "/demo/app/students/exam-student/questions"
                self.assertEqual(request(base, second)[1]["question"]["prompt"], tree["questions"][0]["prompt"])
                self.assertEqual(answer(base, second, "exam", "yes")[1]["question"]["id"], "exam_goal")
                self.assertEqual(answer(base, second, "exam_goal", "plan")[1]["question"]["prompt"],
                                 tree["questions"][2]["prompt"])

    def test_admin_panel_operations(self):
        panel = "/demo/admin"
        with tempfile.TemporaryDirectory() as folder:
            with server(Path(folder) / "admin.sqlite3") as base:
                status, html = request(base, panel)
                self.assertEqual(status, 200)
                self.assertIn("No students yet.", html)
                status, html = request(base, panel + "/trial", {
                    "student_id": "admin-student", "parent_email": "parent@example.com",
                    "parent_phone": "+15551234567", "cro_email": "cro@example.com",
                }, form=True)
                self.assertEqual(status, 200)
                self.assertIn("Trial granted.", html)
                self.assertIn("Notification history", html)
                self.assertIn("Awaiting parent form", html)
                self.assertIn("Open link", html)
                _, html = request(base, panel + "/reminders", {
                    "interval_minutes": 120, "start_minute": 480, "end_minute": 1200, "max_reminders": 1,
                }, form=True)
                self.assertIn("Reminder settings saved.", html)
                request(base, panel + "/automation", {"student": "admin-student", "action": "pause"}, form=True)
                request(base, panel + "/advance", {"minutes": 120}, form=True)
                path = panel + "/students/admin-student"
                self.assertEqual(len(request(base, path)[1]["notifications"]), 3)
                request(base, panel + "/automation", {"student": "admin-student", "action": "resume"}, form=True)
                request(base, panel + "/advance", {"minutes": 1}, form=True)
                self.assertEqual(len(request(base, path)[1]["notifications"]), 6)
                request(base, panel + "/advance", {"minutes": 120}, form=True)
                self.assertIn("Parent form escalated", request(base, panel)[1])
                _, html = request(base, panel + "/automation", {
                    "student": "admin-student", "action": "resend",
                }, form=True)
                self.assertIn("Resend recorded.", html)
                self.assertEqual(len(request(base, path)[1]["notifications"]), 9)
                config = request(base, panel + "/question-tree")[1]
                config["questions"][0]["prompt"] = "Are you studying for an exam?"
                _, html = request(base, panel + "/questions", {"tree": json.dumps(config)}, form=True)
                self.assertIn("Question tree saved", html)
                self.assertEqual(request(base, panel + "/question-tree")[1], config)
