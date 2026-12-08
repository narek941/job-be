"""Apply channels: Gmail send-only, daily cap, Telegram assisted apply,
and the "did they reply?" prompt."""

from __future__ import annotations

from urllib.parse import parse_qs, urlparse

import pytest

from jobfox import apply as apply_mod
from jobfox import bot, gmail_api, reply_tracking
from jobfox.apply import ApplyResult
from jobfox.discovery import extract_telegram_handle


def test_scopes_are_send_only() -> None:
    joined = " ".join(gmail_api.SCOPES)
    assert "gmail.send" in joined
    for restricted in ("gmail.compose", "gmail.readonly", "gmail.metadata", "gmail.modify"):
        assert restricted not in joined


def test_build_mime_sets_reply_to_and_attaches_cv() -> None:
    raw = gmail_api._build_mime(
        to="slug@e.staff.am", from_addr="me@gmail.com", subject="S", body="B",
        cv_pdf=b"%PDF-1.4", cv_filename="cv.pdf", reply_to="me@gmail.com",
    ).decode()
    assert "To: slug@e.staff.am" in raw
    assert "Reply-To: me@gmail.com" in raw
    assert 'filename="cv.pdf"' in raw


# --- Telegram handle extraction ----------------------------------------------

def test_extract_telegram_handle_prefers_cv_context() -> None:
    text = "Join @iJobAm for more. Send your CV to @hr_acme please"
    assert extract_telegram_handle(text) == "hr_acme"


def test_extract_telegram_handle_skips_bots_channels_and_emails() -> None:
    assert extract_telegram_handle("Contact @careers_bot") is None
    assert extract_telegram_handle("Mail hr@acme.com") is None
    assert extract_telegram_handle("via @some_channel", exclude=["some_channel"]) is None
    assert extract_telegram_handle("see https://t.me/staffam/123") is None
    assert extract_telegram_handle("Резюме: t.me/anna_hr") == "anna_hr"


# --- apply routing ------------------------------------------------------------

class _FakeDb:
    def __init__(self, sends_today: int = 0) -> None:
        self.sends_today = sends_today
        self.queries: list[str] = []
        self.events: list[dict] = []
        self.user_updates: list[dict] = []

    def install(self, monkeypatch) -> None:
        d = apply_mod.db
        monkeypatch.setattr(d, "applies_this_week", lambda uid: 0)
        monkeypatch.setattr(d, "apply_quota", lambda tier: None)
        monkeypatch.setattr(d, "sends_last_24h", lambda uid: self.sends_today)
        monkeypatch.setattr(d, "query", self._query)
        monkeypatch.setattr(d, "update_job", lambda *a, **k: None)
        monkeypatch.setattr(d, "update_user", lambda uid, **k: self.user_updates.append(k))
        monkeypatch.setattr(d, "add_event", lambda jid, uid, t, p=None: self.events.append(p or {}))
        monkeypatch.setattr(d, "utcnow", lambda: "now")

    def _query(self, sql, params=None, fetch=None):
        self.queries.append(sql)
        return {"id": 42} if fetch == "one" else None


def _user(**kw) -> dict:
    base = dict(
        id=1, tier="free", name="Ani", email="ani@gmail.com",
        gmail_refresh_token="rt", gmail_address="ani@gmail.com",
        cv_pdf=b"%PDF", cv_pdf_filename="cv.pdf", portfolio_links=[],
    )
    base.update(kw)
    return base


def _job(**kw) -> dict:
    base = dict(
        id=7, title="Accountant", company="Acme", url="https://staff.am/en/jobs/x/y",
        cover_letter="I fit.", recruiter_email="acme-123@e.staff.am",
        description="", apply_url=None,
    )
    base.update(kw)
    return base


@pytest.fixture
def smtp_off(monkeypatch):
    class _S:
        smtp_configured = False
        google_client_id = "id.apps.googleusercontent.com"
        google_client_secret = "secret"
    monkeypatch.setattr(apply_mod, "settings", lambda: _S())


def test_gmail_send_for_staffam_relay(monkeypatch, smtp_off) -> None:
    fake = _FakeDb()
    fake.install(monkeypatch)
    sent: list[dict] = []
    monkeypatch.setattr(apply_mod.gmail_api, "send_message", lambda **kw: sent.append(kw) or "m1")

    res = apply_mod.apply_to_job(_user(), _job())

    assert res.outcome == "gmail_sent"
    assert sent[0]["to"] == "acme-123@e.staff.am"
    assert sent[0]["cv_pdf"] == b"%PDF"
    assert fake.events[-1] == {"outcome": "gmail_sent"}


def test_daily_cap_falls_back_to_assisted(monkeypatch, smtp_off) -> None:
    fake = _FakeDb(sends_today=apply_mod.GMAIL_DAILY_SEND_CAP)
    fake.install(monkeypatch)
    monkeypatch.setattr(apply_mod.gmail_api, "send_message", lambda **kw: pytest.fail("must not send"))

    res = apply_mod.apply_to_job(_user(), _job())

    assert res.outcome == "deep_link"
    assert res.gmail_cap_reached


