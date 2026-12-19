"""PostgreSQL access layer.

One thread-local connection per worker thread, simple `query()` helper with
stale-connection retry, and a numbered migration runner. All schema changes
go in `_MIGRATIONS` — they are applied in order, exactly once, tracked in
`schema_migrations`.

Row types are TypedDicts so callers get autocomplete without an ORM.
"""

from __future__ import annotations

import json
import logging
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from hashlib import sha256
from typing import Any, Iterator, Literal, TypedDict
from urllib.parse import unquote, urlparse

import psycopg2
import psycopg2.extras

from jobfox.config import settings

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Row types
# ---------------------------------------------------------------------------

# Lifecycle: new → scored → notified → applied → replied, then outcome
# tracking: interview / offer / rejected — set manually (bot buttons) or
# automatically (Gmail reply classification).
JobStatus = Literal[
    "new", "scored", "notified", "applied", "replied", "skipped", "muted",
    "failed", "interview", "offer", "rejected",
]
ApplyStatus = Literal["queued", "sent", "failed", "deep_link"]
# Append-only history rows in application_events. `applied`/`skipped`/
# `muted` come from bot actions; `reply_received` from the Gmail poller;
# `interview`/`offer`/`rejected` from the manual buttons or the reply
# classifier (payload {"auto": true}).
EventType = Literal[
    "applied", "skipped", "muted", "reply_received",
    "interview", "offer", "rejected",
]
JobSource = Literal["staff_am", "job_am", "myjob_am", "ijob_am", "linkedin", "telegram"]


class User(TypedDict):
    id: int
    tg_chat_id: int
    email: str | None
    name: str | None
    cv_text: str | None
    cv_pdf: bytes | None
    cv_pdf_filename: str | None
    cv_profile: dict[str, Any] | None
    auto_apply: bool
    min_score_notify: int
    min_score_auto_apply: int
    worldwide_ratio: float
    queries: list[str]
    locations: list[str]
    telegram_channels: list[str]
    muted_companies: list[str]
    paused: bool
    # Profile v2 — feed scoring and applications.
    desired_role: str | None
    salary_min: int | None
    salary_currency: str
    employment_type: str  # any | full_time | part_time | contract
    portfolio_links: list[str]
    # Billing. Written by the Stripe webhook / ops only.
    tier: str  # free | pro | power
    stripe_customer_id: str | None
    reply_tracking: bool
    timezone: str  # IANA zone, e.g. Asia/Yerevan
    email_digest: bool  # opt-in daily email digest (S3-4)
    digest_sent_at: datetime | None
    # Gmail OAuth — set after the user runs /connect_gmail and grants the
    # `gmail.send` scope (older grants have `gmail.compose`). With these set,
    # Apply sends the application (CV attached) from the user's own Gmail
    # when the posting names an email. Both NULL = not connected.
    gmail_refresh_token: str | None
    gmail_address: str | None
    created_at: datetime
    updated_at: datetime


class Job(TypedDict):
    id: int
    user_id: int
    url: str
    url_hash: str
    source: JobSource
    title: str | None
    company: str | None
    location: str | None
    description: str | None
    salary: str | None
    recruiter_email: str | None
    apply_url: str | None
    score: int | None
    reason: str | None
    cover_letter: str | None
    cv_tweaks: dict[str, Any] | None
    status: JobStatus
    notified_at: datetime | None
    applied_at: datetime | None
    apply_error: str | None
    discovered_at: datetime


# ---------------------------------------------------------------------------
# Connection
# ---------------------------------------------------------------------------

_local = threading.local()


def _connect() -> psycopg2.extensions.connection:
    raw = settings().database_url
    parsed = urlparse(raw)
    host = parsed.hostname
    port = parsed.port
    # Supabase pooler requires port 6543.
    if host and "pooler.supabase.com" in host and (port is None or port == 5432):
        port = 6543
    return psycopg2.connect(
        host=host,
        port=port or 5432,
        dbname=(parsed.path or "/postgres").lstrip("/"),
        user=parsed.username,
        password=unquote(parsed.password or ""),
        sslmode="require",
        connect_timeout=15,
        cursor_factory=psycopg2.extras.RealDictCursor,
    )


def _conn() -> psycopg2.extensions.connection:
    conn: psycopg2.extensions.connection | None = getattr(_local, "conn", None)
    if conn is None or conn.closed:
        conn = _connect()
        conn.autocommit = False
        _local.conn = conn
    return conn


@contextmanager
def transaction() -> Iterator[psycopg2.extensions.cursor]:
    """Run several statements atomically. Commits on success, rolls back on error."""
    conn = _conn()
    cur = conn.cursor()
    try:
        yield cur
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()


