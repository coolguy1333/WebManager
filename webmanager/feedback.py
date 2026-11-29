"""Feedback: anyone signed in can send it, and the people who look after
WebManager answer it.

- **Sending** (Feedback in the sidebar): a kind (problem, idea, question,
  something else), a subject, the message, optionally which of their sites
  it's about and how easy WebManager is to use (1 to 5). The sender gets a
  copy of everything they sent by email.
- **Answering**: super admins, and anyone in an administrators' team with the
  "Answer feedback" permission (feedback.manage), see every piece of feedback
  in the inbox, reply, and set its status (Waiting for a reply, Answered,
  Closed). The sender gets an email for every reply and status change, with
  a link to the conversation, and can reply back or mark it solved.
- People who answer feedback get an email about new feedback and replies
  (each can turn that off in the inbox).

Email goes through the SMTP server under System → Settings → Email, from a
background thread, so sending feedback never waits on the mail server;
without email set up everything still works on the pages. Deleting an account
deletes its feedback. Every write is a POST, so a replica forwards it to the
primary like everything else.
"""

import threading

from flask import Blueprint, abort, current_app, flash, g, redirect, render_template, request, url_for

from . import mailer
from .access_control import has_permission
from .db import get_db
from .security import login_required, validate_csrf

bp = Blueprint("feedback", __name__, url_prefix="/feedback")

PERMISSION = "feedback.manage"
CATEGORIES = {"problem": "Something's broken", "idea": "An idea", "question": "A question",
              "other": "Something else"}
STATUSES = {"open": "Waiting for a reply", "answered": "Answered", "closed": "Closed"}
RATINGS = {1: "Very hard", 2: "Hard", 3: "OK", 4: "Easy", 5: "Very easy"}
SUBJECT_MAX = 150
MESSAGE_MIN = 5
MESSAGE_MAX = 5000
PER_HOUR = 10

SCHEMA = """
CREATE TABLE IF NOT EXISTS feedback (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    category TEXT NOT NULL,
    subject TEXT NOT NULL,
    site_id INTEGER REFERENCES sites(id) ON DELETE SET NULL,
    rating INTEGER,
    status TEXT NOT NULL DEFAULT 'open',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS feedback_user_idx ON feedback(user_id);
CREATE INDEX IF NOT EXISTS feedback_status_idx ON feedback(status, updated_at);
CREATE TABLE IF NOT EXISTS feedback_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    feedback_id INTEGER NOT NULL REFERENCES feedback(id) ON DELETE CASCADE,
    user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    staff INTEGER NOT NULL DEFAULT 0,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS feedback_messages_idx ON feedback_messages(feedback_id, id);
"""


def ensure_tables(database):
    database.executescript(SCHEMA)
    columns = {row["name"] for row in database.execute("PRAGMA table_info(users)").fetchall()}
    if "feedback_email" not in columns:
        # NULL or 1: email this person about new feedback (when they answer it).
        database.execute("ALTER TABLE users ADD COLUMN feedback_email INTEGER")


# ---------------------------------------------------------------------------
# Who's who
# ---------------------------------------------------------------------------
def can_answer() -> bool:
    return has_permission(PERMISSION)


def managers(database) -> list:
    """Active people who answer feedback: super admins and holders of the
    "Answer feedback" permission through an administrators' team."""
    return database.execute(
        """
        SELECT * FROM users
        WHERE is_active = 1 AND (
            is_admin = 1 OR id IN (
                SELECT user_groups.user_id FROM user_groups
                JOIN group_permissions ON group_permissions.group_id = user_groups.group_id
                WHERE group_permissions.permission_code = ?))
        ORDER BY id
        """,
        (PERMISSION,),
    ).fetchall()


def _name(user) -> str:
    if user is None:
        return "Someone"
    return user["display_name"] or user["username"] or user["email"] or "Someone"


def _load(database, feedback_id):
    """The feedback, if the signed-in person may see it (its sender or
    someone who answers feedback); 404 otherwise."""
    row = database.execute(
        """
        SELECT feedback.*, users.email AS sender_email, users.display_name AS sender_name,
               users.username AS sender_username, sites.name AS site_name
        FROM feedback
        JOIN users ON users.id = feedback.user_id
        LEFT JOIN sites ON sites.id = feedback.site_id
        WHERE feedback.id = ?
        """,
        (feedback_id,),
    ).fetchone()
    if row is None or (row["user_id"] != g.user["id"] and not can_answer()):
        abort(404)
    return row


