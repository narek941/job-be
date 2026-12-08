"""Apply to a job.

Routes, picked in priority order per call:
  1. **Gmail send** (preferred) — the user ran /connect_gmail (scope
     `gmail.send`) and the posting names an email. We send from their own
     Gmail with the CV attached. This covers staff.am too: every staff.am
     job carries an `<slug>@e.staff.am` relay address that forwards to the
     employer. A daily cap protects the user's Gmail from spam limits.
  2. **SMTP** — legacy single-bot-address path. Fires the email
     immediately if GMAIL_ADDRESS/GMAIL_APP_PASSWORD are set.
  3. **deep_link** — assisted apply. The bot hands the user everything
     ready to send in a couple of taps: a recruiter's Telegram handle
     (message + CV to forward), the board's own apply page, or a
     pre-filled Gmail compose link, plus the CV as a Telegram document.

Calling code should treat the `outcome` field as authoritative for what
to tell the user.
"""

from __future__ import annotations

import logging
import smtplib
from dataclasses import dataclass
from email.message import EmailMessage
from typing import Literal

from jobfox import db, gmail_api
from jobfox.config import settings
from jobfox.discovery import extract_telegram_handle
from jobfox.gmail_api import web_compose_url as gmail_compose_url

log = logging.getLogger(__name__)


# "gmail_draft" is kept for old apply events / analytics; new applies never
# produce it (drafts need the restricted gmail.compose scope).
ApplyOutcome = Literal["sent", "gmail_sent", "deep_link", "gmail_draft"]

# Sends from one user's Gmail per rolling 24 hours. New or quiet accounts
# that suddenly mail many strangers trip Gmail's spam limits; past the cap
# we fall back to assisted apply instead of risking the user's account.
GMAIL_DAILY_SEND_CAP = 20


@dataclass(frozen=True, slots=True)
class ApplyResult:
    outcome: ApplyOutcome
    apply_id: int
    to_email: str | None
    subject: str
    body: str
    # Legacy draft fields (outcome == "gmail_draft"); unused for new applies.
    gmail_draft_id: str | None = None
    gmail_address: str | None = None
    # Set when the user's Gmail refresh token was rejected and we fell back
    # to deep_link. Bot prompts the user to /connect_gmail.
    needs_gmail_reauth: bool = False
    # Set when Gmail sending was skipped because of GMAIL_DAILY_SEND_CAP.
    gmail_cap_reached: bool = False
    # Recruiter's Telegram username when the posting has no email but asks
    # for a message on Telegram ("send CV to @hr_acme"). Assisted apply only:
    # the user sends it from their own account in two taps.
    telegram_handle: str | None = None


def telegram_handle_for(job: db.Job) -> str | None:
    """Recruiter Telegram handle for a job without an email, or None."""
    if job.get("recruiter_email"):
        return None
    channel = None
    url = job.get("url") or ""
    if "t.me/" in url:
        channel = url.split("t.me/", 1)[1].split("/", 1)[0]
    return extract_telegram_handle(job.get("description"), exclude=[channel] if channel else [])


# ---------------------------------------------------------------------------
# Subject / body assembly
# ---------------------------------------------------------------------------

def _subject(job: db.Job) -> str:
    title = (job["title"] or "Application").strip()
    company = (job["company"] or "").strip()
    return f"Application: {title}" + (f" — {company}" if company else "")


def _salutation(job: db.Job) -> str:
    """A salutation that uses the company name when we have one — softer than
    'Dear Hiring Manager' and avoids the generic recruiter-spam smell."""
    company = (job["company"] or "").strip()
    if company:
        return f"Hi {company} team,"
    return "Hi there,"


def _signature(applicant_name: str | None, applicant_email: str | None) -> str:
    """Sign-off block. Name on first line (recruiter-friendly), email below."""
    lines: list[str] = ["Best,"]
    if applicant_name:
        lines.append(applicant_name.strip())
    if applicant_email:
        lines.append(applicant_email.strip())
    return "\n".join(lines)


