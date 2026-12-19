"""Interview calendar (PLAN.md S5-1).

Interviews come from three places: the bot (`/when <job> <date> <time>`),
the web calendar (`/api/interviews`), and the reply classifier when an
employer's email names a time. Reminders go out in Telegram the day before
and an hour before; `/cron/reminders` (every 15 minutes) drives them.

All times are stored in UTC and typed/shown in the user's own IANA zone
(`users.timezone`, default Asia/Yerevan).
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from jobfox import db, telegram_api

log = logging.getLogger(__name__)

DEFAULT_TZ = "Asia/Yerevan"


def zone(name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(name or DEFAULT_TZ)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo(DEFAULT_TZ)


def is_valid_timezone(name: str) -> bool:
    try:
        ZoneInfo(name)
        return "/" in name or name == "UTC"
    except (ZoneInfoNotFoundError, ValueError):
        return False


_DATE_RE = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})$")
_DMY_RE = re.compile(r"^(\d{1,2})[./](\d{1,2})(?:[./](\d{4}))?$")
_TIME_RE = re.compile(r"^(\d{1,2})[:.](\d{2})$")


def parse_local(date_str: str, time_str: str, tz_name: str | None,
                *, now: datetime | None = None) -> datetime:
    """'2026-12-24' / '24.12' / '24.12.2026' / 'today' / 'tomorrow' plus
    '15:00' in the user's zone → aware UTC datetime. Raises ValueError."""
    tz = zone(tz_name)
    local_now = (now or datetime.now(timezone.utc)).astimezone(tz)
    d = date_str.strip().lower()
    if d in ("today", "tomorrow"):
        base = local_now.date() + timedelta(days=1 if d == "tomorrow" else 0)
        year, month, day = base.year, base.month, base.day
    elif m := _DATE_RE.match(d):
        year, month, day = int(m[1]), int(m[2]), int(m[3])
    elif m := _DMY_RE.match(d):
        day, month = int(m[1]), int(m[2])
        year = int(m[3]) if m[3] else local_now.year
        if not m[3] and (month, day) < (local_now.month, local_now.day):
            year += 1  # "05.01" typed in December means next January
    else:
        raise ValueError("date must look like 2026-12-24, 24.12 or tomorrow")
    t = _TIME_RE.match(time_str.strip())
    if not t:
        raise ValueError("time must look like 15:00")
    hour, minute = int(t[1]), int(t[2])
    local = datetime(year, month, day, hour, minute, tzinfo=tz)  # ValueError if invalid
    return local.astimezone(timezone.utc)


def parse_iso(value: str) -> datetime:
    """ISO 8601 from the web or the classifier. A value without an offset
    is rejected for the web (it must send one); see parse_classifier_time."""
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("datetime must include a timezone offset")
    return dt.astimezone(timezone.utc)


def parse_classifier_time(value: str | None, tz_name: str | None) -> datetime | None:
    """The reply classifier returns whatever the email said; naive times
    are read in the user's zone. Unparseable → None (never raises)."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=zone(tz_name))
    return dt.astimezone(timezone.utc)


def format_local(iso_or_dt: str | datetime, tz_name: str | None) -> str:
    dt = datetime.fromisoformat(iso_or_dt) if isinstance(iso_or_dt, str) else iso_or_dt
    return dt.astimezone(zone(tz_name)).strftime("%a %d %b, %H:%M")


def _md(text: str) -> str:
    for ch in ("_", "*", "`", "["):
        text = text.replace(ch, "\\" + ch)
    return text


def describe(iv: dict[str, Any]) -> str:
    company = (iv.get("company") or "").strip()
    title = (iv.get("title") or iv.get("job_title") or "").strip()
    if company and title:
        return f"{_md(title)} at {_md(company)}"
    return _md(title or company or "Interview")


def reminder_text(iv: dict[str, Any]) -> str:
    when = format_local(iv["scheduled_at"], iv.get("timezone"))
    head = "⏰ *Interview in about an hour*" if iv["kind"] == "hour" else "📅 *Interview tomorrow*"
    lines = [head, f"🎤 {describe(iv)}", f"🕒 {when}"]
    if iv.get("notes"):
        lines.append(f"📝 {_md(iv['notes'])}")
    if iv["kind"] == "day":
        lines.append("\nGood luck! Re-read the job post and your cover letter tonight.")
    return "\n".join(lines)


def send_due_reminders(*, now: datetime | None = None) -> int:
    """Send every reminder that is due. Safe to call every few minutes:
    each reminder is marked before sending, so a Telegram failure never
    turns into repeated messages."""
    now = now or datetime.now(timezone.utc)
    sent = 0
    for iv in db.list_due_reminders(now):
        db.mark_reminded(iv["id"], iv["kind"])
        keyboard = None
        if iv.get("url"):
            keyboard = {"inline_keyboard": [[{"text": "🔗 Job post", "url": iv["url"]}]]}
        try:
            telegram_api.send_message(
                iv["tg_chat_id"], reminder_text(iv),
                parse_mode="Markdown", reply_markup=keyboard,
                disable_web_page_preview=True,
            )
            sent += 1
        except Exception:
            log.exception("interview reminder failed interview=%d", iv["id"])
    log.info("interview reminders: %d sent", sent)
    return sent


def record_from_reply(user: db.User, job_id: int, value: str | None,
                      summary: str | None = None) -> dict[str, Any] | None:
    """Called by reply tracking when an email names an interview time."""
    when = parse_classifier_time(value, user.get("timezone"))
    if when is None or when < datetime.now(timezone.utc):
        return None
    return db.add_interview(
        user["id"], when, job_id=job_id, notes=(summary or None), source="auto",
    )
