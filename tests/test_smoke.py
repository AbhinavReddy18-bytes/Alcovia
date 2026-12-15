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


@contextmanager
def server(database):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    base_url = f"http://127.0.0.1:{port}"
    environment = dict(os.environ, ALCOVIA_DB=str(database))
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


def request(base_url, path, payload=None):
    data = None if payload is None else json.dumps(payload).encode()
    http_request = Request(base_url + path, data, {"Content-Type": "application/json"})
    try:
        with urlopen(http_request, timeout=2) as response:
            return response.status, json.load(response)
    except HTTPError as error:
        with error:
            return error.code, json.load(error)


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
