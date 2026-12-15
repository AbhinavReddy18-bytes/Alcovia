import sqlite3
from contextlib import closing

SCHEMA = """
CREATE TABLE IF NOT EXISTS enrollments (
    student_id TEXT PRIMARY KEY,
    stage TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS trigger_events (
    source TEXT NOT NULL,
    event_id TEXT NOT NULL,
    student_id TEXT NOT NULL REFERENCES enrollments(student_id),
    PRIMARY KEY (source, event_id)
);
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY,
    student_id TEXT NOT NULL REFERENCES enrollments(student_id),
    recipient_role TEXT NOT NULL,
    channel TEXT NOT NULL,
    recipient TEXT NOT NULL,
    template TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'mock_queued',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (student_id, recipient_role, channel, template)
);
"""


class EventConflict(Exception):
    pass


class Onboarding:
    def __init__(self, database):
        self.database = database

    def connect(self):
        connection = sqlite3.connect(self.database, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def initialize(self):
        with closing(self.connect()) as connection:
            connection.executescript(SCHEMA)

    def start(self, source, event_id, student_id, parent_email, parent_phone, cro_email):
        with closing(self.connect()) as connection, connection:
            # Serialize competing triggers before checking either idempotency key.
            connection.execute("BEGIN IMMEDIATE")
            prior = connection.execute(
                "SELECT student_id FROM trigger_events WHERE source = ? AND event_id = ?",
                (source, event_id),
            ).fetchone()
            if prior is not None and prior["student_id"] != student_id:
                raise EventConflict("This event ID was already used for another student.")

            created = connection.execute(
                "INSERT INTO enrollments (student_id, stage) VALUES (?, 'awaiting_parent_form') "
                "ON CONFLICT(student_id) DO NOTHING",
                (student_id,),
            ).rowcount == 1
            if prior is None:
                connection.execute(
                    "INSERT INTO trigger_events (source, event_id, student_id) VALUES (?, ?, ?)",
                    (source, event_id, student_id),
                )
            if created:
                connection.executemany(
                    "INSERT INTO outbox (student_id, recipient_role, channel, recipient, template) "
                    "VALUES (?, ?, ?, ?, ?)",
                    [
                        (student_id, "parent", "email", parent_email, "parent_onboarding"),
                        (student_id, "parent", "sms", parent_phone, "parent_onboarding"),
                        (student_id, "cro", "email", cro_email, "cro_new_onboarding"),
                    ],
                )
                self.on_enrollment(connection, student_id)
            return {"student_id": student_id, "created": created}

    def on_enrollment(self, connection, student_id):
        pass

    def snapshot(self, student_id):
        with closing(self.connect()) as connection, connection:
            connection.execute("BEGIN")
            enrollment = connection.execute(
                "SELECT * FROM enrollments WHERE student_id = ?", (student_id,)
            ).fetchone()
            if enrollment is None:
                return None
            notifications = connection.execute(
                "SELECT o.*, m.link FROM outbox o LEFT JOIN message_links m ON m.message_id = o.id "
                "WHERE o.student_id = ? ORDER BY o.id", (student_id,)
            )
            return {
                "enrollment": dict(enrollment),
                "notifications": [dict(row) for row in notifications],
            }