def query(
    sql: str,
    params: tuple[Any, ...] = (),
    *,
    fetch: Literal["none", "one", "all"] = "none",
) -> Any:
    """Run one statement. Retries once if the connection went stale."""
    for attempt in range(2):
        conn = _conn()
        try:
            with conn.cursor() as cur:
                cur.execute(sql, params)
                result: Any
                if fetch == "one":
                    result = cur.fetchone()
                elif fetch == "all":
                    result = cur.fetchall()
                else:
                    result = cur.rowcount
            conn.commit()
            return result
        except (psycopg2.OperationalError, psycopg2.InterfaceError) as e:
            if attempt == 0:
                log.warning("DB connection stale, retrying: %s", e)
                try:
                    conn.rollback()
                except Exception:
                    pass
                try:
                    conn.close()
                except Exception:
                    pass
                _local.conn = None
                continue
            raise
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
    raise RuntimeError("unreachable")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def url_hash(url: str) -> str:
    """Stable hash for deduplication. We hash the *cleaned* URL so listings
    that only differ in tracking params don't double-insert."""
    return sha256(url.strip().encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Migrations
# ---------------------------------------------------------------------------

_MIGRATIONS: list[tuple[int, str]] = [
    (
        1,
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INT PRIMARY KEY,
            applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );

        CREATE TABLE IF NOT EXISTS users (
            id                   SERIAL PRIMARY KEY,
            tg_chat_id           BIGINT UNIQUE NOT NULL,
            email                TEXT,
            cv_text              TEXT,
            cv_pdf               BYTEA,
            cv_pdf_filename      TEXT,
            auto_apply           BOOLEAN NOT NULL DEFAULT FALSE,
            min_score_notify     INT NOT NULL DEFAULT 6,
            min_score_auto_apply INT NOT NULL DEFAULT 8,
            worldwide_ratio      REAL NOT NULL DEFAULT 0.1,
            queries              TEXT[] NOT NULL DEFAULT '{}',
            locations            TEXT[] NOT NULL DEFAULT '{}',
            telegram_channels    TEXT[] NOT NULL DEFAULT '{}',
            muted_companies      TEXT[] NOT NULL DEFAULT '{}',
            paused               BOOLEAN NOT NULL DEFAULT FALSE,
            created_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at           TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );

        CREATE TABLE IF NOT EXISTS jobs (
            id              SERIAL PRIMARY KEY,
            user_id         INT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            url             TEXT NOT NULL,
            url_hash        TEXT NOT NULL,
            source          TEXT NOT NULL,
            title           TEXT,
            company         TEXT,
            location        TEXT,
            description     TEXT,
            salary          TEXT,
            recruiter_email TEXT,
            score           INT,
            reason          TEXT,
            cover_letter    TEXT,
            cv_tweaks       JSONB,
            status          TEXT NOT NULL DEFAULT 'new',
            notified_at     TIMESTAMPTZ,
            applied_at      TIMESTAMPTZ,
            apply_error     TEXT,
            discovered_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE (user_id, url_hash)
        );

        CREATE INDEX IF NOT EXISTS jobs_user_status_idx ON jobs (user_id, status);
        CREATE INDEX IF NOT EXISTS jobs_user_score_idx  ON jobs (user_id, score DESC NULLS LAST);

        CREATE TABLE IF NOT EXISTS applies (
            id         SERIAL PRIMARY KEY,
            job_id     INT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
            user_id    INT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            to_email   TEXT,
            subject    TEXT NOT NULL,
            body       TEXT NOT NULL,
            cv_pdf     BYTEA,
            status     TEXT NOT NULL DEFAULT 'queued',
            error      TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            sent_at    TIMESTAMPTZ
        );

        CREATE TABLE IF NOT EXISTS pipeline_runs (
            id         SERIAL PRIMARY KEY,
            user_id    INT REFERENCES users(id) ON DELETE CASCADE,
            stage      TEXT NOT NULL,
            status     TEXT NOT NULL,
            detail     TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        """,
    ),
    (
        2,
        # Candidate's display name — passed into LLM prompts so it can't be
        # mistaken for a previous employer. NULL until the user runs /name.
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS name TEXT;",
    ),
    (
        3,
        # Structured CV profile extracted by the LLM at upload time.
        # Shape: {summary, headline, skills[], experience[{company, role,
        # from, to, bullets[]}], projects[{name, stack[], desc}], education[]}.
        # NULL until the first extraction succeeds.
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS cv_profile JSONB;",
    ),
    (
        4,
        # Gmail OAuth credentials per user. With these set the apply flow
        # creates a real Gmail draft in the user's account (Body + CV PDF
        # attached) instead of asking them to copy-paste. We store only the
        # refresh_token — access tokens are short-lived and re-minted on
        # demand. `gmail_address` is the Google-confirmed `From` so the
        # "Open Gmail drafts" deep link picks the right account.
        """
        ALTER TABLE users ADD COLUMN IF NOT EXISTS gmail_refresh_token TEXT;
        ALTER TABLE users ADD COLUMN IF NOT EXISTS gmail_address TEXT;
        """,
    ),
    (
        5,
        # Append-only application history. One row per funnel event
        # (applied, interview, offer, rejected, …) so /stats can compute
        # rates over any window even after jobs.status moves on.
        """
        CREATE TABLE IF NOT EXISTS application_events (
            id         SERIAL PRIMARY KEY,
            job_id     INT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
            user_id    INT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            event_type TEXT NOT NULL,
            payload    JSONB,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );

        CREATE INDEX IF NOT EXISTS app_events_user_time_idx
            ON application_events (user_id, created_at DESC);
        CREATE INDEX IF NOT EXISTS app_events_job_idx
            ON application_events (job_id);
        """,
    ),
    (
        6,
        # Profile v2 (desired role, salary expectations, employment type,
        # portfolio links — all feed scoring/applications) + billing tier.
        # salary_min is monthly, in salary_currency. tier ∈ free|pro|power,
        # written only by the Stripe webhook / ops — never by user PATCH.
        """
        ALTER TABLE users ADD COLUMN IF NOT EXISTS desired_role TEXT;
        ALTER TABLE users ADD COLUMN IF NOT EXISTS salary_min INT;
        ALTER TABLE users ADD COLUMN IF NOT EXISTS salary_currency TEXT NOT NULL DEFAULT 'USD';
        ALTER TABLE users ADD COLUMN IF NOT EXISTS employment_type TEXT NOT NULL DEFAULT 'any';
        ALTER TABLE users ADD COLUMN IF NOT EXISTS portfolio_links TEXT[] NOT NULL DEFAULT '{}';
        ALTER TABLE users ADD COLUMN IF NOT EXISTS tier TEXT NOT NULL DEFAULT 'free';
        ALTER TABLE users ADD COLUMN IF NOT EXISTS stripe_customer_id TEXT;
        """,
    ),
    (
        7,
        # Reply tracking. `replied_at`/`reply_msg_id` on the apply row stop
        # the poller from re-detecting the same reply; `reply_tracking` is
        # the user-level opt-out (requires the gmail.readonly grant anyway).
        """
        ALTER TABLE users ADD COLUMN IF NOT EXISTS reply_tracking BOOLEAN NOT NULL DEFAULT TRUE;
        ALTER TABLE applies ADD COLUMN IF NOT EXISTS replied_at TIMESTAMPTZ;
        ALTER TABLE applies ADD COLUMN IF NOT EXISTS reply_msg_id TEXT;
        """,
    ),
    (
        8,
        # Direct external apply link (e.g. an hh.ru vacancy embedded in a
        # Telegram post) for jobs that have no recruiter_email, so the
        # deep_link fallback card has a real destination instead of a stub.
        """
        ALTER TABLE jobs ADD COLUMN IF NOT EXISTS apply_url TEXT;
        """,
    ),
    (
        9,
        # Send-only Gmail: replies are tracked by asking the user in
        # Telegram ("did they reply?") instead of reading their inbox.
        # `reply_prompted_at` makes sure each application is asked once.
        """
        ALTER TABLE applies ADD COLUMN IF NOT EXISTS reply_prompted_at TIMESTAMPTZ;
        """,
    ),
    (
        10,
        # Interview calendar (S5-1). One row per scheduled interview; filled
        # by the bot (/when), the web calendar, or the reply classifier.
        # `reminded_day_at` / `reminded_hour_at` make each reminder fire once.
        # `users.timezone` is the IANA zone dates are typed and shown in.
        """
        ALTER TABLE users ADD COLUMN IF NOT EXISTS timezone TEXT NOT NULL DEFAULT 'Asia/Yerevan';

        CREATE TABLE IF NOT EXISTS interviews (
            id               SERIAL PRIMARY KEY,
            user_id          INT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            job_id           INT REFERENCES jobs(id) ON DELETE CASCADE,
            scheduled_at     TIMESTAMPTZ NOT NULL,
            title            TEXT,
            notes            TEXT,
            source           TEXT NOT NULL DEFAULT 'manual',
            reminded_day_at  TIMESTAMPTZ,
            reminded_hour_at TIMESTAMPTZ,
            created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );

        CREATE INDEX IF NOT EXISTS interviews_user_time_idx
            ON interviews (user_id, scheduled_at);
        CREATE INDEX IF NOT EXISTS interviews_due_idx
            ON interviews (scheduled_at)
            WHERE reminded_day_at IS NULL OR reminded_hour_at IS NULL;
        """,
    ),
    (
        11,
        # Daily email digest (S3-4), opt-in. A hedge for users who lose the
        # Telegram channel: new matches + upcoming interviews, once a day.
        # `digest_sent_at` makes it fire at most once per local day.
        """
        ALTER TABLE users ADD COLUMN IF NOT EXISTS email_digest BOOLEAN NOT NULL DEFAULT FALSE;
        ALTER TABLE users ADD COLUMN IF NOT EXISTS digest_sent_at TIMESTAMPTZ;
        """,
    ),
]


_MIGRATION_LOCK_ID = 7_431_905  # arbitrary, constant across deploys


def run_migrations() -> None:
    """Apply any unapplied migrations from `_MIGRATIONS`. Safe to call repeatedly."""
    with transaction() as cur:
        cur.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            "version INT PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW())"
        )

    applied_rows = query("SELECT version FROM schema_migrations", fetch="all") or []
    applied: set[int] = {int(r["version"]) for r in applied_rows}

    for version, sql in _MIGRATIONS:
        if version in applied:
            continue
        # Render starts several instances at once on deploy. The advisory
        # lock makes them take turns; whoever comes second sees the version
        # already recorded and skips it instead of crashing on the
        # schema_migrations primary key.
        with transaction() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (_MIGRATION_LOCK_ID,))
            cur.execute("SELECT 1 FROM schema_migrations WHERE version = %s", (version,))
            if cur.fetchone():
                continue
            log.info("Applying migration %d", version)
            cur.execute(sql)
            cur.execute(
                "INSERT INTO schema_migrations (version) VALUES (%s)", (version,)
            )


# ---------------------------------------------------------------------------
# User CRUD
# ---------------------------------------------------------------------------

def _row_to_user(row: dict[str, Any]) -> User:
    # Refresh tokens are encrypted at rest (see jobfox.crypto); decrypt on
    # the way out so the rest of the codebase only ever sees plaintext.
    if row.get("gmail_refresh_token"):
        from jobfox import crypto

        row["gmail_refresh_token"] = crypto.decrypt_token(row["gmail_refresh_token"])
    return User(**row)  # type: ignore[typeddict-item]


def get_user_by_chat(tg_chat_id: int) -> User | None:
    row = query(
        "SELECT * FROM users WHERE tg_chat_id = %s", (tg_chat_id,), fetch="one"
    )
    return _row_to_user(dict(row)) if row else None


def get_user(user_id: int) -> User | None:
    row = query("SELECT * FROM users WHERE id = %s", (user_id,), fetch="one")
    return _row_to_user(dict(row)) if row else None


def create_user(tg_chat_id: int) -> User:
    s = settings()
    row = query(
        "INSERT INTO users (tg_chat_id, worldwide_ratio, min_score_notify, "
        "min_score_auto_apply) VALUES (%s, %s, %s, %s) "
        "ON CONFLICT (tg_chat_id) DO UPDATE SET updated_at = NOW() RETURNING *",
        (
            tg_chat_id,
            s.worldwide_ratio_default,
            s.min_score_notify_default,
            s.min_score_auto_apply_default,
        ),
        fetch="one",
    )
    assert row is not None
    return _row_to_user(dict(row))


_USER_UPDATABLE = frozenset(
    {
        "email",
        "name",
        "cv_text",
        "cv_pdf",
        "cv_pdf_filename",
        "cv_profile",
        "auto_apply",
        "min_score_notify",
        "min_score_auto_apply",
        "worldwide_ratio",
        "queries",
        "locations",
        "telegram_channels",
        "muted_companies",
        "paused",
        "gmail_refresh_token",
        "gmail_address",
        "desired_role",
        "salary_min",
        "salary_currency",
        "employment_type",
        "portfolio_links",
        "tier",
        "stripe_customer_id",
        "reply_tracking",
        "timezone",
        "email_digest",
    }
)


def update_user(user_id: int, **fields: Any) -> None:
    if not fields:
        return
    bad = set(fields) - _USER_UPDATABLE
    if bad:
        raise ValueError(f"Cannot update fields: {sorted(bad)}")
    # JSONB columns expect a serialized string when passed via psycopg2.
    if "cv_profile" in fields and fields["cv_profile"] is not None:
        fields["cv_profile"] = json.dumps(fields["cv_profile"])
    # Refresh tokens are encrypted at rest.
    if fields.get("gmail_refresh_token"):
        from jobfox import crypto

        fields["gmail_refresh_token"] = crypto.encrypt_token(fields["gmail_refresh_token"])
    assignments = ", ".join(f"{k} = %s" for k in fields)
    params = (*fields.values(), user_id)
    query(
        f"UPDATE users SET {assignments}, updated_at = NOW() WHERE id = %s", params
    )


def list_active_users() -> list[User]:
    """Users eligible for the daily pipeline: have a CV, queries, and aren't paused."""
    rows = query(
        "SELECT * FROM users WHERE NOT paused AND cv_text IS NOT NULL "
        "AND array_length(queries, 1) > 0",
        fetch="all",
    ) or []
    return [_row_to_user(dict(r)) for r in rows]


# ---------------------------------------------------------------------------
# Job CRUD
# ---------------------------------------------------------------------------

def upsert_job(
    user_id: int,
    *,
    url: str,
    source: JobSource,
    title: str | None,
    company: str | None,
    location: str | None,
    description: str | None,
    salary: str | None = None,
    recruiter_email: str | None = None,
    apply_url: str | None = None,
) -> tuple[int, bool]:
    """Insert if new (returns id, True). If exists, refresh metadata (returns id, False)."""
    h = url_hash(url)
    row = query(
        """
        INSERT INTO jobs (user_id, url, url_hash, source, title, company, location,
                          description, salary, recruiter_email, apply_url)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (user_id, url_hash) DO UPDATE SET
            title           = COALESCE(EXCLUDED.title, jobs.title),
            company         = COALESCE(EXCLUDED.company, jobs.company),
            location        = COALESCE(EXCLUDED.location, jobs.location),
            description     = COALESCE(EXCLUDED.description, jobs.description),
            salary          = COALESCE(EXCLUDED.salary, jobs.salary),
            recruiter_email = COALESCE(EXCLUDED.recruiter_email, jobs.recruiter_email),
            apply_url       = COALESCE(EXCLUDED.apply_url, jobs.apply_url)
        RETURNING id, (xmax = 0) AS inserted
        """,
        (user_id, url, h, source, title, company, location, description, salary,
         recruiter_email, apply_url),
        fetch="one",
    )
    assert row is not None
    return int(row["id"]), bool(row["inserted"])


def get_job(job_id: int) -> Job | None:
    row = query("SELECT * FROM jobs WHERE id = %s", (job_id,), fetch="one")
    return _row_to_job(dict(row)) if row else None


def _row_to_job(row: dict[str, Any]) -> Job:
    return Job(**row)  # type: ignore[typeddict-item]


_JOB_UPDATABLE = frozenset(
    {
        "score",
        "reason",
        "cover_letter",
        "cv_tweaks",
        "status",
        "notified_at",
        "applied_at",
        "apply_error",
        "recruiter_email",
    }
)


def update_job(job_id: int, **fields: Any) -> None:
    if not fields:
        return
    bad = set(fields) - _JOB_UPDATABLE
    if bad:
        raise ValueError(f"Cannot update fields: {sorted(bad)}")
    if "cv_tweaks" in fields and fields["cv_tweaks"] is not None:
        fields["cv_tweaks"] = json.dumps(fields["cv_tweaks"])
    assignments = ", ".join(f"{k} = %s" for k in fields)
    query(f"UPDATE jobs SET {assignments} WHERE id = %s", (*fields.values(), job_id))


def list_new_jobs(user_id: int) -> list[Job]:
    rows = query(
        "SELECT * FROM jobs WHERE user_id = %s AND status = 'new' ORDER BY id ASC",
        (user_id,),
        fetch="all",
    ) or []
    return [_row_to_job(dict(r)) for r in rows]


def list_recent_jobs(user_id: int, *, limit: int = 50) -> list[Job]:
    """Newest-first jobs for the web dashboard."""
    rows = query(
        "SELECT * FROM jobs WHERE user_id = %s "
        "ORDER BY discovered_at DESC, id DESC LIMIT %s",
        (user_id, limit),
        fetch="all",
    ) or []
    return [_row_to_job(dict(r)) for r in rows]


def list_jobs_to_notify(user_id: int, min_score: int) -> list[Job]:
    rows = query(
        "SELECT * FROM jobs WHERE user_id = %s AND status = 'scored' AND score >= %s "
        "ORDER BY score DESC, id ASC",
        (user_id, min_score),
        fetch="all",
    ) or []
    return [_row_to_job(dict(r)) for r in rows]


# ---------------------------------------------------------------------------
# Reply tracking
# ---------------------------------------------------------------------------

def list_applies_awaiting_reply(user_id: int, *, limit: int = 25) -> list[dict[str, Any]]:
    """Apply rows worth polling Gmail for: a known recipient, no reply seen
    yet, sent in the last 45 days (older threads are stale anyway), and the
    job hasn't already moved past `replied` via manual tracking."""
    rows = query(
        """
        SELECT a.id AS apply_id, a.job_id, a.to_email, a.created_at,
               j.title, j.company, j.status AS job_status
        FROM applies a
        JOIN jobs j ON j.id = a.job_id
        WHERE a.user_id = %s
          AND a.to_email IS NOT NULL AND a.to_email != ''
          AND a.replied_at IS NULL
          AND a.created_at >= NOW() - INTERVAL '45 days'
          AND j.status IN ('applied', 'notified')
        ORDER BY a.created_at DESC
        LIMIT %s
        """,
        (user_id, limit),
        fetch="all",
    ) or []
    return [dict(r) for r in rows]


def list_applies_to_prompt(*, min_age_days: int = 5, limit: int = 200) -> list[dict[str, Any]]:
    """Sent applications old enough to ask "did they reply?" about: sent
    (by any transport) at least `min_age_days` ago and at most 30 days ago,
    no reply recorded, never prompted, and the job is still just applied."""
    rows = query(
        """
        SELECT a.id AS apply_id, a.job_id, a.user_id, a.to_email, a.created_at,
               j.title, j.company, j.url, u.tg_chat_id
        FROM applies a
        JOIN jobs j ON j.id = a.job_id
        JOIN users u ON u.id = a.user_id
        WHERE a.status IN ('sent', 'deep_link')
          AND a.replied_at IS NULL
          AND a.reply_prompted_at IS NULL
          AND a.created_at <= NOW() - make_interval(days => %s)
          AND a.created_at >= NOW() - INTERVAL '30 days'
          AND j.status = 'applied'
          AND NOT u.paused
        ORDER BY a.created_at ASC
        LIMIT %s
        """,
        (min_age_days, limit),
        fetch="all",
    ) or []
    return [dict(r) for r in rows]


def mark_apply_prompted(apply_id: int) -> None:
    query("UPDATE applies SET reply_prompted_at = NOW() WHERE id = %s", (apply_id,))


def sends_last_24h(user_id: int) -> int:
    """Applications actually sent for this user in the last 24 hours (the
    daily send cap protects their Gmail from spam limits)."""
    row = query(
        "SELECT COUNT(*) AS n FROM applies "
        "WHERE user_id = %s AND status = 'sent' AND sent_at >= NOW() - INTERVAL '24 hours'",
        (user_id,),
        fetch="one",
    )
    return int(row["n"]) if row else 0


def mark_apply_replied(apply_id: int, msg_id: str) -> None:
    query(
        "UPDATE applies SET replied_at = NOW(), reply_msg_id = %s WHERE id = %s",
        (msg_id, apply_id),
    )


def list_users_with_gmail() -> list[User]:
    rows = query(
        "SELECT * FROM users WHERE gmail_refresh_token IS NOT NULL "
        "AND reply_tracking AND NOT paused",
        fetch="all",
    ) or []
    return [_row_to_user(dict(r)) for r in rows]


# ---------------------------------------------------------------------------
# Tiers & quotas
# ---------------------------------------------------------------------------

# Applies per rolling 7-day window. Rolling (vs. calendar week) needs no
# reset cron and can't be gamed by applying 2× around the boundary.
# `None` means no cap — reserved for internal/admin accounts (tier="unlimited").
TIER_APPLY_LIMITS: dict[str, int | None] = {
    "free": 5,
    "pro": 50,
    "power": 200,
    "unlimited": None,
}


def apply_quota(tier: str) -> int | None:
    return TIER_APPLY_LIMITS.get(tier, TIER_APPLY_LIMITS["free"])


def applies_this_week(user_id: int) -> int:
    row = query(
        "SELECT COUNT(*) AS n FROM applies "
        "WHERE user_id = %s AND created_at >= NOW() - INTERVAL '7 days'",
        (user_id,),
        fetch="one",
    )
    return int(row["n"]) if row else 0


# ---------------------------------------------------------------------------
# Data rights: export & delete
# ---------------------------------------------------------------------------

# Never exported: secrets and raw binaries. The refresh token is a live
# credential; CV bytes would bloat the JSON (cv_text carries the content).
_EXPORT_EXCLUDED_USER_FIELDS = frozenset({"gmail_refresh_token", "cv_pdf"})


def _jsonable(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (bytes, memoryview)):
        return None
    return value


def export_user_data(user_id: int) -> dict[str, Any]:
    """Everything we hold about a user, JSON-serializable. GDPR-style export."""
    user_row = query("SELECT * FROM users WHERE id = %s", (user_id,), fetch="one")
    if user_row is None:
        raise ValueError(f"no user {user_id}")
    user = {
        k: _jsonable(v)
        for k, v in dict(user_row).items()
        if k not in _EXPORT_EXCLUDED_USER_FIELDS
    }
    jobs = query(
        "SELECT * FROM jobs WHERE user_id = %s ORDER BY id", (user_id,), fetch="all"
    ) or []
    applies = query(
        "SELECT id, job_id, to_email, subject, body, status, error, created_at, sent_at "
        "FROM applies WHERE user_id = %s ORDER BY id",
        (user_id,),
        fetch="all",
    ) or []
    events = query(
        "SELECT id, job_id, event_type, payload, created_at "
        "FROM application_events WHERE user_id = %s ORDER BY id",
        (user_id,),
        fetch="all",
    ) or []
    interviews = query(
        "SELECT id, job_id, scheduled_at, title, notes, source, created_at "
        "FROM interviews WHERE user_id = %s ORDER BY id",
        (user_id,),
        fetch="all",
    ) or []
    return {
        "exported_at": utcnow().isoformat(),
        "user": user,
        "jobs": [{k: _jsonable(v) for k, v in dict(r).items()} for r in jobs],
        "applies": [{k: _jsonable(v) for k, v in dict(r).items()} for r in applies],
        "events": [{k: _jsonable(v) for k, v in dict(r).items()} for r in events],
        "interviews": [{k: _jsonable(v) for k, v in dict(r).items()} for r in interviews],
    }


def delete_user(user_id: int) -> None:
    """Hard delete. jobs/applies/events/pipeline_runs cascade via FK."""
    query("DELETE FROM users WHERE id = %s", (user_id,))


# ---------------------------------------------------------------------------
# Application events (funnel history)
# ---------------------------------------------------------------------------

def add_event(
    job_id: int,
    user_id: int,
    event_type: EventType,
    payload: dict[str, Any] | None = None,
) -> None:
    query(
        "INSERT INTO application_events (job_id, user_id, event_type, payload) "
        "VALUES (%s, %s, %s, %s)",
        (job_id, user_id, event_type, json.dumps(payload) if payload else None),
    )


def list_job_events(job_id: int, user_id: int) -> list[dict[str, Any]]:
    """Timeline for one job (ownership enforced via user_id)."""
    rows = query(
        "SELECT id, event_type, payload, created_at FROM application_events "
        "WHERE job_id = %s AND user_id = %s ORDER BY created_at, id",
        (job_id, user_id),
        fetch="all",
    ) or []
    return [
        {**dict(r), "created_at": r["created_at"].isoformat()}
        for r in rows
    ]


def funnel_stats(user_id: int, *, days: int = 30) -> dict[str, int]:
    """Counts for the /stats funnel over the trailing `days` window.

    Outcome counts use DISTINCT job_id so re-tapping a button (or a future
    reply-detector double-firing) can't inflate the numbers."""
    row = query(
        """
        SELECT
          (SELECT COUNT(*) FROM jobs
            WHERE user_id = %(uid)s
              AND discovered_at >= NOW() - make_interval(days => %(days)s)) AS found,
          (SELECT COUNT(*) FROM jobs
            WHERE user_id = %(uid)s
              AND applied_at >= NOW() - make_interval(days => %(days)s)) AS applied,
          (SELECT COUNT(DISTINCT job_id) FROM application_events
            WHERE user_id = %(uid)s AND event_type = 'reply_received'
              AND created_at >= NOW() - make_interval(days => %(days)s)) AS replies,
          (SELECT COUNT(DISTINCT job_id) FROM application_events
            WHERE user_id = %(uid)s AND event_type = 'interview'
              AND created_at >= NOW() - make_interval(days => %(days)s)) AS interviews,
          (SELECT COUNT(DISTINCT job_id) FROM application_events
            WHERE user_id = %(uid)s AND event_type = 'offer'
              AND created_at >= NOW() - make_interval(days => %(days)s)) AS offers,
          (SELECT COUNT(DISTINCT job_id) FROM application_events
            WHERE user_id = %(uid)s AND event_type = 'rejected'
              AND created_at >= NOW() - make_interval(days => %(days)s)) AS rejections,
          (SELECT COUNT(*) FROM pipeline_runs
            WHERE user_id = %(uid)s AND stage = 'auto_apply' AND status = 'ok'
              AND created_at >= NOW() - make_interval(days => %(days)s)) AS auto_applied,
          (SELECT COUNT(*) FROM pipeline_runs
            WHERE user_id = %(uid)s AND stage = 'auto_apply' AND status = 'deep_link'
              AND created_at >= NOW() - make_interval(days => %(days)s)) AS auto_apply_needs_action
        """,
        {"uid": user_id, "days": days},  # type: ignore[arg-type]
        fetch="one",
    )
    assert row is not None
    return {k: int(v) for k, v in dict(row).items()}


# ---------------------------------------------------------------------------
# Interview calendar
# ---------------------------------------------------------------------------

_INTERVIEW_COLS = (
    "i.id, i.job_id, i.scheduled_at, i.title, i.notes, i.source, i.created_at, "
    "j.title AS job_title, j.company, j.url"
)


def _interview_row(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    for key in ("scheduled_at", "created_at"):
        if out.get(key) is not None:
            out[key] = out[key].isoformat()
    return out


def add_interview(
    user_id: int,
    scheduled_at: datetime,
    *,
    job_id: int | None = None,
    title: str | None = None,
    notes: str | None = None,
    source: str = "manual",
) -> dict[str, Any]:
    """Insert an interview. job_id must belong to user_id (checked in SQL),
    otherwise it is stored without a job."""
    row = query(
        """
        INSERT INTO interviews (user_id, job_id, scheduled_at, title, notes, source)
        VALUES (
            %(uid)s,
            (SELECT id FROM jobs WHERE id = %(jid)s AND user_id = %(uid)s),
            %(at)s, %(title)s, %(notes)s, %(source)s
        )
        RETURNING id
        """,
        {"uid": user_id, "jid": job_id, "at": scheduled_at, "title": title,  # type: ignore[arg-type]
         "notes": notes, "source": source},
        fetch="one",
    )
    assert row is not None
    got = get_interview(int(row["id"]), user_id)
    assert got is not None
    return got


def get_interview(interview_id: int, user_id: int) -> dict[str, Any] | None:
    row = query(
        f"SELECT {_INTERVIEW_COLS} FROM interviews i LEFT JOIN jobs j ON j.id = i.job_id "
        "WHERE i.id = %s AND i.user_id = %s",
        (interview_id, user_id),
        fetch="one",
    )
    return _interview_row(row) if row else None


def list_interviews(
    user_id: int, *, since: datetime | None = None, limit: int = 100
) -> list[dict[str, Any]]:
    """Interviews from `since` (default: all), soonest first."""
    rows = query(
        f"SELECT {_INTERVIEW_COLS} FROM interviews i LEFT JOIN jobs j ON j.id = i.job_id "
        "WHERE i.user_id = %s AND (%s::timestamptz IS NULL OR i.scheduled_at >= %s) "
        "ORDER BY i.scheduled_at LIMIT %s",
        (user_id, since, since, limit),
        fetch="all",
    ) or []
    return [_interview_row(r) for r in rows]


def update_interview(interview_id: int, user_id: int, **fields: Any) -> dict[str, Any] | None:
    allowed = {"scheduled_at", "title", "notes"}
    bad = set(fields) - allowed
    if bad:
        raise ValueError(f"Cannot update fields: {sorted(bad)}")
    if fields:
        # A new time re-arms both reminders.
        extra = ", reminded_day_at = NULL, reminded_hour_at = NULL" if "scheduled_at" in fields else ""
        assignments = ", ".join(f"{k} = %s" for k in fields)
        query(
            f"UPDATE interviews SET {assignments}{extra} WHERE id = %s AND user_id = %s",
            (*fields.values(), interview_id, user_id),
        )
    return get_interview(interview_id, user_id)


def delete_interview(interview_id: int, user_id: int) -> bool:
    row = query(
        "DELETE FROM interviews WHERE id = %s AND user_id = %s RETURNING id",
        (interview_id, user_id),
        fetch="one",
    )
    return row is not None


def list_due_reminders(now: datetime) -> list[dict[str, Any]]:
    """Interviews needing a reminder now: `kind` is 'day' when the
    interview is 2-25 h away and the day-before reminder hasn't fired,
    'hour' when it is 0-75 min away and the hour-before one hasn't."""
    rows = query(
        f"""
        SELECT {_INTERVIEW_COLS}, i.user_id, u.tg_chat_id, u.timezone,
          CASE
            WHEN i.scheduled_at <= %(now)s + INTERVAL '75 minutes'
                 AND i.reminded_hour_at IS NULL THEN 'hour'
            ELSE 'day'
          END AS kind
        FROM interviews i
        JOIN users u ON u.id = i.user_id
        LEFT JOIN jobs j ON j.id = i.job_id
        WHERE i.scheduled_at > %(now)s
          AND (
            (i.scheduled_at <= %(now)s + INTERVAL '75 minutes' AND i.reminded_hour_at IS NULL)
            OR (i.scheduled_at BETWEEN %(now)s + INTERVAL '2 hours' AND %(now)s + INTERVAL '25 hours'
                AND i.reminded_day_at IS NULL)
          )
        ORDER BY i.scheduled_at
        LIMIT 500
        """,
        {"now": now},  # type: ignore[arg-type]
        fetch="all",
    ) or []
    return [_interview_row(r) for r in rows]


def mark_reminded(interview_id: int, kind: str) -> None:
    column = {"day": "reminded_day_at", "hour": "reminded_hour_at"}[kind]
    # An hour-before reminder also covers the day-before one.
    extra = ", reminded_day_at = COALESCE(reminded_day_at, NOW())" if kind == "hour" else ""
    query(f"UPDATE interviews SET {column} = NOW(){extra} WHERE id = %s", (interview_id,))


# ---------------------------------------------------------------------------
# Email digest (S3-4)
# ---------------------------------------------------------------------------


def list_digest_users() -> list[User]:
    """Opted-in, active users with somewhere to send the digest. The caller
    decides per user whether it is time (local morning, not sent today)."""
    rows = query(
        "SELECT * FROM users WHERE email_digest AND NOT paused "
        "AND COALESCE(NULLIF(email, ''), gmail_address) IS NOT NULL "
        "ORDER BY id LIMIT 5000",
        fetch="all",
    ) or []
    return [_row_to_user(dict(r)) for r in rows]


def digest_jobs(user_id: int, since: datetime, min_score: int, limit: int = 15) -> list[Job]:
    """Matches found since the last digest, best first."""
    rows = query(
        "SELECT * FROM jobs WHERE user_id = %s AND discovered_at > %s "
        "AND COALESCE(score, 0) >= %s "
        "AND status NOT IN ('skipped', 'muted', 'failed') "
        "ORDER BY score DESC NULLS LAST, discovered_at DESC LIMIT %s",
        (user_id, since, min_score, limit),
        fetch="all",
    ) or []
    return [Job(**dict(r)) for r in rows]  # type: ignore[typeddict-item]


def mark_digest_sent(user_id: int, when: datetime) -> None:
    query("UPDATE users SET digest_sent_at = %s WHERE id = %s", (when, user_id))


# ---------------------------------------------------------------------------
# Pipeline run log
# ---------------------------------------------------------------------------

def log_run(user_id: int | None, stage: str, status: str, detail: str = "") -> None:
    query(
        "INSERT INTO pipeline_runs (user_id, stage, status, detail) VALUES (%s, %s, %s, %s)",
        (user_id, stage, status, detail[:2000] or None),
    )
