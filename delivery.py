from contextlib import closing

SCHEMA = """
CREATE TABLE IF NOT EXISTS mock_delivery_rules (
    channel TEXT NOT NULL,
    recipient TEXT NOT NULL,
    failures_left INTEGER NOT NULL,
    after_message_id INTEGER NOT NULL,
    PRIMARY KEY (channel, recipient)
);
CREATE TABLE IF NOT EXISTS delivery_attempts (
    id INTEGER PRIMARY KEY,
    message_id INTEGER NOT NULL REFERENCES outbox(id),
    attempted_at INTEGER NOT NULL,
    outcome TEXT NOT NULL,
    detail TEXT
);
CREATE INDEX IF NOT EXISTS attempts_by_message ON delivery_attempts(message_id);
CREATE TABLE IF NOT EXISTS delivery_retries (
    message_id INTEGER PRIMARY KEY REFERENCES outbox(id),
    due_at INTEGER NOT NULL
);
"""


class MockDelivery:
    def __init__(self, flow):
        self.flow = flow

    def set_rule(self, channel, recipient, failures):
        with closing(self.flow.connect()) as connection, connection:
            connection.execute(
                "INSERT INTO mock_delivery_rules VALUES (?, ?, ?, (SELECT COALESCE(MAX(id), 0) FROM outbox)) "
                "ON CONFLICT(channel, recipient) DO UPDATE SET failures_left = excluded.failures_left, "
                "after_message_id = excluded.after_message_id",
                (channel, recipient, failures),
            )

    def attempts(self, student_id):
        with closing(self.flow.connect()) as connection:
            return [dict(row) for row in connection.execute(
                "SELECT a.* FROM delivery_attempts a JOIN outbox o ON a.message_id = o.id "
                "WHERE o.student_id = ? ORDER BY a.id", (student_id,),
            )]

    def process(self, connection, now):
        rows = connection.execute(
            "SELECT o.*, m.link, r.failures_left, "
            "(SELECT COUNT(*) FROM delivery_attempts a WHERE a.message_id = o.id) AS attempts "
            "FROM outbox o LEFT JOIN message_links m ON m.message_id = o.id "
            "LEFT JOIN mock_delivery_rules r ON r.channel = o.channel AND r.recipient = o.recipient "
            "LEFT JOIN delivery_retries d ON d.message_id = o.id "
            "WHERE ((o.status = 'mock_queued' AND r.failures_left IS NOT NULL AND o.id > r.after_message_id) "
            "OR (o.status = 'retry_scheduled' AND d.due_at <= ?)) "
            "AND o.student_id NOT IN (SELECT student_id FROM paused_students) ORDER BY o.id", (now,),
        ).fetchall()
        for row in rows:
            self.attempt(connection, now, row)

    def attempt(self, connection, now, row):
        message_id = row["id"]
        rule = connection.execute(
            "SELECT failures_left FROM mock_delivery_rules WHERE channel = ? AND recipient = ?",
            (row["channel"], row["recipient"]),
        ).fetchone()
        remaining = rule["failures_left"] if rule else 0
        connection.execute("DELETE FROM delivery_retries WHERE message_id = ?", (message_id,))
        if remaining == 0:
            outcome, detail, status = "delivered", None, "mock_delivered"
        else:
            outcome, detail = "failed", "Simulated transient provider error"
            connection.execute(
                "UPDATE mock_delivery_rules SET failures_left = failures_left - 1 "
                "WHERE channel = ? AND recipient = ?", (row["channel"], row["recipient"]),
            )
            retry_delays = (300, 900)
            if row["attempts"] < len(retry_delays):
                status = "retry_scheduled"
                connection.execute(
                    "INSERT INTO delivery_retries VALUES (?, ?)",
                    (message_id, now + retry_delays[row["attempts"]]),
                )
            else:
                status = "mock_failed"
                self.fallback(connection, row)
        connection.execute(
            "INSERT INTO delivery_attempts (message_id, attempted_at, outcome, detail) VALUES (?, ?, ?, ?)",
            (message_id, now, outcome, detail),
        )
        connection.execute("UPDATE outbox SET status = ? WHERE id = ?", (status, message_id))

    def fallback(self, connection, row):
        if row["recipient_role"] != "parent" or row["channel"] != "sms":
            return
        # A companion email for the same event already covers the parent.
        existing = connection.execute(
            "SELECT 1 FROM outbox WHERE student_id = ? AND recipient_role = 'parent' "
            "AND channel = 'email' AND template = ?", (row["student_id"], row["template"]),
        ).fetchone()
        if existing:
            return
        email = connection.execute(
            "SELECT recipient FROM outbox WHERE student_id = ? AND channel = 'email' "
            "AND template = 'parent_onboarding'", (row["student_id"],),
        ).fetchone()
        if email:
            self.flow.message(connection, row["student_id"], "parent", "email", email["recipient"],
                              row["template"], row["link"])

    def cancel_retries(self, connection, student_id, templates):
        for template in templates:
            connection.execute(
                "DELETE FROM delivery_retries WHERE message_id IN (SELECT id FROM outbox "
                "WHERE student_id = ? AND template LIKE ?)", (student_id, template),
            )
            connection.execute(
                "UPDATE outbox SET status = 'cancelled' WHERE student_id = ? "
                "AND template LIKE ? AND status = 'retry_scheduled'", (student_id, template),
            )
