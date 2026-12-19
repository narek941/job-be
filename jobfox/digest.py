"""Daily email digest (PLAN.md S3-4).

Opt-in (`users.email_digest`). Once a day, after 09:00 in the user's own
time zone, it emails the matches found since the last digest and the
interviews coming up in the next two days. It is the hedge for losing the
Telegram channel, so it does not depend on Telegram at all.

Sending: the JobFox SMTP account when configured (GMAIL_ADDRESS /
GMAIL_APP_PASSWORD), otherwise the user's own connected Gmail sending to
itself. With neither, the user is skipped.

`/cron/reminders` (every 15 minutes) calls `send_due_digests`.
"""

from __future__ import annotations

import html
import logging
import smtplib
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from typing import Any

from jobfox import db, gmail_api
from jobfox.config import settings
from jobfox.interviews import format_local, zone

log = logging.getLogger(__name__)

SEND_HOUR = 9  # local time
MAX_LOOKBACK = timedelta(days=7)
INTERVIEW_HORIZON = timedelta(days=2)


def recipient(user: db.User) -> str | None:
    return (user.get("email") or "").strip() or user.get("gmail_address") or None


def is_due(user: db.User, now: datetime) -> bool:
    """True once the user's local clock passes SEND_HOUR on a day the
    digest has not gone out yet."""
    tz = zone(user.get("timezone"))
    local_now = now.astimezone(tz)
    if local_now.hour < SEND_HOUR:
        return False
    last = user.get("digest_sent_at")
    return last is None or last.astimezone(tz).date() < local_now.date()


def _since(user: db.User, now: datetime) -> datetime:
    last = user.get("digest_sent_at")
    floor = now - MAX_LOOKBACK
    if last is None:
        return now - timedelta(days=1)
    return max(last, floor)


def _job_line(job: db.Job) -> tuple[str, str | None]:
    title = (job.get("title") or "Untitled role").strip()
    company = (job.get("company") or "").strip()
    head = f"{title} at {company}" if company else title
    score = job.get("score")
    if score is not None:
        head = f"[{score}] {head}"
    return head, job.get("apply_url") or job.get("url")


def _interview_line(iv: dict[str, Any], tz_name: str | None) -> str:
    what = (iv.get("title") or iv.get("job_title") or "Interview").strip()
    company = (iv.get("company") or "").strip()
    if company and company.lower() not in what.lower():
        what = f"{what} at {company}"
    return f"{format_local(iv['scheduled_at'], tz_name)}: {what}"


def build(user: db.User, jobs: list[db.Job], interviews: list[dict[str, Any]],
          *, web_url: str = "") -> tuple[str, str, str]:
    """(subject, plain text, html) for one digest."""
    tz_name = user.get("timezone")
    n = len(jobs)
    parts = []
    if n:
        parts.append(f"{n} new match{'es' if n != 1 else ''}")
    if interviews:
        k = len(interviews)
        parts.append(f"{k} interview{'s' if k != 1 else ''} soon")
    subject = "JobFox: " + ", ".join(parts)

    name = (user.get("name") or "").split(" ")[0] or "there"
    text: list[str] = [f"Hi {name},", ""]
    body: list[str] = [f"<p>Hi {html.escape(name)},</p>"]

    if interviews:
        text.append("Coming up:")
        body.append("<h3 style='margin:16px 0 6px'>Coming up</h3><ul>")
        for iv in interviews:
            line = _interview_line(iv, tz_name)
            text.append(f"  - {line}")
            body.append(f"<li>{html.escape(line)}</li>")
        text.append("")
        body.append("</ul>")

    if jobs:
        text.append("New matches:")
        body.append("<h3 style='margin:16px 0 6px'>New matches</h3><ul>")
        for job in jobs:
            head, link = _job_line(job)
            text.append(f"  - {head}" + (f"\n    {link}" if link else ""))
            if link:
                body.append(f"<li><a href='{html.escape(link, quote=True)}'>{html.escape(head)}</a></li>")
            else:
                body.append(f"<li>{html.escape(head)}</li>")
        text.append("")
        body.append("</ul>")

    base = web_url.rstrip("/")
    if base:
        text.append(f"Open JobFox: {base}/dashboard")
        text.append(f"Turn this email off: {base}/account")
        body.append(
            f"<p><a href='{html.escape(base)}/dashboard'>Open JobFox</a></p>"
            f"<p style='color:#888;font-size:12px'>You get this because the daily digest is on. "
            f"<a href='{html.escape(base)}/account'>Turn it off</a>.</p>"
        )
    else:
        text.append("Turn this email off in Telegram with /digest off.")
        body.append("<p style='color:#888;font-size:12px'>Turn this email off in Telegram with /digest off.</p>")

    return subject, "\n".join(text), "\n".join(body)


def _send_smtp(to: str, subject: str, text: str, html_body: str) -> None:
    s = settings()
    msg = EmailMessage()
    msg["From"] = f"JobFox <{s.gmail_address}>"
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(text)
    msg.add_alternative(html_body, subtype="html")
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as smtp:
        smtp.login(s.gmail_address, s.gmail_app_password)
        smtp.send_message(msg)


def deliver(user: db.User, subject: str, text: str, html_body: str) -> str:
    """Send one digest; returns the channel used ('smtp' / 'gmail').
    Raises RuntimeError when the user has no way to receive it."""
    to = recipient(user)
    if not to:
        raise RuntimeError("no email address")
    if settings().smtp_configured:
        _send_smtp(to, subject, text, html_body)
        return "smtp"
    if user.get("gmail_refresh_token") and user.get("gmail_address"):
        gmail_api.send_message(
            refresh_token=user["gmail_refresh_token"],  # type: ignore[arg-type]
            from_addr=user["gmail_address"],  # type: ignore[arg-type]
            to=to,
            subject=subject,
            body=text,
            cv_pdf=None,
            cv_filename=None,
        )
        return "gmail"
    raise RuntimeError("no sending channel (SMTP not configured, Gmail not connected)")


def send_due_digests(*, now: datetime | None = None) -> int:
    """Send every digest that is due. Each user is marked before sending,
    so a crash or slow send never produces a second email that day."""
    now = now or datetime.now(timezone.utc)
    web_url = settings().web_url
    sent = 0
    for user in db.list_digest_users():
        if not is_due(user, now):
            continue
        since = _since(user, now)
        db.mark_digest_sent(user["id"], now)
        jobs = db.digest_jobs(user["id"], since, user.get("min_score_notify") or 0)
        upcoming = [
            iv for iv in db.list_interviews(user["id"], since=now, limit=10)
            if datetime.fromisoformat(iv["scheduled_at"]) <= now + INTERVIEW_HORIZON
        ]
        if not jobs and not upcoming:
            continue  # nothing to say; still counts as today's digest
        subject, text, html_body = build(user, jobs, upcoming, web_url=web_url)
        try:
            channel = deliver(user, subject, text, html_body)
        except Exception as e:  # noqa: BLE001 — one bad user must not stop the rest
            log.warning("digest for user %s not sent: %s", user["id"], e)
            continue
        log.info("digest sent: user=%s jobs=%d interviews=%d via=%s",
                 user["id"], len(jobs), len(upcoming), channel)
        sent += 1
    return sent
