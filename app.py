import asyncio
from html import escape
import logging
import os
from contextlib import asynccontextmanager, suppress
from datetime import datetime
from urllib.parse import urlencode
from uuid import uuid4
from typing import Literal, Optional

from fastapi import FastAPI, Form, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, BeforeValidator, EmailStr, Field, StringConstraints, ValidationError, model_validator
from typing_extensions import Annotated

from admin import Admin, page
from onboarding import EventConflict
from parent_flow import FormUnavailable, LoginTooEarly, ParentFlow, StudentNotFound

from questions import Key, QuestionConflict, QuestionFlow, QuestionTree

Identifier = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
Phone = Annotated[str, StringConstraints(pattern=r"^\+[1-9][0-9]{7,14}$")]


def blank_phone_to_none(value):
    if isinstance(value, str):
        return value.strip() or None
    return value


OptionalFormPhone = Annotated[Optional[Phone], BeforeValidator(blank_phone_to_none)]


class Trigger(BaseModel):
    event_id: Identifier
    student_id: Identifier
    parent_email: EmailStr
    parent_phone: Phone
    cro_email: EmailStr


class Payment(Trigger):
    event_type: Literal["payment.succeeded"]


class ReminderSettings(BaseModel):
    interval_minutes: int = Field(ge=1, le=1440)
    start_minute: int = Field(ge=0, le=1439)
    end_minute: int = Field(ge=1, le=1440)
    max_reminders: int = Field(ge=0, le=20)

    @model_validator(mode="after")
    def daytime_window(self):
        if self.start_minute >= self.end_minute:
            raise ValueError("The quiet-hours configuration requires a same-day sending window.")
        return self


class MockDeliveryRule(BaseModel):
    channel: Literal["email", "sms"]
    recipient: Identifier
    failures: int = Field(ge=0, le=100)


class QuestionAnswer(BaseModel):
    question_id: Key
    value: Key


class AdvanceClock(BaseModel):
    minutes: int = Field(ge=1, le=31 * 1440)