# ---------------------------------------------------------------------------
# Email
# ---------------------------------------------------------------------------
def _link(feedback_id) -> str:
    from .accounts import public_url

    return public_url(url_for("feedback.view", feedback_id=feedback_id))


def _oneline(text: str, limit: int = 120) -> str:
    return " ".join(str(text or "").split())[:limit]


def _mail_later(messages):
    """Send [(to, subject, body)] from a background thread (never waits on
    the mail server; a failure is logged)."""
    database = get_db()
    if not messages or not mailer.configured(database):
        return
    app = current_app._get_current_object()

    def worker():
        with app.app_context():
            for to, subject, body in messages:
                try:
                    mailer.send(get_db(), to, subject, body)
                except mailer.MailError as exc:
                    app.logger.warning("A feedback email wasn't sent: %s", exc)

    threading.Thread(target=worker, name="webmanager-feedback-mail", daemon=True).start()


def _copy_for_sender(row, sender, message) -> tuple:
    lines = [
        f"Hello {_name(sender)},", "",
        "Thanks for your feedback. Here's a copy of what you sent:", "",
        f"Kind:     {CATEGORIES.get(row['category'], row['category'])}",
        f"Subject:  {row['subject']}",
    ]
    if row["site_name"]:
        lines.append(f"Site:     {row['site_name']}")
    if row["rating"]:
        lines.append(f"Ease of use: {row['rating']} of 5 ({RATINGS.get(row['rating'], '')})")
    lines += ["", message, "", f"You'll get an email when someone replies. See the conversation, or add to it:",
              _link(row["id"]), "", "-- WebManager"]
    return sender["email"], f"Your feedback: {_oneline(row['subject'])}", "\n".join(lines) + "\n"


def _to_managers(database, row, author, text, what) -> list:
    """Emails for the people who answer feedback (not ``author``, not those
    who turned them off)."""
    body = "\n".join([
        f"{_name(author)} ({author['email'] or 'no email'}) {what}:", "",
        f"Kind:     {CATEGORIES.get(row['category'], row['category'])}",
        f"Subject:  {row['subject']}", "", text, "", f"Answer it here: {_link(row['id'])}", "",
        "-- WebManager (turn these emails off in the feedback inbox)",
    ]) + "\n"
    subject = f"Feedback: {_oneline(row['subject'])}"
    return [(person["email"], subject, body) for person in managers(database)
            if person["email"] and person["id"] != author["id"] and person["feedback_email"] != 0]


def _to_sender(row, sender, staff, text=None, status_change=None) -> list:
    if not sender or not sender["email"]:
        return []
    lines = [f"Hello {_name(sender)},", ""]
    if text is not None:
        lines += [f"{_name(staff)} replied to your feedback \"{_oneline(row['subject'])}\":", "", text, ""]
    if status_change:
        lines += [f"Its status is now: {STATUSES[status_change]}.", ""]
    lines += ["See the whole conversation, or reply:", _link(row["id"]), "", "-- WebManager"]
    subject = (f"Reply to your feedback: {_oneline(row['subject'])}" if text is not None
               else f"Your feedback is {STATUSES[status_change].lower()}: {_oneline(row['subject'])}")
    return [(sender["email"], subject, "\n".join(lines) + "\n")]


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------
def _own_sites(database):
    return database.execute("SELECT id, name FROM sites WHERE user_id = ? ORDER BY name COLLATE NOCASE",
                            (g.user["id"],)).fetchall()


def _render_index(database, form=None, status=200):
    mine = database.execute(
        """
        SELECT feedback.*, (SELECT COUNT(*) FROM feedback_messages WHERE feedback_id = feedback.id) AS messages
        FROM feedback WHERE user_id = ? ORDER BY updated_at DESC, id DESC
        """,
        (g.user["id"],),
    ).fetchall()
    waiting = database.execute("SELECT COUNT(*) FROM feedback WHERE status = 'open'").fetchone()[0] \
        if can_answer() else 0
    return render_template(
        "feedback.html", title="Feedback", mine=mine, sites=_own_sites(database), categories=CATEGORIES,
        statuses=STATUSES, ratings=RATINGS, form=form or {}, waiting=waiting, can_answer=can_answer(),
        mail=mailer.configured(database), subject_max=SUBJECT_MAX, message_max=MESSAGE_MAX,
    ), status


