"""Job discovery — staff.am, LinkedIn (via python-jobspy), Telegram channels.

Each source produces `RawJob` dicts; the orchestrator dedupes (via `db.url_hash`)
and persists with `db.upsert_job`. The worldwide ratio is enforced *after*
staff.am has run, so LinkedIn never dominates the Armenia-first mix.
"""

from __future__ import annotations

import logging
import math
import re
import time
from typing import TYPE_CHECKING, Callable, Iterable, NotRequired, TypedDict
from urllib.parse import parse_qs, unquote, urlencode, urljoin, urlparse, urlunparse

import httpx
import warnings
from bs4 import BeautifulSoup, XMLParsedAsHTMLWarning

# job.am serves RSS that we parse with html.parser to avoid an lxml dep.
warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)

from jobfox import db

if TYPE_CHECKING:
    from jobfox.db import JobSource, User

log = logging.getLogger(__name__)

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")

_TRACKING_PARAMS = frozenset({
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "refid", "trackingid", "trk", "position", "pagenum",
    "currentjobid", "ebp", "sid", "original_referer",
})


class RawJob(TypedDict):
    url: str
    source: "JobSource"
    title: str
    company: str | None
    location: str | None
    description: str | None
    salary: str | None
    recruiter_email: str | None
    # Direct external apply link (e.g. an hh.ru vacancy embedded in a
    # Telegram post). Only set when there's no recruiter_email — other
    # sources don't need it since their `url` already *is* the apply page.
    apply_url: NotRequired[str | None]


# ---------------------------------------------------------------------------
# URL hygiene
# ---------------------------------------------------------------------------

def clean_url(url: str) -> str:
    """Strip tracking params and fragments. Lower-cases the host."""
    if not url:
        return ""
    try:
        p = urlparse(url.strip())
    except Exception:
        return url.strip()
    if not p.netloc:
        return url.strip()
    qs = parse_qs(p.query, keep_blank_values=True)
    qs = {k: v for k, v in qs.items() if k.lower() not in _TRACKING_PARAMS}
    return urlunparse(p._replace(
        netloc=p.netloc.lower(),
        query=urlencode(qs, doseq=True),
        fragment="",
    ))


# Common obfuscations on Armenian boards & Telegram: "hr [at] acme [dot] am",
# "hr(at)acme.am". Only bracketed forms — bare " at " is too ambiguous.
_OBFUSCATED_AT = re.compile(r"\s*[\[\(]\s*(?:at|@)\s*[\]\)]\s*", re.I)
_OBFUSCATED_DOT = re.compile(r"\s*[\[\(]\s*(?:dot|\.)\s*[\]\)]\s*", re.I)

# Asset filenames ("logo@2x.png") match EMAIL_RE in raw scraped text.
_FAKE_EMAIL_SUFFIXES = (
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico", ".css", ".js",
)

# Local-part keywords. Good → likely the application inbox; bad → an address
# that swallows applications (we'd rather return None than noreply@).
_LOCAL_GOOD = (
    "hr", "career", "job", "cv", "apply", "recruit", "talent",
    "vacanc", "hiring", "staff", "resume",
)
_LOCAL_BAD = (
    "noreply", "no-reply", "no_reply", "donotreply", "support",
    "privacy", "press", "abuse", "postmaster", "webmaster", "unsubscribe",
)

# "send your CV to <email>" context, in the three languages we serve.
_CONTEXT_WORDS = (
    "cv", "resume", "résumé", "apply", "send", "application",
    "ուղարկ", "դիմել", "ռեզյումե",  # hy: send, apply, resume
    "резюме", "отправ", "присыла",  # ru: resume, send, send
)


def _deobfuscate(text: str) -> str:
    return _OBFUSCATED_DOT.sub(".", _OBFUSCATED_AT.sub("@", text))


def extract_email(text: str | None) -> str | None:
    """Best application email in free text, or None.

    Collects every candidate (after de-obfuscation), drops asset-filename
    false positives and dead-end inboxes (noreply@ …), then ranks: HR-ish
    local parts and "send your CV to …" context win over the first random
    address in the page."""
    if not text:
        return None
    text = _deobfuscate(text)
    best: str | None = None
    best_score = -1
    for m in EMAIL_RE.finditer(text):
        email = m.group(0).lower()
        if email.endswith(_FAKE_EMAIL_SUFFIXES):
            continue
        local = email.split("@", 1)[0]
        if any(k in local for k in _LOCAL_BAD):
            continue
        score = 0
        if any(k in local for k in _LOCAL_GOOD):
            score += 2
        context = text[max(0, m.start() - 80) : m.end() + 40].lower()
        if any(k in context for k in _CONTEXT_WORDS):
            score += 1
        if score > best_score:  # strict > keeps first occurrence on ties
            best, best_score = email, score
    return best


# "@handle" or t.me/handle in a post. Telegram usernames are 5-32 chars
# of [A-Za-z0-9_], starting with a letter.
_TG_HANDLE_RE = re.compile(
    r"(?:(?<=\s)|(?<=^)|(?<=[(:,]))@([A-Za-z][A-Za-z0-9_]{4,31})\b"
    r"|(?:https?://)?t\.me/([A-Za-z][A-Za-z0-9_]{4,31})\b(?![/?]\d)",
    re.M,
)
_TG_CONTACT_CONTEXT = (
    "cv", "resume", "apply", "send", "contact", "write", "dm", "message", "hr",
    "ուղարկ", "դիմել", "ռեզյումե", "կապ", "գրել",
    "резюме", "отправ", "присыла", "пиши", "напиш", "связ", "контакт",
)
# Handles that are never a recruiter: job channels we read, and Telegram's
# own service accounts.
_TG_NOT_RECRUITER = frozenset({"share", "joinchat", "addstickers", "proxy", "iv", "s"})