def create_app(database=None):
    initial_time = os.environ.get("ALCOVIA_DEMO_START")
    onboarding = ParentFlow(
        database or os.environ.get("ALCOVIA_DB", "alcovia.sqlite3"),
        int(datetime.fromisoformat(initial_time).timestamp()) if initial_time else None,
        os.environ.get("ALCOVIA_APK_URL", "https://example.com/alcovia-demo.apk"),
    )

    questions = QuestionFlow(onboarding)
    admin = Admin(onboarding)

    async def reminders():
        while True:
            try:
                await asyncio.to_thread(onboarding.tick)
            except Exception:
                logging.getLogger(__name__).exception("Reminder processing failed")
            await asyncio.sleep(5)

    @asynccontextmanager
    async def lifespan(_app):
        onboarding.initialize()
        questions.initialize()
        worker = asyncio.create_task(reminders())
        try:
            yield
        finally:
            worker.cancel()
            with suppress(asyncio.CancelledError):
                await worker

    api = FastAPI(title="Alcovia Onboarding", lifespan=lifespan)

    def start(source, trigger):
        try:
            return onboarding.start(
                source, trigger.event_id, trigger.student_id, trigger.parent_email,
                trigger.parent_phone, trigger.cro_email,
            )
        except EventConflict as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    @api.post("/demo/webhooks/payments")
    def payment_succeeded(event: Payment):
        return start("payment", event)

    @api.post("/demo/admin/trials")
    def grant_trial(event: Trigger):
        return start("trial", event)

    @api.get("/demo/admin/students/{student_id}")
    def student(student_id: str):
        snapshot = onboarding.snapshot(student_id)
        if snapshot is None:
            raise HTTPException(status_code=404, detail="Student not found.")
        snapshot["delivery_attempts"] = onboarding.delivery.attempts(student_id)
        return snapshot

    @api.put("/demo/admin/mock-delivery")
    def mock_delivery(rule: MockDeliveryRule):
        onboarding.delivery.set_rule(rule.channel, rule.recipient, rule.failures)
        return {"configured": True}

    @api.get("/demo/admin/reminder-settings")
    def reminder_settings():
        return onboarding.settings()

    @api.put("/demo/admin/reminder-settings")
    def update_reminder_settings(settings: ReminderSettings):
        return onboarding.settings(settings.model_dump())

    @api.post("/demo/admin/clock/advance")
    def advance_clock(change: AdvanceClock):
        now = onboarding.tick(change.minutes)
        return {"now": now}

    @api.post("/demo/app/students/{student_id}/first-login")
    def first_login(student_id: str):
        try:
            return onboarding.first_login(student_id)
        except StudentNotFound as error:
            raise HTTPException(status_code=404, detail="Student not found.") from error
        except LoginTooEarly as error:
            raise HTTPException(status_code=409, detail="The parent form must be submitted first.") from error

    def admin_redirect(feedback, student=None):
        query = {"feedback": feedback}
        if student:
            query["student"] = student
        return RedirectResponse("/demo/admin?" + urlencode(query), status_code=303)

    @api.get("/demo/admin", response_class=HTMLResponse)
    def admin_panel(student: Optional[str] = None, feedback: str = ""):
        now, rows = admin.pipeline()
        details = onboarding.snapshot(student) if student else None
        if details:
            details["delivery_attempts"] = onboarding.delivery.attempts(student)
        if student and details is None:
            feedback = "Student not found."
        return HTMLResponse(page(now, rows, details, onboarding.settings(), questions.config(), feedback),
                            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})

    @api.post("/demo/admin/trial")
    def admin_trial(student_id: Annotated[str, Form()], parent_email: Annotated[str, Form()],
                    parent_phone: Annotated[str, Form()], cro_email: Annotated[str, Form()]):
        try:
            event = Trigger(event_id=uuid4().hex, student_id=student_id, parent_email=parent_email,
                            parent_phone=parent_phone, cro_email=cro_email)
        except ValidationError:
            return admin_redirect("Enter a student ID, valid email addresses, and a mobile number with country code.")
        result = start("trial", event)
        return admin_redirect("Trial granted." if result["created"] else "This student is already enrolled.",
                              event.student_id)

    @api.post("/demo/admin/reminders")
    def admin_reminders(interval_minutes: Annotated[int, Form()], start_minute: Annotated[int, Form()],
                        end_minute: Annotated[int, Form()], max_reminders: Annotated[int, Form()]):
        try:
            settings = ReminderSettings(interval_minutes=interval_minutes, start_minute=start_minute,
                                        end_minute=end_minute, max_reminders=max_reminders)
        except ValidationError:
            return admin_redirect("Check the reminder interval, sending window, and reminder limit.")
        onboarding.settings(settings.model_dump())
        return admin_redirect("Reminder settings saved.")

    @api.post("/demo/admin/questions")
    def admin_questions(tree: Annotated[str, Form()]):
        try:
            parsed = QuestionTree.model_validate_json(tree)
        except ValidationError as error:
            return admin_redirect(f"Question tree could not be saved. {error.errors()[0]['msg']}")
        questions.config(parsed)
        return admin_redirect("Question tree saved for new sessions.")

    @api.post("/demo/admin/advance")
    def admin_advance(minutes: Annotated[int, Form(ge=1, le=31 * 1440)]):
        onboarding.tick(minutes)
        return admin_redirect("Demo clock advanced.")

    @api.post("/demo/admin/automation")
    def admin_automation(student: Annotated[str, Form()], action: Annotated[Literal["pause", "resume", "resend"], Form()]):
        if action == "resend":
            message = "Resend recorded." if admin.resend(student) else "No active link is available to resend."
        elif admin.pause(student, action == "pause"):
            message = "Automation paused." if action == "pause" else "Automation resumed."
        else:
            message = "Student not found."
        return admin_redirect(message, student)

    @api.get("/demo/admin/question-tree")
    def question_tree():
        return questions.config()

    @api.put("/demo/admin/question-tree")
    def update_question_tree(tree: QuestionTree):
        return questions.config(tree)

    def question_progress(student_id, answer=None):
        try:
            result = questions.progress(student_id, answer)
        except QuestionConflict as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        if result is None:
            raise HTTPException(status_code=404, detail="Student not found.")
        return result

    @api.get("/demo/app/students/{student_id}/questions")
    def current_question(student_id: str):
        return question_progress(student_id)

    @api.post("/demo/app/students/{student_id}/questions")
    def answer_question(student_id: str, answer: QuestionAnswer):
        return question_progress(student_id, (answer.question_id, answer.value))

    def render_question(result):
        question = result["question"]
        if question is None:
            body = "<h1>Onboarding complete</h1>"
        else:
            options = "".join(
                f'<p><label><input type="radio" name="value" required value="{escape(option["value"])}">'
                f'{escape(option["label"])}</label></p>' for option in question["options"]
            )
            body = (
                f'<h1>{escape(question["prompt"])}</h1><form method="post">'
                f'<input type="hidden" name="question_id" value="{escape(question["id"])}">'
                f'{options}<button type="submit">Continue</button></form>'
            )
        return HTMLResponse(
            '<!doctype html><html lang="en"><meta charset="utf-8"><title>Alcovia onboarding</title>'
            f"<main>{body}</main></html>", headers={"Cache-Control": "no-store"}
        )

    @api.get("/demo/app/students/{student_id}/onboarding", response_class=HTMLResponse)
    def open_questions(student_id: str):
        return render_question(question_progress(student_id))

    @api.post("/demo/app/students/{student_id}/onboarding", response_class=HTMLResponse)
    def submit_question(student_id: str, question_id: Annotated[Key, Form()], value: Annotated[Key, Form()]):
        return render_question(question_progress(student_id, (question_id, value)))

    def render_form(token, data=None):
        try:
            result = onboarding.parent_form(token, data)
        except FormUnavailable:
            return HTMLResponse("This onboarding link is invalid or has expired.", status_code=404,
                                headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
        body = "<p>Thanks. Your onboarding form has been submitted.</p>"
        if not result["submitted"]:
            body = """
                <h1>Parent onboarding</h1>
                <form method="post">
                  <label>Student name <input name="student_name" required maxlength="128"></label>
                  <label>Student mobile (optional, include country code)
                    <input name="student_phone" type="tel" placeholder="+919876543210">
                  </label>
                  <button type="submit">Submit</button>
                </form>
            """
        return HTMLResponse(
            '<!doctype html><html lang="en"><meta charset="utf-8"><title>Alcovia onboarding</title>'
            f"<main>{body}</main></html>",
            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
        )

    @api.get("/parent/{token}", response_class=HTMLResponse)
    def open_parent_form(token: str):
        return render_form(token)

    @api.post("/parent/{token}", response_class=HTMLResponse)
    def submit_parent_form(
        token: str, student_name: Annotated[Identifier, Form()],
        student_phone: Annotated[OptionalFormPhone, Form()] = None,
    ):
        return render_form(token, {"student_name": student_name, "student_phone": student_phone})

    return api


app = create_app()
