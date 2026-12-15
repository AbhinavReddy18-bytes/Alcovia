import hashlib
import secrets
from contextlib import closing

from delivery import MockDelivery, SCHEMA as DELIVERY_SCHEMA
from onboarding import Onboarding
from reminders import eligible_time, utc_now

SCHEMA = """
CREATE TABLE IF NOT EXISTS reminder_config (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    interval_minutes INTEGER NOT NULL DEFAULT 240,
    start_minute INTEGER NOT NULL DEFAULT 480,
    end_minute INTEGER NOT NULL DEFAULT 1200,
    max_reminders INTEGER NOT NULL DEFAULT 3
);
INSERT OR IGNORE INTO reminder_config (id) VALUES (1);
CREATE TABLE IF NOT EXISTS demo_clock (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    current_time INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS parent_forms (
    student_id TEXT PRIMARY KEY REFERENCES enrollments(student_id),
    token_hash TEXT UNIQUE NOT NULL,
    expires_at INTEGER NOT NULL,
    last_contact INTEGER NOT NULL,
    reminders_sent INTEGER NOT NULL DEFAULT 0,
    submitted_at INTEGER,
    student_name TEXT,
    student_phone TEXT,
    escalated_at INTEGER
);
CREATE TABLE IF NOT EXISTS install_followups (
    student_id TEXT PRIMARY KEY REFERENCES enrollments(student_id),
    last_contact INTEGER NOT NULL,
    reminders_sent INTEGER NOT NULL DEFAULT 0,
    first_login_at INTEGER,
    escalated_at INTEGER
);
CREATE TABLE IF NOT EXISTS message_links (
    message_id INTEGER PRIMARY KEY REFERENCES outbox(id),
    link TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS paused_students (
    student_id TEXT PRIMARY KEY REFERENCES enrollments(student_id)
);
CREATE TABLE IF NOT EXISTS stage_times (
    student_id TEXT PRIMARY KEY REFERENCES enrollments(student_id),
    entered_at INTEGER NOT NULL
);
CREATE TRIGGER IF NOT EXISTS record_stage_change AFTER UPDATE OF stage ON enrollments
WHEN OLD.stage <> NEW.stage
BEGIN
    INSERT INTO stage_times VALUES (
        NEW.student_id,
        COALESCE((SELECT demo_clock.current_time FROM demo_clock), unixepoch('now'))
    ) ON CONFLICT(student_id) DO UPDATE SET entered_at = excluded.entered_at;
END;
CREATE TABLE IF NOT EXISTS scheduled_messages (
    message_id INTEGER PRIMARY KEY REFERENCES outbox(id),
    due_at INTEGER NOT NULL
);
"""


class StudentNotFound(Exception):
    pass


class LoginTooEarly(Exception):
    pass


class FormUnavailable(Exception):
    pass