def extract_telegram_handle(text: str | None, *, exclude: Iterable[str] = ()) -> str | None:
    """The recruiter's Telegram username in a post ("send CV to @hr_acme"),
    or None. Skips bots, the job channels we read, and the post's own
    channel; prefers a handle with "send your CV"-style words nearby."""
    if not text:
        return None
    skip = {e.lower().lstrip("@") for e in exclude if e}
    skip |= {c.lower() for c in DEFAULT_TELEGRAM_CHANNELS} | _TG_NOT_RECRUITER
    best: str | None = None
    best_score = -1
    for m in _TG_HANDLE_RE.finditer(text):
        handle = m.group(1) or m.group(2)
        low = handle.lower()
        if low in skip or low.endswith("bot"):
            continue
        context = text[max(0, m.start() - 60): m.end() + 20].lower()
        score = 1 if any(k in context for k in _TG_CONTACT_CONTEXT) else 0
        if score > best_score:
            best, best_score = handle, score
    return best


def email_from_mailto(node) -> str | None:
    """First valid address in a mailto: link inside a BeautifulSoup node.

    A mailto on a job page is almost always the application address, so it
    outranks free-text extraction."""
    if node is None:
        return None
    for a in node.select('a[href]'):
        href = (a.get("href") or "").strip()
        if not href.lower().startswith("mailto:"):
            continue
        addr = unquote(href[7:]).split("?", 1)[0].strip().lower()
        if addr and EMAIL_RE.fullmatch(addr):
            return addr
    return None


def apply_url_from_links(node) -> str | None:
    """First external (non-t.me) http(s) link inside a BeautifulSoup node.

    Used when a post has no recruiter email but links out to a job board /
    company career page (e.g. an hh.ru vacancy embedded in a Telegram post)
    — gives the user a real destination instead of a dead-end."""
    if node is None:
        return None
    for a in node.select('a[href]'):
        href = (a.get("href") or "").strip()
        if not href.lower().startswith(("http://", "https://")):
            continue
        if urlparse(href).netloc.lower().endswith("t.me"):
            continue  # skip self-links / other channel links
        return href
    return None


# ---------------------------------------------------------------------------
# staff.am
# ---------------------------------------------------------------------------

STAFFAM_BASE = "https://staff.am/en/jobs"
STAFFAM_TIMEOUT = httpx.Timeout(30.0, connect=10.0)

# Title fragments grouped by job family. Used as a cheap pre-filter before
# we spend LLM budget on a listing. Case-insensitive substring match.
#
# These used to be a fixed "non-tech" ban list applied to everyone, which
# hid most of the Armenian market (banking, sales, admin …) from anyone who
# isn't a developer. Now a family is only filtered out for a user whose
# target role says nothing about it — see `title_prefilter`.
_TITLE_FAMILIES: dict[str, tuple[str, ...]] = {
    "finance": (
        "accountant", "tax ", "auditor", "bookkeep", "cashier", "teller",
        "loan ", "credit specialist", "underwriter",
        "գանձապահ",  # hy: cashier
    ),
    "legal": ("lawyer", "attorney", "legal counsel", "notary"),
    "hospitality": (
        "barista", "waiter", "waitress", "cook ", "chef", "cleaner", "janitor",
    ),
    "logistics": ("driver", "courier", "warehouse"),
    "security_guard": ("guard", "security officer"),
    "sales": (
        "sales manager", "sales agent", "sales representative", "salesperson",
        "retail ", "store ", "shop assistant", "merchandiser",
        "վաճառող",  # hy: salesperson
    ),
    "marketing": ("smm ", "marketing assistant", "brand manager", "copywriter"),
    "hr": ("hr ", "recruiter", "human resources"),
    "medical": ("doctor", "nurse", "pharmacist", "dentist"),
    "education": ("teacher", "tutor", "trainer "),
    "operations": (
        "operator", "consultant ",  # bank operator, financial consultant …
        "օպերատոր",  # hy: operator
    ),
}

# Words in a user's target (desired role + search queries) that open a
# family. Roots, so "accounting" and "accountant" both match "account".
_FAMILY_TARGET_WORDS: dict[str, tuple[str, ...]] = {
    "finance": (
        "account", "financ", "tax", "audit", "bank", "cashier", "teller",
        "credit", "loan", "bookkeep", "econom", "underwrit", "treasur",
        "հաշվապահ", "գանձապահ", "բանկ", "бухгалт", "финанс", "банк", "кассир",
    ),
    "legal": ("law", "legal", "attorney", "notary", "jurist", "compliance", "юрист", "իրավաբան"),
    "hospitality": (
        "barista", "waiter", "waitress", "cook", "chef", "restaurant", "hotel",
        "hospitality", "clean", "housekeep", "մատուցող", "խոհարար", "официант", "повар",
    ),
    "logistics": ("driver", "courier", "logistic", "warehouse", "delivery", "supply chain", "վարորդ", "водител"),
    "security_guard": ("guard", "security officer", "պահակ", "охран"),
    "sales": (
        "sales", "sell", "retail", "store", "shop", "merchandis", "business development",
        "վաճառ", "продаж", "продав",
    ),
    "marketing": ("marketing", "smm", "brand", "copywrit", "content", "social media", "маркетинг", "մարքեթինգ"),
    "hr": ("hr", "recruit", "human resources", "talent", "people", "кадр", "рекрут"),
    "medical": ("doctor", "nurse", "pharma", "dentist", "medic", "health", "clinic", "բժիշկ", "врач"),
    "education": ("teacher", "tutor", "trainer", "teach", "education", "coach", "ուսուցիչ", "учител", "преподав"),
    "operations": ("operator", "consult", "call center", "customer service", "support", "օպերատոր", "оператор"),
}

# Back-compat: the old flat list, i.e. every family at once.
_NON_TECH_TITLE_HINTS: tuple[str, ...] = tuple(
    h for hints in _TITLE_FAMILIES.values() for h in hints
)


def _looks_non_tech(title: str) -> bool:
    """True when the title falls in any non-tech family. The strictest form
    of the pre-filter (a pure tech target); kept for callers and tests."""
    if not title:
        return False
    low = title.lower()
    return any(hint in low for hint in _NON_TECH_TITLE_HINTS)


def _term_in(word: str, text: str) -> bool:
    """Substring match, but whole-word for short words ("hr" must not match
    "chrome", "tax" must not match "syntax")."""
    if len(word) <= 3:
        return re.search(rf"(?<!\w){re.escape(word)}(?!\w)", text) is not None
    return word in text