@bp.get("")
@login_required
def index():
    return _render_index(get_db())


@bp.post("")
@login_required
def submit():
    validate_csrf()
    database = get_db()
    form = {key: (request.form.get(key) or "").strip() for key in ("category", "subject", "message", "site_id",
                                                                   "rating")}
    subject = " ".join(form["subject"].split())
    message = form["message"].replace("\r\n", "\n")
    problem = None
    site_id = rating = None
    if form["category"] not in CATEGORIES:
        problem = "Choose what kind of feedback this is."
    elif not 3 <= len(subject) <= SUBJECT_MAX:
        problem = f"Give it a subject (3 to {SUBJECT_MAX} characters)."
    elif not MESSAGE_MIN <= len(message) <= MESSAGE_MAX:
        problem = f"Write a message ({MESSAGE_MIN} to {MESSAGE_MAX} characters)."
    if problem is None and form["site_id"]:
        try:
            site_id = int(form["site_id"])
        except ValueError:
            site_id = -1
        if site_id not in {site["id"] for site in _own_sites(database)}:
            problem = "Choose one of your own sites (or none)."
    if problem is None and form["rating"]:
        try:
            rating = int(form["rating"])
        except ValueError:
            rating = 0
        if rating not in RATINGS:
            problem = "Rate it from 1 to 5 (or leave it out)."
    if problem is None:
        recent = database.execute(
            "SELECT COUNT(*) FROM feedback WHERE user_id = ? AND created_at > datetime('now', '-1 hour')",
            (g.user["id"],)).fetchone()[0]
        if recent >= PER_HOUR:
            problem = "That's a lot of feedback in one hour. Try again a bit later."
    if problem:
        flash(problem, "error")
        return _render_index(database, form, 422)
    feedback_id = database.execute(
        "INSERT INTO feedback (user_id, category, subject, site_id, rating) VALUES (?, ?, ?, ?, ?)",
        (g.user["id"], form["category"], subject, site_id, rating),
    ).lastrowid
    database.execute("INSERT INTO feedback_messages (feedback_id, user_id, staff, body) VALUES (?, ?, 0, ?)",
                     (feedback_id, g.user["id"], message))
    database.commit()
    row = _load(database, feedback_id)
    sender = database.execute("SELECT * FROM users WHERE id = ?", (g.user["id"],)).fetchone()
    emails = _to_managers(database, row, sender, message, "sent new feedback")
    if sender["email"]:
        emails.insert(0, _copy_for_sender(row, sender, message))
    _mail_later(emails)
    if mailer.configured(database) and sender["email"]:
        flash(f"Thanks! Your feedback is sent, and a copy is on its way to {sender['email']}.", "success")
    else:
        flash("Thanks! Your feedback is sent. Replies show up here.", "success")
    return redirect(url_for("feedback.view", feedback_id=feedback_id))


@bp.get("/<int:feedback_id>")
@login_required
def view(feedback_id):
    database = get_db()
    row = _load(database, feedback_id)
    messages = database.execute(
        """
        SELECT feedback_messages.*, users.display_name, users.username, users.email
        FROM feedback_messages LEFT JOIN users ON users.id = feedback_messages.user_id
        WHERE feedback_id = ? ORDER BY feedback_messages.id
        """,
        (feedback_id,),
    ).fetchall()
    return render_template(
        "feedback_view.html", title=row["subject"], item=row, messages=messages, categories=CATEGORIES,
        statuses=STATUSES, ratings=RATINGS, mine=row["user_id"] == g.user["id"], can_answer=can_answer(),
        message_max=MESSAGE_MAX,
    )