class ParentFlow(Onboarding):
    def __init__(self, database, initial_time=None, apk_url="https://example.com/alcovia-demo.apk"):
        super().__init__(database)
        self.initial_time = initial_time
        self.apk_url = apk_url
        self.delivery = MockDelivery(self)

    def initialize(self):
        super().initialize()
        with closing(self.connect()) as connection, connection:
            connection.executescript(SCHEMA + DELIVERY_SCHEMA)
            connection.execute("BEGIN IMMEDIATE")
            if self.initial_time is not None:
                connection.execute(
                    "INSERT OR IGNORE INTO demo_clock VALUES (1, ?)", (self.initial_time,)
                )
            waiting = connection.execute(
                "SELECT student_id FROM enrollments WHERE stage = 'awaiting_parent_form' "
                "AND student_id NOT IN (SELECT student_id FROM parent_forms)"
            ).fetchall()
            for row in waiting:
                self.on_enrollment(connection, row["student_id"])
            connection.execute(
                "INSERT OR IGNORE INTO install_followups (student_id, last_contact) "
                "SELECT e.student_id, ? FROM enrollments e WHERE e.stage = 'awaiting_first_login'",
                (self.now(connection),),
            )

    def now(self, connection):
        demo = connection.execute("SELECT demo_clock.current_time FROM demo_clock").fetchone()
        return demo["current_time"] if demo else utc_now()

    def config(self, connection):
        return dict(connection.execute(
            "SELECT interval_minutes, start_minute, end_minute, max_reminders FROM reminder_config"
        ).fetchone())

    def settings(self, settings=None):
        with closing(self.connect()) as connection, connection:
            if settings is not None:
                connection.execute(
                    "UPDATE reminder_config SET interval_minutes = :interval_minutes, "
                    "start_minute = :start_minute, end_minute = :end_minute, "
                    "max_reminders = :max_reminders WHERE id = 1", settings,
                )
            return self.config(connection)

    def message(self, connection, student, role, channel, recipient, template, link=None, due=None):
        row = connection.execute(
            "INSERT INTO outbox (student_id, recipient_role, channel, recipient, template, status) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (student, role, channel, recipient, template, "scheduled" if due is not None else "mock_queued"),
        )
        if link:
            connection.execute("INSERT INTO message_links VALUES (?, ?)", (row.lastrowid, link))
        if due is not None:
            connection.execute("INSERT INTO scheduled_messages VALUES (?, ?)", (row.lastrowid, due))

    def on_enrollment(self, connection, student_id):
        now = self.now(connection)
        config = self.config(connection)
        connection.execute("INSERT OR IGNORE INTO stage_times VALUES (?, ?)", (student_id, now))
        delivery = eligible_time(now, config["start_minute"], config["end_minute"])
        token = secrets.token_urlsafe(32)
        connection.execute(
            "INSERT INTO parent_forms (student_id, token_hash, expires_at, last_contact) VALUES (?, ?, ?, ?)",
            (student_id, hashlib.sha256(token.encode()).hexdigest(), delivery + 7 * 86400, delivery),
        )
        connection.execute(
            "INSERT INTO message_links SELECT id, ? FROM outbox WHERE student_id = ? "
            "AND template = 'parent_onboarding'", (f"/parent/{token}", student_id),
        )
        if delivery > now:
            connection.execute(
                "INSERT INTO scheduled_messages SELECT id, ? FROM outbox WHERE student_id = ?", (delivery, student_id)
            )
            connection.execute(
                "UPDATE parent_forms SET last_contact = ? WHERE student_id IN ("
                "SELECT o.student_id FROM outbox o JOIN scheduled_messages s ON s.message_id = o.id "
                "WHERE o.template = 'parent_onboarding' AND o.status = 'scheduled' AND s.due_at <= ? AND o.student_id NOT IN (SELECT student_id FROM paused_students))",
                (now, now),
            )
            connection.execute(
                "UPDATE outbox SET status = 'scheduled' WHERE student_id = ?", (student_id,)
            )

    def contacts(self, connection, student_id):
        return connection.execute(
            "SELECT o.*, m.link FROM outbox o LEFT JOIN message_links m ON m.message_id = o.id "
            "WHERE o.student_id = ? AND o.template IN ('parent_onboarding', 'cro_new_onboarding')",
            (student_id,),
        ).fetchall()

    def tick(self, advance_minutes=0):
        with closing(self.connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            now = self.now(connection) + advance_minutes * 60
            if advance_minutes:
                connection.execute(
                    "INSERT INTO demo_clock VALUES (1, ?) ON CONFLICT(id) "
                    "DO UPDATE SET current_time = excluded.current_time", (now,),
                )
            config = self.config(connection)
            if eligible_time(now, config["start_minute"], config["end_minute"]) != now:
                return now
            connection.execute(
                "UPDATE parent_forms SET last_contact = ? WHERE student_id IN ("
                "SELECT o.student_id FROM outbox o JOIN scheduled_messages s ON s.message_id = o.id "
                "WHERE o.template = 'parent_onboarding' AND o.status = 'scheduled' AND s.due_at <= ? AND o.student_id NOT IN (SELECT student_id FROM paused_students))",
                (now, now),
            )
            connection.execute(
                "UPDATE install_followups SET last_contact = ? WHERE first_login_at IS NULL AND student_id IN ("
                "SELECT o.student_id FROM outbox o JOIN scheduled_messages s ON s.message_id = o.id "
                "WHERE o.template = 'app_download' AND o.status = 'scheduled' AND s.due_at <= ? AND o.student_id NOT IN (SELECT student_id FROM paused_students))",
                (now, now),
            )
            connection.execute(
                "UPDATE outbox SET status = 'mock_queued' WHERE status = 'scheduled' "
                "AND student_id NOT IN (SELECT student_id FROM paused_students) AND id IN "
                "(SELECT message_id FROM scheduled_messages WHERE due_at <= ?)", (now,),
            )
            pending = connection.execute(
                "SELECT * FROM parent_forms WHERE submitted_at IS NULL AND escalated_at IS NULL "
                "AND student_id NOT IN (SELECT student_id FROM paused_students) "
                "AND (last_contact + ? <= ? OR expires_at <= ?)",
                (config["interval_minutes"] * 60, now, now),
            ).fetchall()
            for form in pending:
                student_id = form["student_id"]
                number = form["reminders_sent"] + 1
                escalate = number > config["max_reminders"] or now >= form["expires_at"]
                for contact in self.contacts(connection, student_id):
                    if escalate and contact["recipient_role"] != "cro":
                        continue
                    self.message(
                        connection, student_id, contact["recipient_role"], contact["channel"], contact["recipient"],
                        "parent_form_escalation" if escalate else f"parent_form_reminder_{number}",
                        None if escalate else contact["link"],
                    )
                if escalate:
                    connection.execute("UPDATE parent_forms SET escalated_at = ? WHERE student_id = ?", (now, student_id))
                else:
                    connection.execute(
                        "UPDATE parent_forms SET last_contact = ?, reminders_sent = ? WHERE student_id = ?",
                        (now, number, student_id),
                    )
            self.send_install_followups(connection, now, config)
            self.delivery.process(connection, now)
            return now

    def send_install_followups(self, connection, now, config):
        pending = connection.execute(
            "SELECT f.* FROM install_followups f WHERE first_login_at IS NULL AND escalated_at IS NULL "
            "AND f.student_id NOT IN (SELECT student_id FROM paused_students) "
            "AND last_contact + ? <= ? AND NOT EXISTS (SELECT 1 FROM outbox o "
            "WHERE o.student_id = f.student_id AND o.template = 'app_download' AND o.status = 'scheduled')",
            (config["interval_minutes"] * 60, now),
        ).fetchall()
        for followup in pending:
            student_id = followup["student_id"]
            number = followup["reminders_sent"] + 1
            contacts = self.contacts(connection, student_id)
            cro = next(contact for contact in contacts if contact["recipient_role"] == "cro")
            if number > config["max_reminders"]:
                self.message(connection, student_id, "cro", cro["channel"], cro["recipient"], "install_escalation")
                connection.execute(
                    "UPDATE install_followups SET escalated_at = ? WHERE student_id = ?", (now, student_id)
                )
                continue
            template = f"install_reminder_{number}"
            self.message(connection, student_id, "cro", cro["channel"], cro["recipient"], template)
            downloads = connection.execute(
                "SELECT o.*, m.link FROM outbox o JOIN message_links m ON m.message_id = o.id "
                "WHERE o.student_id = ? AND o.template = 'app_download'", (student_id,),
            ).fetchall()
            for recipient in downloads:
                self.message(connection, student_id, recipient["recipient_role"], recipient["channel"],
                             recipient["recipient"], template, recipient["link"])
            connection.execute(
                "UPDATE install_followups SET last_contact = ?, reminders_sent = ? WHERE student_id = ?",
                (now, number, student_id),
            )

    def first_login(self, student_id):
        with closing(self.connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            enrollment = connection.execute(
                "SELECT stage FROM enrollments WHERE student_id = ?", (student_id,)
            ).fetchone()
            if enrollment is None:
                raise StudentNotFound
            followup = connection.execute(
                "SELECT first_login_at FROM install_followups WHERE student_id = ?", (student_id,)
            ).fetchone()
            if followup is None:
                raise LoginTooEarly
            first_login_at = followup["first_login_at"]
            if first_login_at is not None:
                return {"recorded": False, "first_login_at": first_login_at}
            now = self.now(connection)
            connection.execute(
                "UPDATE install_followups SET first_login_at = ? WHERE student_id = ?", (now, student_id)
            )
            connection.execute(
                "UPDATE enrollments SET stage = 'awaiting_in_app_onboarding' WHERE student_id = ?", (student_id,)
            )
            connection.execute(
                "UPDATE outbox SET status = 'cancelled' WHERE student_id = ? "
                "AND template LIKE 'app_download%' AND status = 'scheduled'", (student_id,),
            )
            self.delivery.cancel_retries(connection, student_id, ("app_download%", "install_reminder%"))
            return {"recorded": True, "first_login_at": now}

    def parent_form(self, token, data=None):
        with closing(self.connect()) as connection, connection:
            if data is not None:
                connection.execute("BEGIN IMMEDIATE")
            now = self.now(connection)
            form = connection.execute(
                "SELECT * FROM parent_forms WHERE token_hash = ?",
                (hashlib.sha256(token.encode()).hexdigest(),),
            ).fetchone()
            if form is None or now >= form["expires_at"]:
                raise FormUnavailable
            if form["submitted_at"] is not None:
                return {"submitted": True}
            if data is None:
                return {"submitted": False}
            student_id = form["student_id"]
            connection.execute(
                "UPDATE parent_forms SET submitted_at = ?, student_name = ?, student_phone = ? WHERE student_id = ?",
                (now, data["student_name"], data["student_phone"], student_id),
            )
            connection.execute("UPDATE enrollments SET stage = 'awaiting_first_login' WHERE student_id = ?", (student_id,))
            connection.execute(
                "UPDATE outbox SET status = 'cancelled' WHERE student_id = ? "
                "AND template LIKE 'parent_onboarding%' AND status = 'scheduled'", (student_id,),
            )
            self.delivery.cancel_retries(connection, student_id, ("parent_onboarding%", "parent_form_reminder%"))
            parent = next(row["recipient"] for row in self.contacts(connection, student_id) if row["channel"] == "sms")
            config = self.config(connection)
            delivery = eligible_time(now, config["start_minute"], config["end_minute"])
            paused = connection.execute("SELECT 1 FROM paused_students WHERE student_id = ?", (student_id,)).fetchone()
            connection.execute(
                "INSERT INTO install_followups (student_id, last_contact) VALUES (?, ?)", (student_id, delivery)
            )
            for role, phone in (("parent", parent), ("student", data["student_phone"])):
                if phone:
                    self.message(connection, student_id, role, "sms", phone, "app_download",
                                 self.apk_url, delivery if delivery > now or paused else None)
            return {"submitted": True}