def blocked_families(target_terms: Iterable[str | None]) -> frozenset[str]:
    """Job families to pre-filter for a user with these target terms.

    No target at all → nothing is blocked (we can't tell what they want, so
    the LLM scorer decides). Otherwise a family is blocked unless one of the
    terms mentions it, either by one of its target words or by one of its
    title hints ("Accountant" opens finance)."""
    text = " ".join(t for t in target_terms if t).lower().strip()
    if not text:
        return frozenset()
    blocked: set[str] = set()
    for family, hints in _TITLE_FAMILIES.items():
        words = _FAMILY_TARGET_WORDS.get(family, ())
        opened = any(_term_in(w, text) for w in words) or any(
            _term_in(h.strip(), text) for h in hints
        )
        if not opened:
            blocked.add(family)
    return frozenset(blocked)


def title_prefilter(target_terms: Iterable[str | None]):
    """Return a `keep(title) -> bool` built from the user's target role.

    A cheap, LLM-free pre-filter: drops titles in job families the user
    hasn't asked for, keeps everything else (including titles no family
    recognises — the scorer judges those)."""
    blocked = blocked_families(target_terms)
    hints = tuple(h for fam in blocked for h in _TITLE_FAMILIES[fam])

    def keep(title: str) -> bool:
        if not title or not hints:
            return True
        low = title.lower()
        return not any(h in low for h in hints)

    return keep


def user_target_terms(user: "User") -> list[str]:
    """What the user is looking for: desired role first, then queries."""
    terms: list[str] = []
    role = (user.get("desired_role") or "").strip()
    if role:
        terms.append(role)
    terms.extend(q for q in (user.get("queries") or []) if q)
    return terms


def _staffam_url_ok(href: str) -> str | None:
    if not href or href.startswith("#"):
        return None
    full = urljoin(STAFFAM_BASE, href)
    p = urlparse(full)
    if "staff.am" not in p.netloc:
        return None
    path = p.path or ""
    if "/company/" in path:
        return None
    if not re.search(r"/(?:en|hy)/jobs/[^/]+/.+", path):
        return None
    return clean_url(f"{p.scheme}://{p.netloc}{path}")


def _staffam_parse_card(card) -> tuple[str | None, str | None]:
    """Return (company, location) for a staff.am job card."""
    company: str | None = None
    for link in card.select('a[href*="/company/"]'):
        company = (link.get_text() or "").strip() or None
        if company:
            break

    location: str | None = None
    text = card.get_text(" ", strip=True).lower()
    for city in ("yerevan", "gyumri", "vanadzor", "remote"):
        if city in text:
            location = city.title() if city != "remote" else "Remote"
            break
    return company, location or "Armenia"


def _staffam_list_page(client: httpx.Client, page: int) -> list[RawJob]:
    # NOTE: staff.am's `?search=` param is a no-op for guest requests — the
    # category UI is JS-only. We just fetch the firehose and filter by title
    # keywords later. Cheaper and more accurate than guessing search terms.
    params = {"page": str(page)} if page > 1 else None
    r = client.get(STAFFAM_BASE, params=params)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")

    seen: set[str] = set()
    out: list[RawJob] = []
    for a in soup.select('a[href*="/jobs/"]'):
        url = _staffam_url_ok(a.get("href") or "")
        if not url or url in seen:
            continue
        title = (a.get_text() or "").strip()
        if len(title) < 3:
            continue
        seen.add(url)
        card = a.find_parent(["article", "div", "li"])
        company, location = _staffam_parse_card(card) if card else (None, "Armenia")
        out.append(RawJob(
            url=url,
            source="staff_am",
            title=title,
            company=company,
            location=location,
            description=None,
            salary=None,
            recruiter_email=None,
        ))
    return out


# staff.am detail pages are JS-rendered from an embedded JSON blob; both
# the apply relay ("<slug>@e.staff.am") and the job description live there
# and never appear in the server-side HTML. Parsing the blob is the
# difference between ~0% and ~100% email coverage on this source.
# The field was "hr_mail" until 2026-11, then became "hrMail" inside the
# Next.js flight payload (a JS string literal, so its quotes are escaped).
_STAFFAM_HR_MAIL_RE = re.compile(r'"(?:hr_mail|hrMail)"\s*:\s*"([^"\\]+)"')
# Next.js streams page data as self.__next_f.push([1,"<escaped JSON>"]).
_NEXT_FLIGHT_RE = re.compile(r'self\.__next_f\.push\(\[1,\s*"((?:[^"\\]|\\.)*)"\]\)')
# "Apply on company website" jobs link out through staff.am with the
# employer's own form in originUrl.
_STAFFAM_ORIGIN_URL_RE = re.compile(r'add-cv-submits\?[^"\'<>]*?originUrl=([^&"\'<>]+)')


def _next_flight_text(page_html: str) -> str:
    """The decoded Next.js flight payload of a page, or "" if none."""
    import json as _json

    parts: list[str] = []
    for m in _NEXT_FLIGHT_RE.finditer(page_html):
        try:
            parts.append(_json.loads(f'"{m.group(1)}"'))
        except ValueError:
            continue
    return "".join(parts)


def _staffam_external_apply_url(page_html: str) -> str | None:
    """The employer's own application form for an "Apply on company
    website" job, or None."""
    m = _STAFFAM_ORIGIN_URL_RE.search(page_html.replace("&amp;", "&"))
    if not m:
        return None
    url = unquote(m.group(1)).strip()
    return url if url.startswith(("http://", "https://")) else None
# First "description" in the blob is the main job's (relJobs come later).
# `(?:[^"\\]|\\.)*` walks over escaped quotes inside the JSON string.
_STAFFAM_DESCRIPTION_RE = re.compile(r'"description"\s*:\s*"((?:[^"\\]|\\.)*)"')


def _staffam_json_description(page_html: str) -> str | None:
    m = _STAFFAM_DESCRIPTION_RE.search(page_html)
    if not m:
        return None
    import json as _json

    try:
        html_value = _json.loads(f'"{m.group(1)}"')  # decode \n, \", \uXXXX
    except ValueError:
        return None
    text = BeautifulSoup(html_value, "html.parser").get_text("\n", strip=True)
    return text[:8000] or None