@bp.post("/<int:feedback_id>/reply")
@login_required
def reply(feedback_id):
    validate_csrf()
    database = get_db()
    row = _load(database, feedback_id)
    back = redirect(url_for("feedback.view", feedback_id=feedback_id))
    text = (request.form.get("body") or "").replace("\r\n", "\n").strip()
    if not 1 <= len(text) <= MESSAGE_MAX:
        flash(f"Write a reply (up to {MESSAGE_MAX} characters).", "error")
        return back
    mine = row["user_id"] == g.user["id"]
    staff = not mine  # someone who answers feedback, replying to someone else's
    database.execute("INSERT INTO feedback_messages (feedback_id, user_id, staff, body) VALUES (?, ?, ?, ?)",
                     (feedback_id, g.user["id"], int(staff), text))
    status = "answered" if staff else "open"
    database.execute("UPDATE feedback SET status = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                     (status, feedback_id))
    database.commit()
    author = database.execute("SELECT * FROM users WHERE id = ?", (g.user["id"],)).fetchone()
    if staff:
        sender = database.execute("SELECT * FROM users WHERE id = ?", (row["user_id"],)).fetchone()
        _mail_later(_to_sender(row, sender, author, text=text,
                               status_change=status if row["status"] == "closed" else None))
        flash("Reply sent." + (f" {row['sender_email']} gets it by email." if mailer.configured(database)
                               and row["sender_email"] else ""), "success")
    else:
        _mail_later(_to_managers(database, row, author, text, "replied to their feedback"))
        flash("Reply sent.", "success")
    return back


@bp.post("/<int:feedback_id>/status")
@login_required
def set_status(feedback_id):
    """Someone who answers feedback sets any status (the sender is emailed);
    the sender can mark their own solved or open it again."""
    validate_csrf()
    database = get_db()
    row = _load(database, feedback_id)
    status = request.form.get("status") or ""
    mine = row["user_id"] == g.user["id"]
    if status not in STATUSES or (mine and not can_answer() and status == "answered"):
        abort(400)
    back = redirect(url_for("feedback.view", feedback_id=feedback_id))
    if status == row["status"]:
        return back
    database.execute("UPDATE feedback SET status = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                     (status, feedback_id))
    database.commit()
    if not mine:
        sender = database.execute("SELECT * FROM users WHERE id = ?", (row["user_id"],)).fetchone()
        staff = database.execute("SELECT * FROM users WHERE id = ?", (g.user["id"],)).fetchone()
        _mail_later(_to_sender(row, sender, staff, status_change=status))
    flash(f"Marked as {STATUSES[status].lower()}.", "success")
    return back


@bp.get("/inbox")
@login_required
def inbox():
    if not can_answer():
        abort(403)
    database = get_db()
    shown = request.args.get("status", "open")
    if shown not in STATUSES and shown != "all":
        shown = "open"
    where = "" if shown == "all" else "WHERE feedback.status = ?"
    rows = database.execute(
        f"""
        SELECT feedback.*, users.email AS sender_email, users.display_name AS sender_name,
               users.username AS sender_username, sites.name AS site_name,
               (SELECT COUNT(*) FROM feedback_messages WHERE feedback_id = feedback.id) AS messages
        FROM feedback
        JOIN users ON users.id = feedback.user_id
        LEFT JOIN sites ON sites.id = feedback.site_id
        {where}
        ORDER BY feedback.updated_at DESC, feedback.id DESC
        LIMIT 500
        """,
        () if shown == "all" else (shown,),
    ).fetchall()
    counts = {row["status"]: row["count"] for row in database.execute(
        "SELECT status, COUNT(*) AS count FROM feedback GROUP BY status")}
    me = database.execute("SELECT feedback_email FROM users WHERE id = ?", (g.user["id"],)).fetchone()
    return render_template(
        "feedback_inbox.html", title="Feedback inbox", rows=rows, shown=shown, counts=counts,
        categories=CATEGORIES, statuses=STATUSES, emails_on=me["feedback_email"] != 0,
        mail=mailer.configured(database),
    )


@bp.post("/inbox/email")
@login_required
def email_choice():
    """Whether this person gets an email about new feedback and replies."""
    validate_csrf()
    if not can_answer():
        abort(403)
    database = get_db()
    on = request.form.get("feedback_email") == "1"
    database.execute("UPDATE users SET feedback_email = ? WHERE id = ?", (1 if on else 0, g.user["id"]))
    database.commit()
    flash("You'll get an email about new feedback and replies." if on
          else "You won't get emails about new feedback.", "success")
    return redirect(url_for("feedback.inbox"))