def test_reauth_wipes_token_and_falls_back(monkeypatch, smtp_off) -> None:
    fake = _FakeDb()
    fake.install(monkeypatch)

    def boom(**kw):
        raise gmail_api.GmailReauthRequired("invalid_grant")

    monkeypatch.setattr(apply_mod.gmail_api, "send_message", boom)
    res = apply_mod.apply_to_job(_user(), _job())
    assert res.outcome == "deep_link"
    assert res.needs_gmail_reauth
    assert {"gmail_refresh_token": None} in fake.user_updates


def test_telegram_handle_routes_to_assisted_telegram(monkeypatch, smtp_off) -> None:
    fake = _FakeDb()
    fake.install(monkeypatch)
    job = _job(
        recruiter_email=None, url="https://t.me/bestjobinarmenia/123",
        description="Sales Agent. Send CV to @hr_redinvest",
    )
    res = apply_mod.apply_to_job(_user(), job)
    assert res.outcome == "deep_link"
    assert res.telegram_handle == "hr_redinvest"


# --- Telegram card ------------------------------------------------------------

def _capture(monkeypatch):
    sent: list[dict] = []
    docs: list[dict] = []
    monkeypatch.setattr(bot.telegram_api, "send_message",
                        lambda chat_id, text, **kw: sent.append({"text": text, **kw}))
    monkeypatch.setattr(bot.telegram_api, "send_document",
                        lambda chat_id, **kw: docs.append(kw))
    monkeypatch.setattr(bot.gmail_api, "gmail_link_url", lambda **kw: "https://mail.google.com/x")
    return sent, docs


def test_deep_link_card_offers_telegram_message_button(monkeypatch) -> None:
    sent, docs = _capture(monkeypatch)
    job = dict(_job(recruiter_email=None), source="telegram", location="Yerevan",
               salary=None, score=8, reason="fit")
    result = ApplyResult(
        outcome="deep_link", apply_id=1, to_email=None,
        subject="Application: Accountant — Acme",
        body="Hi Acme team,\n\nI have five years of accounting.\n\nBest,\nAni",
        telegram_handle="hr_acme",
    )
    bot.send_deep_link_card({"id": 1, "tg_chat_id": 5, "cv_pdf": b"%PDF", "cv_pdf_filename": "cv.pdf"},
                            job, result, chat_id=5)

    button = sent[0]["reply_markup"]["inline_keyboard"][0][0]
    assert button["text"] == "💬 Message @hr_acme"
    url = urlparse(button["url"])
    assert url.netloc == "t.me" and url.path == "/hr_acme"
    text = parse_qs(url.query)["text"][0]
    assert "Accountant — Acme" in text and "five years" in text
    assert "Apply on Telegram" in sent[0]["text"]
    assert docs[0]["caption"] == "📎 Forward this to @hr_acme."


def test_sent_note_mentions_gmail() -> None:
    r = ApplyResult(outcome="gmail_sent", apply_id=1, to_email="a@b.am", subject="s", body="b")
    assert "from your Gmail" in bot._sent_note(r)


# --- reply prompt -------------------------------------------------------------

def test_send_reply_prompts_marks_and_asks(monkeypatch) -> None:
    aps = [{"apply_id": 3, "job_id": 9, "tg_chat_id": 5, "company": "Acme_LLC",
            "title": "Accountant", "url": "https://x"}]
    marked: list[int] = []
    sent: list[dict] = []
    monkeypatch.setattr(reply_tracking.db, "list_applies_to_prompt", lambda **kw: aps)
    monkeypatch.setattr(reply_tracking.db, "mark_apply_prompted", marked.append)
    monkeypatch.setattr(reply_tracking.telegram_api, "send_message",
                        lambda chat_id, text, **kw: sent.append({"text": text, **kw}))

    assert reply_tracking.send_reply_prompts() == 1
    assert marked == [3]
    assert "Did Acme\\_LLC reply?" in sent[0]["text"]
    datas = [b.get("callback_data") for row in sent[0]["reply_markup"]["inline_keyboard"] for b in row]
    assert {"interview:9", "rejected:9", "offer:9", "noreply:9"} <= set(datas)
    assert "noreply" in bot._CALLBACKS


def test_missing_oauth_client_keeps_token_and_uses_assisted(monkeypatch) -> None:
    class _S:
        smtp_configured = False
        google_client_id = ""
        google_client_secret = ""
    monkeypatch.setattr(apply_mod, "settings", lambda: _S())
    fake = _FakeDb()
    fake.install(monkeypatch)
    monkeypatch.setattr(apply_mod.gmail_api, "send_message", lambda **kw: pytest.fail("must not send"))

    res = apply_mod.apply_to_job(_user(), _job())

    assert res.outcome == "deep_link"
    assert not res.needs_gmail_reauth
    assert fake.user_updates == []  # token not wiped