def _staffam_enrich(client: httpx.Client, job: RawJob) -> RawJob:
    """Fetch the detail page so we have a description + recruiter email."""
    try:
        r = client.get(job["url"])
        r.raise_for_status()
    except Exception as e:
        log.warning("staff.am detail fetch failed for %s: %s", job["url"], e)
        return job
    soup = BeautifulSoup(r.text, "html.parser")
    box = (
        soup.select_one(".job-list-detail")
        or soup.select_one(".job-description")
        or soup.select_one(".job-details-info")
    )
    description = box.get_text("\n", strip=True) if box else None
    # The CSS selectors above stopped matching when staff.am moved to a
    # JS-rendered page (2026-06); the JSON blob is now the primary path.
    flight = _next_flight_text(r.text)
    description = (
        description
        or _staffam_json_description(r.text)
        or (_staffam_json_description(flight) if flight else None)
    )

    email: str | None = None
    m = _STAFFAM_HR_MAIL_RE.search(r.text) or (
        _STAFFAM_HR_MAIL_RE.search(flight) if flight else None
    )
    if m:
        candidate = m.group(1).strip().lower()
        if EMAIL_RE.fullmatch(candidate):
            email = candidate
    email = email or email_from_mailto(soup) or extract_email(description)
    out: RawJob = {**job, "description": description, "recruiter_email": email}
    if not email:
        external = _staffam_external_apply_url(r.text)
        if external:
            out["apply_url"] = external
    return out


# staff.am has ~1,000 open jobs (2026-12) spread over a few dozen pages. Past the last page it keeps
# serving the same "hot jobs" carousel, so we stop as soon as a page adds
# no new URLs. The cap is only a safety net.
STAFFAM_MAX_PAGES = 80

# Discovery runs once per user in the same process. The listing firehose
# and the detail pages are the same for everyone, so we cache them for a
# while: the second user of a cron run costs staff.am zero requests.
_STAFFAM_CACHE_TTL = 45 * 60  # seconds
_staffam_listing_cache: tuple[float, list[RawJob]] | None = None
_staffam_detail_cache: dict[str, tuple[float, RawJob]] = {}


def _staffam_firehose(client: httpx.Client, max_pages: int) -> list[RawJob]:
    """Every listing on staff.am, walking pages until nothing new appears."""
    global _staffam_listing_cache
    now = time.monotonic()
    if _staffam_listing_cache and now - _staffam_listing_cache[0] < _STAFFAM_CACHE_TTL:
        return list(_staffam_listing_cache[1])
    listings: dict[str, RawJob] = {}
    pages_read = 0
    for page in range(1, max_pages + 1):
        try:
            page_jobs = _staffam_list_page(client, page)
        except httpx.HTTPError as e:
            log.warning("staff.am page %d failed: %s", page, e)
            break
        pages_read = page
        added = 0
        for j in page_jobs:
            if j["url"] not in listings:
                listings[j["url"]] = j
                added += 1
        if added == 0:
            break
    log.info("staff.am: %d listings over %d pages", len(listings), pages_read)
    out = list(listings.values())
    if out:
        _staffam_listing_cache = (now, out)
    return list(out)


def _staffam_enrich_cached(client: httpx.Client, job: RawJob) -> RawJob:
    now = time.monotonic()
    hit = _staffam_detail_cache.get(job["url"])
    if hit and now - hit[0] < _STAFFAM_CACHE_TTL:
        return {**job, "description": hit[1]["description"], "recruiter_email": hit[1]["recruiter_email"]}
    enriched = _staffam_enrich(client, job)
    if enriched.get("description"):
        _staffam_detail_cache[job["url"]] = (now, enriched)
    return enriched


def _reset_staffam_cache() -> None:
    """For tests."""
    global _staffam_listing_cache, _ijobam_cache
    _staffam_listing_cache = None
    _ijobam_cache = None
    _staffam_detail_cache.clear()


def discover_staffam(
    _queries: Iterable[str],
    *,
    keep_title: Callable[[str], bool] | None = None,
    max_pages: int = STAFFAM_MAX_PAGES,
    enrich_top: int = 60,
) -> list[RawJob]:
    """Read the whole staff.am board and keep the titles this user wants.

    `_queries` is unused — staff.am's `?search=` is a no-op for guests, so
    we walk the main feed and filter by `keep_title` (built from the user's
    target role by `title_prefilter`). Without one, every listing is kept.
    """
    keep = keep_title or (lambda _t: True)
    headers = {"User-Agent": USER_AGENT}
    with httpx.Client(timeout=STAFFAM_TIMEOUT, headers=headers, follow_redirects=True) as client:
        firehose = _staffam_firehose(client, max_pages)
        listings = {j["url"]: j for j in firehose if keep(j["title"])}
        skipped = len(firehose) - len(listings)
        to_enrich = list(listings.values())[:enrich_top]
        for j in to_enrich:
            listings[j["url"]] = _staffam_enrich_cached(client, j)
    log.info(
        "staff.am: %d candidate listings (%d enriched, %d filtered by target role)",
        len(listings), len(to_enrich), skipped,
    )
    return list(listings.values())


# ---------------------------------------------------------------------------
# job.am (RSS feed — much cleaner than scraping their JS-rendered HTML)
# ---------------------------------------------------------------------------

JOBAM_FEED = "https://job.am/api/jobs/feed/"


