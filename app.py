import os
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, EmailStr, StringConstraints
from typing_extensions import Annotated

from onboarding import EventConflict, Onboarding

Identifier = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
Phone = Annotated[str, StringConstraints(pattern=r"^\+[1-9][0-9]{7,14}$")]


class Trigger(BaseModel):
    event_id: Identifier
    student_id: Identifier
    parent_email: EmailStr
    parent_phone: Phone
    cro_email: EmailStr


class Payment(Trigger):
    event_type: Literal["payment.succeeded"]


def create_app(database=None):
    onboarding = Onboarding(database or os.environ.get("ALCOVIA_DB", "alcovia.sqlite3"))

    @asynccontextmanager
    async def lifespan(_app):
        onboarding.initialize()
        yield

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
        return snapshot

    return api


app = create_app()