def _body(
    job: db.Job,
    cover_letter: str,
    applicant_name: str | None,
    applicant_email: str | None,
    portfolio_links: list[str] | None = None,
) -> str:
    """Assemble the full email body: salutation + cover + sign-off + ref.

    The cover letter from the LLM has no salutation or sign-off — we own
    those bookends so wording stays consistent across applications.
    """
    parts: list[str] = [
        _salutation(job),
        "",
        cover_letter.strip(),
    ]
    if portfolio_links:
        parts += ["", "Portfolio: " + " · ".join(portfolio_links[:5])]
    parts += [
        "",
        _signature(applicant_name, applicant_email),
    ]
    parts.append("")
    parts.append(f"— Re: {job['url']}")
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Transport (stub)
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class QuotaExceeded(Exception):
    """Weekly apply quota hit — callers show an upgrade CTA, not an error."""

    tier: str
    used: int
    limit: int

    def __str__(self) -> str:
        return f"apply quota reached: {self.used}/{self.limit} this week on '{self.tier}'"


class SmtpNotConfigured(RuntimeError):
    """Raised when SMTP credentials are missing — caller decides what to do."""


def _send_email(
    *,
    to_email: str,
    reply_to: str | None,
    subject: str,
    body: str,
    cv_pdf: bytes | None,
    cv_filename: str | None,
) -> None:
    """Send via Gmail SMTP over SSL (port 465).

    Reply-To is set to the candidate's own email when known so recruiter
    responses skip applybot's inbox and land with them directly.
    """
    s = settings()
    if not s.smtp_configured:
        raise SmtpNotConfigured(
            "GMAIL_ADDRESS / GMAIL_APP_PASSWORD not set — auto-apply is disabled."
        )

    msg = EmailMessage()
    msg["From"] = s.gmail_address
    msg["To"] = to_email
    msg["Subject"] = subject
    if reply_to:
        msg["Reply-To"] = reply_to
    msg.set_content(body)

    if cv_pdf:
        msg.add_attachment(
            cv_pdf,
            maintype="application",
            subtype="pdf",
            filename=cv_filename or "cv.pdf",
        )

    log.info("SMTP send | to=%s subj=%r body_len=%d cv=%s",
             to_email, subject, len(body),
             f"{cv_filename} ({len(cv_pdf) if cv_pdf else 0} bytes)" if cv_pdf else "none")

    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as smtp:
        smtp.login(s.gmail_address, s.gmail_app_password)
        smtp.send_message(msg)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def apply_to_job(user: db.User, job: db.Job) -> ApplyResult:
    """Create an apply record. Sends email if a recruiter email is known and
    transport is implemented; otherwise returns a deep-link result for the
    user to apply manually.

    Pre-conditions: job already has `cover_letter`. Caller is responsible
    for ensuring that (pipeline does it).
    """
    if not job["cover_letter"]:
        raise ValueError(f"job {job['id']} has no cover letter; generate one first")

    tier = user.get("tier") or "free"
    used = db.applies_this_week(user["id"])
    limit = db.apply_quota(tier)
    if limit is not None and used >= limit:
        raise QuotaExceeded(tier=tier, used=used, limit=limit)

    subject = _subject(job)
    body = _body(
        job, job["cover_letter"], user["name"], user["email"],
        portfolio_links=user.get("portfolio_links"),
    )
    to_email = job["recruiter_email"]

    # Route selection. Gmail send beats SMTP because it comes from the
    # user's own account (right From:, replies land with them). SMTP only
    # fires if a bot-shared inbox is configured AND we have a recipient.
    # Everything else is assisted apply (deep_link).
    # The refresh token alone isn't enough: minting an access token needs
    # the OAuth client id/secret on *this* process. The Render cron service
    # doesn't always carry them, and refreshing without them would look like
    # a dead token and wipe the user's Gmail connection.
    s = settings()
    oauth_client_ready = bool(
        getattr(s, "google_client_id", "") and getattr(s, "google_client_secret", "")
    )
    has_gmail = bool(user.get("gmail_refresh_token")) and oauth_client_ready
    if user.get("gmail_refresh_token") and not oauth_client_ready:
        log.warning("Gmail connected for user=%d but GOOGLE_CLIENT_ID/SECRET are "
                    "missing in this process; using assisted apply", user["id"])
    cap_reached = False
    if has_gmail and to_email:
        cap_reached = db.sends_last_24h(user["id"]) >= GMAIL_DAILY_SEND_CAP
    gmail_send = has_gmail and bool(to_email) and not cap_reached
    can_smtp_send = bool(to_email) and s.smtp_configured and not has_gmail
    tg_handle = telegram_handle_for(job)

    initial_status = "queued" if (gmail_send or can_smtp_send) else "deep_link"

    row = db.query(
        """
        INSERT INTO applies (job_id, user_id, to_email, subject, body, cv_pdf, status)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        RETURNING id
        """,
        (
            job["id"],
            user["id"],
            to_email,
            subject,
            body,
            # Persist the CV bytes on the apply row whenever a transport
            # might use them — that's "anything but pure deep_link". Lets
            # us re-send later from the row alone if needed.
            user["cv_pdf"] if initial_status != "deep_link" else None,
            initial_status,
        ),
        fetch="one",
    )
    assert row is not None
    apply_id = int(row["id"])

    def _deep_link(*, reauth: bool = False) -> ApplyResult:
        db.update_job(job["id"], status="applied", applied_at=db.utcnow())
        db.add_event(job["id"], user["id"], "applied", {"outcome": "deep_link"})
        return ApplyResult(
            outcome="deep_link", apply_id=apply_id, to_email=to_email,
            subject=subject, body=body,
            needs_gmail_reauth=reauth, gmail_cap_reached=cap_reached,
            telegram_handle=tg_handle,
        )

    # --- Path 1: send from the user's Gmail ---------------------------------
    if gmail_send:
        try:
            gmail_api.send_message(
                refresh_token=user["gmail_refresh_token"] or "",
                from_addr=user.get("gmail_address") or user["email"] or "",
                to=to_email or "",
                subject=subject,
                body=body,
                cv_pdf=user["cv_pdf"],
                cv_filename=user["cv_pdf_filename"],
            )
        except gmail_api.GmailDraftError as e:
            log.warning("Gmail send failed for user=%d job=%d: %s",
                        user["id"], job["id"], e)
            needs_reauth = isinstance(e, gmail_api.GmailReauthRequired)
            if needs_reauth:
                # Token is dead — wipe it so future applies skip the Gmail
                # path entirely instead of round-tripping to Google each time.
                db.update_user(user["id"], gmail_refresh_token=None)
            # Fall back to assisted apply so the user can still act —
            # don't fail the whole apply because Gmail blipped.
            db.query(
                "UPDATE applies SET status = 'deep_link', error = %s WHERE id = %s",
                (str(e)[:1000], apply_id),
            )
            return _deep_link(reauth=needs_reauth)
        db.query(
            "UPDATE applies SET status = 'sent', sent_at = NOW() WHERE id = %s",
            (apply_id,),
        )
        db.update_job(job["id"], status="applied", applied_at=db.utcnow())
        db.add_event(job["id"], user["id"], "applied", {"outcome": "gmail_sent"})
        return ApplyResult(
            outcome="gmail_sent", apply_id=apply_id, to_email=to_email,
            subject=subject, body=body,
            gmail_address=user.get("gmail_address"),
        )

    # --- Path 2: SMTP send (legacy single-inbox flow) -----------------------
    if can_smtp_send:
        try:
            _send_email(
                to_email=to_email or "",
                reply_to=user["email"] or None,
                subject=subject,
                body=body,
                cv_pdf=user["cv_pdf"],
                cv_filename=user["cv_pdf_filename"],
            )
        except SmtpNotConfigured:
            # Demote to deep_link — caller will hand back the listing URL.
            db.query(
                "UPDATE applies SET status = 'deep_link' WHERE id = %s",
                (apply_id,),
            )
            return _deep_link()
        except Exception as e:
            db.query(
                "UPDATE applies SET status = 'failed', error = %s WHERE id = %s",
                (str(e)[:1000], apply_id),
            )
            db.update_job(job["id"], status="failed", apply_error=str(e)[:500])
            raise

        db.query(
            "UPDATE applies SET status = 'sent', sent_at = NOW() WHERE id = %s",
            (apply_id,),
        )
        db.update_job(job["id"], status="applied", applied_at=db.utcnow())
        db.add_event(job["id"], user["id"], "applied", {"outcome": "sent"})
        return ApplyResult(outcome="sent", apply_id=apply_id, to_email=to_email,
                           subject=subject, body=body)

    # --- Path 3: assisted apply (no transport / no recipient / cap) ---------
    return _deep_link()