def discover_jobam(*, keep_title: Callable[[str], bool] | None = None, limit: int = 60) -> list[RawJob]:
    """Parse job.am's public RSS feed. Each item is one vacancy.

    The feed is the cheapest source we have: no JS rendering, no rate limit
    in practice, and bilingual titles. We drop obvious non-tech listings
    via the same heuristic as staff.am.
    """
    headers = {"User-Agent": USER_AGENT}
    try:
        with httpx.Client(timeout=STAFFAM_TIMEOUT, headers=headers, follow_redirects=True) as client:
            r = client.get(JOBAM_FEED)
            r.raise_for_status()
    except httpx.HTTPError as e:
        log.warning("job.am feed fetch failed: %s", e)
        return []

    # html.parser handles RSS items fine and avoids requiring lxml.
    soup = BeautifulSoup(r.text, "html.parser")
    keep = keep_title or (lambda _t: True)
    out: list[RawJob] = []
    skipped_non_tech = 0
    for item in soup.find_all("item")[:limit * 2]:
        title_el = item.find("title")
        link_el = item.find("link")
        if not title_el or not link_el:
            continue
        title = (title_el.get_text() or "").strip()
        # In some BS4 parsers `<link>` is treated as an empty tag whose URL
        # ends up in the tag *tail* rather than .text. Fall back to next_sibling.
        url_text = (link_el.get_text() or "").strip()
        if not url_text:
            nxt = link_el.next_sibling
            url_text = (str(nxt).strip() if nxt else "")
        if not title or not url_text:
            continue
        if not keep(title):
            skipped_non_tech += 1
            continue
        author_el = item.find("author")
        company = (author_el.get_text() or "").strip() if author_el else None
        # Parse the description HTML once: mailto links must be checked
        # BEFORE tag-stripping (get_text drops href attributes).
        desc_el = item.find("description")
        desc_html = desc_el.get_text() if desc_el else None
        desc_soup = BeautifulSoup(desc_html, "html.parser") if desc_html else None
        desc = desc_soup.get_text("\n", strip=True) if desc_soup else None
        email = email_from_mailto(desc_soup) or extract_email(desc)
        out.append(RawJob(
            url=clean_url(url_text),
            source="job_am",
            title=title,
            company=company,
            location="Armenia",
            description=desc[:8000] if desc else None,
            salary=None,
            recruiter_email=email,
        ))
        if len(out) >= limit:
            break
    log.info("job.am: %d listings (%d filtered by target role)", len(out), skipped_non_tech)
    return out


# ---------------------------------------------------------------------------
# ijob.am (WordPress job board with a public REST API, all professions)
# ---------------------------------------------------------------------------

IJOBAM_API = "https://ijob.am/wp-json/wp/v2/job-listings"
_IJOBAM_FIELDS = "id,link,title,content,meta,date"
_ijobam_cache: tuple[float, list[RawJob]] | None = None


def _ijobam_item(item: dict) -> RawJob | None:
    post_id = item.get("id")
    title_html = ((item.get("title") or {}).get("rendered") or "").strip()
    if not post_id or not title_html:
        return None
    title = BeautifulSoup(title_html, "html.parser").get_text(" ", strip=True)
    meta = item.get("meta") or {}
    if meta.get("_filled"):
        return None
    content_html = (item.get("content") or {}).get("rendered") or ""
    content_soup = BeautifulSoup(content_html, "html.parser") if content_html else None
    desc = content_soup.get_text("\n", strip=True) if content_soup else None
    url = ijob_url(post_id)
    email = email_from_mailto(content_soup) or extract_email(desc)
    return RawJob(
        url=url,
        source="ijob_am",
        title=title[:200],
        company=(meta.get("_company_name") or "").strip() or None,
        location=(meta.get("_job_location") or "").strip() or "Armenia",
        description=desc[:8000] if desc else None,
        salary=None,
        recruiter_email=email,
        apply_url=None if email else (item.get("link") or url),
    )


def discover_ijobam(
    *, keep_title: Callable[[str], bool] | None = None, max_pages: int = 3,
) -> list[RawJob]:
    """Newest ijob.am vacancies through WordPress's public REST API.

    iJob.am aggregates most Armenian boards (~100 new jobs a week), and its
    robots.txt allows everything. 100 per page, newest first; 3 pages is
    about three weeks. Cached across users like staff.am."""
    global _ijobam_cache
    keep = keep_title or (lambda _t: True)
    now = time.monotonic()
    if _ijobam_cache and now - _ijobam_cache[0] < _STAFFAM_CACHE_TTL:
        all_jobs = list(_ijobam_cache[1])
    else:
        all_jobs = []
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        with httpx.Client(timeout=STAFFAM_TIMEOUT, headers=headers, follow_redirects=True) as client:
            for page in range(1, max_pages + 1):
                try:
                    r = client.get(IJOBAM_API, params={
                        "per_page": "100", "page": str(page), "_fields": _IJOBAM_FIELDS,
                    })
                    if r.status_code == 400:  # past the last page
                        break
                    r.raise_for_status()
                    items = r.json()
                except (httpx.HTTPError, ValueError) as e:
                    log.warning("ijob.am page %d failed: %s", page, e)
                    break
                if not isinstance(items, list) or not items:
                    break
                for it in items:
                    j = _ijobam_item(it) if isinstance(it, dict) else None
                    if j:
                        all_jobs.append(j)
        if all_jobs:
            _ijobam_cache = (now, list(all_jobs))
    out = [j for j in all_jobs if keep(j["title"])]
    log.info("ijob.am: %d listings (%d filtered by target role)", len(out), len(all_jobs) - len(out))
    return out


# ---------------------------------------------------------------------------
# myjob.am (classic HTML, .shortJobContainer cards)
# ---------------------------------------------------------------------------

MYJOB_BASE = "https://www.myjob.am/"


def _myjob_parse_card(a) -> RawJob | None:
    href = a.get("href") or ""
    if not href or "Announcement.aspx" not in href:
        return None
    url = clean_url(urljoin(MYJOB_BASE, href))
    title_el = a.select_one(".shortJobPosition")
    company_el = a.select_one(".shortJobCompany")
    addr_el = a.select_one(".shortJobAddress")
    if not title_el:
        return None
    title = (title_el.get_text() or "").strip()
    if not title:
        return None
    return RawJob(
        url=url,
        source="myjob_am",
        title=title,
        company=(company_el.get_text() or "").strip() if company_el else None,
        location=(addr_el.get_text() or "").strip() if addr_el else "Armenia",
        description=None,
        salary=None,
        recruiter_email=None,
    )


def _myjob_enrich(client: httpx.Client, job: RawJob) -> RawJob:
    try:
        r = client.get(job["url"])
        r.raise_for_status()
    except Exception as e:
        log.warning("myjob.am detail fetch failed for %s: %s", job["url"], e)
        return job
    soup = BeautifulSoup(r.text, "html.parser")
    # The detail page uses ASP.NET ids; the main job body is consistently
    # inside one of these containers. We fall back to the whole document
    # text if neither is found, then clip.
    box = (
        soup.select_one("#MainContentPlaceHolder_jobContainer")
        or soup.select_one(".jobContainer")
        or soup.select_one("#MainContentPlaceHolder_jobPageContainer")
    )
    description = box.get_text("\n", strip=True) if box else None
    email = email_from_mailto(soup) or extract_email(description)
    return {**job, "description": description, "recruiter_email": email}


