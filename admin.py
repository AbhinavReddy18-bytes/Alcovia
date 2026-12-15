import json
from contextlib import closing
from datetime import datetime
from html import escape
from urllib.parse import urlencode

from reminders import IST, eligible_time

STAGES = {
    "awaiting_parent_form": "Awaiting parent form",
    "awaiting_first_login": "Awaiting first login",
    "awaiting_in_app_onboarding": "Awaiting in-app onboarding",
    "onboarded": "Onboarded",
}


class Admin:
    def __init__(self, flow):
        self.flow = flow

    def pipeline(self):
        with closing(self.flow.connect()) as connection:
            now = self.flow.now(connection)
            rows = connection.execute(
                "SELECT e.student_id, e.stage, COALESCE(t.entered_at, unixepoch(e.created_at)) AS entered_at, "
                "p.student_id IS NOT NULL AS paused, "
                "CASE WHEN f.submitted_at IS NULL AND f.escalated_at IS NOT NULL THEN 'Parent form escalated' "
                "WHEN i.first_login_at IS NULL AND i.escalated_at IS NOT NULL THEN 'First login escalated' "
                "WHEN EXISTS (SELECT 1 FROM outbox o WHERE o.student_id = e.student_id "
                "AND o.status = 'mock_failed') THEN 'Notification delivery failed' END AS attention "
                "FROM enrollments e LEFT JOIN stage_times t USING(student_id) "
                "LEFT JOIN paused_students p USING(student_id) LEFT JOIN parent_forms f USING(student_id) "
                "LEFT JOIN install_followups i USING(student_id) ORDER BY e.created_at DESC, e.student_id"
            )
            return now, [dict(row) for row in rows]

    def pause(self, student_id, paused):
        with closing(self.flow.connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute("SELECT 1 FROM enrollments WHERE student_id = ?", (student_id,)).fetchone() is None:
                return False
            if paused:
                connection.execute("INSERT OR IGNORE INTO paused_students VALUES (?)", (student_id,))
            else:
                connection.execute("DELETE FROM paused_students WHERE student_id = ?", (student_id,))
            return True

    def resend(self, student_id):
        with closing(self.flow.connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT stage FROM enrollments WHERE student_id = ?", (student_id,)).fetchone()
            if row is None or row["stage"] not in ("awaiting_parent_form", "awaiting_first_login"):
                return False
            now = self.flow.now(connection)
            if row["stage"] == "awaiting_parent_form":
                form = connection.execute("SELECT expires_at FROM parent_forms WHERE student_id = ?", (student_id,)).fetchone()
                if form is None or now >= form["expires_at"]:
                    return False
                template = "parent_onboarding"
            else:
                template = "app_download"
            entries = connection.execute(
                "SELECT o.*, m.link FROM outbox o LEFT JOIN message_links m ON m.message_id = o.id "
                "WHERE o.student_id = ? AND o.template = ?", (student_id, template),
            ).fetchall()
            if not entries:
                return False
            config = self.flow.config(connection)
            due = eligible_time(now, config["start_minute"], config["end_minute"])
            # Manual overrides have their own history and do not reset reminder counts.
            sequence = connection.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM outbox").fetchone()[0]
            for entry in entries:
                self.flow.message(
                    connection, student_id, entry["recipient_role"], entry["channel"], entry["recipient"],
                    f"{template}_resend_{sequence}", entry["link"], due if due > now else None,
                )
            return True


def student_url(student_id):
    return "/demo/admin?" + urlencode({"student": student_id})


def page(now, rows, details, settings, tree, feedback):
    def time_label(timestamp):
        return datetime.fromtimestamp(timestamp, IST).strftime("%d %b %Y, %I:%M %p IST")

    pipeline = []
    attention = []
    for row in rows:
        label = escape(row["student_id"])
        link = f'<a href="{escape(student_url(row["student_id"]))}">{label}</a>'
        seconds = max(0, now - row["entered_at"])
        hours, minutes = divmod(seconds // 60, 60)
        state = "Paused" if row["paused"] else "Running"
        pipeline.append(f'<tr><td>{link}</td><td>{STAGES[row["stage"]]}</td><td>{hours}h {minutes}m</td><td>{state}</td></tr>')
        if row["attention"]:
            attention.append(f'<li>{link} · {escape(row["attention"])}</li>')

    history = ""
    if details:
        student = details["enrollment"]["student_id"]
        identifier = f'<input type="hidden" name="student" value="{escape(student)}">'
        attempts = {}
        for attempt in details.get("delivery_attempts", []):
            attempts.setdefault(attempt["message_id"], []).append(attempt)
        notifications = []
        for item in details["notifications"]:
            link = item["link"]
            target = ""
            if link and (link.startswith("/parent/") or link.startswith("https://")):
                target = f'<a href="{escape(link)}">Open link</a>'
            status = item["status"].replace("_", " ").title()
            trail = "".join(
                f'<li>{time_label(attempt["attempted_at"])} · {escape(attempt["outcome"])}'
                f'{": " + escape(attempt["detail"]) if attempt["detail"] else ""}</li>'
                for attempt in attempts.get(item["id"], [])
            )
            if trail:
                status = f"{escape(status)}<ul>{trail}</ul>"
            else:
                status = escape(status)
            template = item["template"].replace("_", " ").title()
            notifications.append(
                f'<tr><td>{escape(template)}</td><td>{escape(item["recipient_role"])} · {escape(item["channel"])}</td>'
                f'<td>{escape(item["recipient"])}</td><td>{status}</td>'
                f'<td>{escape(item["created_at"])} UTC</td><td>{target}</td></tr>'
            )
        selected = next((row for row in rows if row["student_id"] == student), None)
        pause = "resume" if selected and selected["paused"] else "pause"
        actions = f'<button name="action" value="{pause}">{pause.title()} automation</button>'
        if details["enrollment"]["stage"] in ("awaiting_parent_form", "awaiting_first_login"):
            actions += '<button name="action" value="resend">Resend current link</button>'
        history = f'''
          <section id="history"><h2>Notification history · {escape(student)}</h2>
          <form method="post" action="/demo/admin/automation" class="inline">{identifier}{actions}</form>
          <div class="scroll"><table><thead><tr><th>Message</th><th>Channel</th><th>Recipient</th><th>Status</th>
          <th>Created</th><th>Link</th></tr></thead><tbody>{"".join(notifications)}</tbody></table></div></section>
        '''

    def clock_field(label, key):
        value = settings[key]
        options = 'min="0" max="1439"' if key == "start_minute" else 'min="1" max="1440"'
        return f'<label>{label}<input name="{key}" type="number" required {options} value="{value}"></label>'

    status = f'<p role="status" class="feedback">{escape(feedback)}</p>' if feedback else ""
    return f'''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Alcovia Admin</title><style>
:root {{font-family:system-ui,sans-serif;color:#192d29;background:#f4f6f1}}
* {{box-sizing:border-box}} body {{margin:0}} header {{background:#183d34;color:white;padding:1rem max(1rem,calc((100vw - 1120px)/2));}}
main {{max-width:1152px;margin:auto;padding:1rem}} h1,h2 {{margin:.2rem 0 .8rem}} h2 {{font-size:1.2rem}}
header p {{margin:.2rem 0}} section {{border:1px solid #dce4db;border-radius:12px;background:white;padding:1rem;margin-bottom:1rem}}
.grid {{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,320px),1fr));gap:1rem}}
table {{width:100%;border-collapse:collapse;text-align:left}} th,td {{padding:.65rem;border-bottom:1px solid #edf0eb}}
th {{font-size:.85rem;background:#f0f5ef}} .scroll {{overflow:auto}} a {{color:#195647}}
label {{display:grid;gap:.25rem;margin-bottom:.65rem}} input,textarea,button {{font:inherit;padding:.5rem;border-radius:.4rem;border:1px solid #aebfb1}}
button {{background:#1d5647;color:white;cursor:pointer}} .inline {{display:flex;flex-wrap:wrap;gap:.5rem;margin-bottom:.7rem}}
textarea {{width:100%;min-height:12rem;font-family:monospace}} .feedback {{background:#e3efe5;padding:.7rem}}
</style></head><body><header><h1>Alcovia Admin</h1><p>{time_label(now)}</p></header><main>
{status}
<section><h2>Student pipeline</h2><div class="scroll"><table><thead><tr><th>Student</th><th>Stage</th><th>Time in stage</th>
<th>Automation</th></tr></thead><tbody>{"".join(pipeline) or '<tr><td colspan="4">No students yet.</td></tr>'}</tbody></table></div></section>
{history}
<section><h2>Needs attention</h2><ul>{"".join(attention) or '<li>No escalations.</li>'}</ul></section>
<div class="grid"><section><h2>Grant trial</h2><form method="post" action="/demo/admin/trial">
<label>Student ID<input name="student_id" required maxlength="128"></label>
<label>Parent email<input type="email" name="parent_email" required></label>
<label>Parent mobile<input type="tel" name="parent_phone" placeholder="+919876543210" required></label>
<label>CRO email<input type="email" name="cro_email" required></label><button>Grant trial</button></form></section>
<section><h2>Reminder settings</h2><form method="post" action="/demo/admin/reminders">
<label>Interval (minutes)<input name="interval_minutes" type="number" min="1" max="1440" required value="{settings["interval_minutes"]}"></label>
{clock_field("Send from (minutes after midnight IST)", "start_minute")}
{clock_field("Send until (minutes after midnight IST)", "end_minute")}
<label>Reminders before escalation<input name="max_reminders" type="number" min="0" max="20" required value="{settings["max_reminders"]}"></label>
<button>Save reminder settings</button></form></section></div>
<section><h2>Demo clock</h2><form method="post" action="/demo/admin/advance" class="inline">
<label>Advance by minutes<input type="number" name="minutes" min="1" max="44640" required value="240"></label><button>Advance clock</button></form></section>
<section><h2>Question tree</h2><form method="post" action="/demo/admin/questions">
<label>Questions and branching rules (JSON)<textarea name="tree" required spellcheck="false">{escape(json.dumps(tree, indent=2))}</textarea></label>
<button>Save question tree</button></form></section>
</main></body></html>'''