def discover_myjobam(*, keep_title: Callable[[str], bool] | None = None, enrich_top: int = 25) -> list[RawJob]:
    keep = keep_title or (lambda _t: True)
    headers = {"User-Agent": USER_AGENT}
    out: dict[str, RawJob] = {}
    skipped_non_tech = 0
    with httpx.Client(timeout=STAFFAM_TIMEOUT, headers=headers, follow_redirects=True) as client:
        try:
            r = client.get(MYJOB_BASE)
            r.raise_for_status()
        except httpx.HTTPError as e:
            log.warning("myjob.am fetch failed: %s", e)
            return []
        soup = BeautifulSoup(r.text, "html.parser")
        for a in soup.select('a[href*="Announcement.aspx"]'):
            j = _myjob_parse_card(a)
            if not j:
                continue
            if not keep(j["title"]):
                skipped_non_tech += 1
                continue
            out.setdefault(j["url"], j)

        to_enrich = list(out.values())[:enrich_top]
        for j in to_enrich:
            out[j["url"]] = _myjob_enrich(client, j)
    log.info(
        "myjob.am: %d listings (%d enriched, %d filtered by target role)",
        len(out), len(to_enrich), skipped_non_tech,
    )
    return list(out.values())


# ---------------------------------------------------------------------------
# LinkedIn (via python-jobspy)
# ---------------------------------------------------------------------------

def _format_salary(min_amt, max_amt, interval, currency) -> str | None:
    def f(x) -> int | None:
        try:
            v = float(x)
            return None if math.isnan(v) else int(v)
        except (TypeError, ValueError):
            return None
    lo, hi = f(min_amt), f(max_amt)
    if lo is None and hi is None:
        return None
    cur = (str(currency) if currency else "").strip()
    cur = "" if cur == "nan" else cur
    if lo is not None and hi is not None:
        out = f"{cur}{lo:,}-{cur}{hi:,}"
    else:
        out = f"{cur}{(lo or hi):,}"
    iv = (str(interval) if interval else "").strip()
    if iv and iv != "nan":
        out += f"/{iv}"
    return out


def _coalesce_str(v) -> str | None:
    if v is None:
        return None
    s = str(v).strip()
    if not s or s.lower() == "nan":
        return None
    return s


_jobspy_patched = False


def _patch_jobspy_country_tolerance() -> None:
    """jobspy's `Country` enum has no entry for many countries (Armenia
    included). When a LinkedIn job card's displayed location is 3-part
    ("Yerevan, Yerevan, Armenia"), the scraper calls
    `Country.from_string("armenia")`, which raises — and that exception
    isn't caught per-job, it kills the *entire page fetch*
    (jobspy/linkedin/__init__.py re-raises as LinkedInException). In
    practice this means any LinkedIn search that surfaces even one
    Armenia-based listing returns zero results for that whole query.

    Patch `Country.from_string` to fall back to WORLDWIDE on an unknown
    country instead of raising — the same fallback jobspy's own code
    already uses for 2-part (city, country) locations."""
    global _jobspy_patched
    if _jobspy_patched:
        return
    from jobspy.model import Country  # type: ignore[import-not-found]

    if not hasattr(Country, "from_string"):
        # python-jobspy >= 1.5 dropped Country.from_string and keeps 3-part
        # locations as plain strings, so the bug is gone upstream. Without
        # this guard the patch itself raised and took discovery down.
        _jobspy_patched = True
        return
    _original = Country.from_string.__func__

    @classmethod
    def _lenient_from_string(cls, country_str: str):
        try:
            return _original(cls, country_str)
        except ValueError:
            log.debug("jobspy: unknown country %r in a listing, defaulting to worldwide", country_str)
            return cls.WORLDWIDE

    Country.from_string = _lenient_from_string
    _jobspy_patched = True


def discover_linkedin(
    queries: Iterable[str],
    locations: Iterable[str],
    *,
    limit: int,
    hours_old: int = 168,
) -> list[RawJob]:
    """Pull LinkedIn jobs via python-jobspy. Capped to `limit` results."""
    if limit <= 0:
        return []
    try:
        from jobspy import scrape_jobs  # type: ignore[import-not-found]
    except ImportError:
        log.warning("python-jobspy not installed; skipping LinkedIn discovery")
        return []
    _patch_jobspy_country_tolerance()

    queries = list(queries)
    locations = list(locations) or ["Remote"]
    if not queries:
        return []

    # Distribute the budget across (query, location) cells.
    per_cell = max(1, limit // max(1, len(queries) * len(locations)))

    out: dict[str, RawJob] = {}
    for q in queries:
        for loc in locations:
            try:
                df = scrape_jobs(
                    site_name=["linkedin"],
                    search_term=q,
                    location=loc,
                    results_wanted=per_cell,
                    hours_old=hours_old,
                    description_format="markdown",
                    country_indeed="worldwide",
                    linkedin_fetch_description=True,
                    verbose=0,
                )
            except Exception as e:
                msg = str(e).lower()
                # jobspy rejects locations it doesn't recognise as supported
                # countries (e.g. "Armenia"). That's expected, not a bug — log
                # quietly and move on.
                if "invalid country string" in msg:
                    log.debug("linkedin: skipping unsupported loc=%r", loc)
                else:
                    log.warning("linkedin: query=%r loc=%r failed: %s", q, loc, e)
                continue

            for _, row in df.iterrows():
                url = clean_url(_coalesce_str(row.get("job_url")) or "")
                if not url or url in out:
                    continue
                description = _coalesce_str(row.get("description"))
                location_str = _coalesce_str(row.get("location"))
                if row.get("is_remote") and location_str:
                    location_str = f"{location_str} (Remote)"
                elif row.get("is_remote"):
                    location_str = "Remote"
                out[url] = RawJob(
                    url=url,
                    source="linkedin",
                    title=_coalesce_str(row.get("title")) or "(untitled)",
                    company=_coalesce_str(row.get("company")),
                    location=location_str,
                    description=description,
                    salary=_format_salary(
                        row.get("min_amount"), row.get("max_amount"),
                        row.get("interval"), row.get("currency"),
                    ),
                    recruiter_email=extract_email(description),
                )
                if len(out) >= limit:
                    break
            if len(out) >= limit:
                break
        if len(out) >= limit:
            break

    log.info("linkedin: %d jobs (cap=%d)", len(out), limit)
    return list(out.values())


# ---------------------------------------------------------------------------
# Telegram channels
# ---------------------------------------------------------------------------

# Channels every user is subscribed to, always. /channels can only add
# extras on top — these can never be removed. Each one was checked to have
# a public t.me/s/ preview (2026-12-08); djinni_jobs_bot was dropped because
# it is a bot with no public feed and never yielded anything.
DEFAULT_TELEGRAM_CHANNELS: tuple[str, ...] = (
    "staffam",
    # iJob.am reposts listings from most Armenian boards, all professions
    # (iJobAm: daily digests per category; iJobAm_IT: one post per IT job).
    "iJobAm",
    "iJobAm_IT",
    "bestjobinarmenia",
    "vgrecruitingit",
    "Gortsiam",
)


def _tg_username(raw: str) -> str:
    s = (raw or "").strip().lstrip("@")
    s = re.sub(r"^https?://t\.me/(s/)?", "", s, flags=re.I)
    return s.split("/")[0].split("?")[0]


def _tg_keyword_match(text: str, keywords: list[str]) -> bool:
    if not keywords:
        return True
    low = text.lower()
    return any(k.lower() in low for k in keywords if k)


# iJob.am posts link each vacancy as https://ijob.am/?p=<id> (with the
# query string HTML-escaped twice, hence the loose match). We use that URL
# as the job's identity so the same vacancy from the digest channel, the IT
# channel and the ijob.am API collapses into one row.
_IJOB_JOB_LINK_RE = re.compile(r"ijob\.am/\?p=(\d+)")
_IJOB_ID_LINE_RE = re.compile(r"🆔\s*(\d{5,})")
_IJOB_CHANNELS = frozenset({"ijobam", "ijobam_it"})


def ijob_url(post_id: str | int) -> str:
    return f"https://ijob.am/?p={post_id}"


def _ijob_digest_jobs(text_el, post_url: str) -> list[RawJob]:
    """Split an iJob.am digest post ("🗂 #Category · N new jobs", then
    "💼 <title> / 🏢 <company>" blocks) into one RawJob per vacancy."""
    out: list[RawJob] = []
    anchors = text_el.select("a[href]")
    for i, a in enumerate(anchors):
        m = _IJOB_JOB_LINK_RE.search(a.get("href") or "")
        if not m or "utm_content=company" in (a.get("href") or ""):
            continue
        title = a.get_text(" ", strip=True).lstrip("💼").strip()
        if not title:
            continue
        company = None
        nxt = anchors[i + 1] if i + 1 < len(anchors) else None
        if nxt is not None and "/companies/" in (nxt.get("href") or ""):
            company = nxt.get_text(" ", strip=True) or None
        url = ijob_url(m.group(1))
        out.append(RawJob(
            url=url,
            source="telegram",
            title=title[:200],
            company=company,
            location="Armenia",
            description=f"{title}\n{company or ''}\n(via iJob.am Telegram: {post_url})".strip(),
            salary=None,
            recruiter_email=None,
            apply_url=url,
        ))
    return out


def _tg_parse_page(html: str) -> list[RawJob]:
    soup = BeautifulSoup(html, "html.parser")
    out: list[RawJob] = []
    for msg in soup.select(".tgme_widget_message"):
        channel = (msg.get("data-post") or "").split("/", 1)[0].lower()
        date_a = msg.select_one("a.tgme_widget_message_date")
        if not date_a or not date_a.get("href"):
            continue
        href = date_a["href"].strip()
        if not href.startswith("http"):
            href = urljoin("https://t.me/", href)
        p = urlparse(href)
        if "t.me" not in p.netloc:
            continue
        text_el = msg.select_one(".tgme_widget_message_text")
        raw = text_el.get_text("\n", strip=True) if text_el else ""
        if len(raw) < 20:
            continue
        if channel in _IJOB_CHANNELS:
            digest = _ijob_digest_jobs(text_el, clean_url(href))
            if digest:
                out.extend(digest)
                continue
            id_match = _IJOB_ID_LINE_RE.search(raw)
            if not id_match:
                continue  # exchange rates, promos: not a vacancy
            lines = [ln.strip() for ln in raw.split("\n") if ln.strip()]
            url = ijob_url(id_match.group(1))
            out.append(RawJob(
                url=url,
                source="telegram",
                title=lines[0][:200],
                company=lines[1][:200] if len(lines) > 1 else None,
                location="Armenia",
                description=raw[:8000],
                salary=None,
                recruiter_email=email_from_mailto(text_el) or extract_email(raw),
                apply_url=url,
            ))
            continue
        title = raw.split("\n", 1)[0].strip()[:200] or f"Post {href.rsplit('/', 1)[-1]}"
        email = email_from_mailto(text_el) or extract_email(raw)
        apply_url = None if email else apply_url_from_links(text_el)
        out.append(RawJob(
            url=clean_url(href),
            source="telegram",
            title=title,
            company=None,
            location="Telegram",
            description=raw[:8000],
            salary=None,
            recruiter_email=email,
            apply_url=apply_url,
        ))
    return out


def merged_channels(user_channels: Iterable[str]) -> list[str]:
    """Default channels first, then user extras — deduped by username."""
    out: list[str] = []
    seen: set[str] = set()
    for ch in (*DEFAULT_TELEGRAM_CHANNELS, *user_channels):
        name = _tg_username(ch).lower()
        if name and name not in seen:
            seen.add(name)
            out.append(_tg_username(ch))
    return out


def discover_telegram(
    channels: Iterable[str],
    *,
    keywords: list[str] | None = None,
    max_pages: int = 2,
) -> list[RawJob]:
    out: dict[str, RawJob] = {}
    headers = {"User-Agent": USER_AGENT}
    keywords = keywords or []
    with httpx.Client(timeout=STAFFAM_TIMEOUT, headers=headers, follow_redirects=True) as client:
        for ch in channels:
            user = _tg_username(ch)
            if not user:
                continue
            before: str | None = None
            for _ in range(max(1, max_pages)):
                try:
                    r = client.get(
                        f"https://t.me/s/{user}",
                        params={"before": before} if before else None,
                    )
                    r.raise_for_status()
                except httpx.HTTPError as e:
                    log.warning("telegram @%s fetch failed: %s", user, e)
                    break
                page = _tg_parse_page(r.text)
                if not page:
                    break
                for j in page:
                    if j["url"] in out:
                        continue
                    if not _tg_keyword_match(j["description"] or "", keywords):
                        continue
                    out[j["url"]] = j
                # Find the lowest message id to paginate further back.
                ids = [
                    int(m.get("data-post", "0/0").split("/")[-1])
                    for m in BeautifulSoup(r.text, "html.parser").select(".tgme_widget_message[data-post]")
                    if m.get("data-post", "0/0").split("/")[-1].isdigit()
                ]
                if not ids:
                    break
                nxt = str(min(ids))
                if nxt == before:
                    break
                before = nxt
    log.info("telegram: %d posts across %d channels", len(out), len(list(channels)))
    return list(out.values())


# ---------------------------------------------------------------------------
# Per-user orchestrator
# ---------------------------------------------------------------------------

def _email_stats(jobs: list[RawJob]) -> dict[str, int]:
    """Email-extraction counters for one source. The rate is computed over
    jobs that actually have a description (un-enriched listings can't have
    an email by construction and would drown the signal)."""
    with_desc = [j for j in jobs if j["description"]]
    return {
        "with_description": len(with_desc),
        "with_email": sum(1 for j in with_desc if j["recruiter_email"]),
    }


# Below this rate on staff.am something is broken (the hr_mail relay is on
# ~every detail page) — most likely they changed the embedded JSON. The
# alarm makes that visible within one pipeline run instead of weeks later.
_STAFFAM_EMAIL_RATE_ALARM = 0.5


def _persist(user_id: int, jobs: Iterable[RawJob]) -> tuple[int, int]:
    """Returns (new, updated)."""
    new = updated = 0
    for j in jobs:
        _, inserted = db.upsert_job(
            user_id,
            url=j["url"],
            source=j["source"],
            title=j["title"],
            company=j["company"],
            location=j["location"],
            description=j["description"],
            salary=j["salary"],
            recruiter_email=j["recruiter_email"],
            apply_url=j.get("apply_url"),
        )
        if inserted:
            new += 1
        else:
            updated += 1
    return new, updated


def discover_for_user(user: "User") -> dict[str, dict[str, int]]:
    """Run all sources for one user. Returns per-source counts."""
    result: dict[str, dict[str, int]] = {}
    keep_title = title_prefilter(user_target_terms(user))

    # 1) staff.am — Armenia-first, always run.
    staffam = discover_staffam(user["queries"], keep_title=keep_title)
    n, u = _persist(user["id"], staffam)
    result["staff_am"] = {"discovered": len(staffam), "new": n, "updated": u, **_email_stats(staffam)}

    # P0 alarm: staff.am email coverage collapsing means the hr_mail JSON
    # changed shape — applies silently degrade to deep-link without this.
    st = result["staff_am"]
    if st["with_description"] >= 5:
        rate = st["with_email"] / st["with_description"]
        if rate < _STAFFAM_EMAIL_RATE_ALARM:
            log.error(
                "ALARM staff.am email extraction rate %.0f%% (%d/%d) — "
                "check _STAFFAM_HR_MAIL_RE against a live detail page",
                rate * 100, st["with_email"], st["with_description"],
            )

    # 1b) job.am — bilingual RSS feed, cheap.
    try:
        jobam = discover_jobam(keep_title=keep_title)
    except Exception as e:
        log.warning("job.am discovery failed: %s", e)
        jobam = []
    n, u = _persist(user["id"], jobam)
    result["job_am"] = {"discovered": len(jobam), "new": n, "updated": u, **_email_stats(jobam)}

    # 1c) myjob.am — classic HTML board, mostly Yerevan IT.
    try:
        myjob = discover_myjobam(keep_title=keep_title)
    except Exception as e:
        log.warning("myjob.am discovery failed: %s", e)
        myjob = []
    n, u = _persist(user["id"], myjob)
    result["myjob_am"] = {"discovered": len(myjob), "new": n, "updated": u, **_email_stats(myjob)}

    # 1d) ijob.am — aggregator with a public JSON API, every profession.
    try:
        ijob = discover_ijobam(keep_title=keep_title)
    except Exception as e:
        log.warning("ijob.am discovery failed: %s", e)
        ijob = []
    n, u = _persist(user["id"], ijob)
    result["ijob_am"] = {"discovered": len(ijob), "new": n, "updated": u, **_email_stats(ijob)}

    # 2) LinkedIn — a default source that always runs. Capped to
    # floor(local_pool * worldwide_ratio), bounded [5, 20] so a low ratio
    # (or an empty local pool) can't switch LinkedIn off entirely.
    local_pool = len(staffam) + len(jobam) + len(myjob) + len(ijob)
    cap = min(20, max(5, math.floor(local_pool * user["worldwide_ratio"])))
    linkedin = discover_linkedin(
        user["queries"],
        user["locations"] or ["Remote"],
        limit=cap,
    )
    n, u = _persist(user["id"], linkedin)
    result["linkedin"] = {"discovered": len(linkedin), "new": n, "updated": u, "cap": cap, **_email_stats(linkedin)}

    # 3) Telegram channels — defaults always on, user extras on top.
    tg = discover_telegram(
        merged_channels(user["telegram_channels"]),
        keywords=user["queries"],
    )
    n, u = _persist(user["id"], tg)
    result["telegram"] = {"discovered": len(tg), "new": n, "updated": u, **_email_stats(tg)}

    total_new = sum(r.get("new", 0) for r in result.values())
    log.info("user %d: discovery complete, %d new jobs", user["id"], total_new)

    # Persist per-source email-extraction rates — the first KPI of the
    # funnel (applies can only reach humans if these stay healthy).
    detail = " ".join(
        f"{src}={c['with_email']}/{c['with_description']}"
        for src, c in result.items()
    )
    try:
        db.log_run(user["id"], "discovery_emails", "ok", detail)
    except Exception:
        log.exception("email-rate log_run failed")
    return result
