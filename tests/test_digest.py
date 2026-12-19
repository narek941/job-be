from datetime import datetime, timedelta, timezone

import pytest

from jobfox import bot, digest
from jobfox.config import Settings

NOW = datetime(2026, 12, 19, 6, 0, tzinfo=timezone.utc)  # 10:00 in Yerevan


def _settings(**kw) -> Settings:
    base = dict(
        database_url="postgres://x", gemini_api_key="x", gemini_model="m",
        telegram_bot_token="t", telegram_webhook_secret="", pipeline_secret="s",
        gmail_address="", gmail_app_password="", google_client_id="",
        google_client_secret="", app_url="https://api.example.com",
        worldwide_ratio_default=0.1, min_score_notify_default=6,
        min_score_auto_apply_default=8,
    )
    base.update(kw)
    return Settings(**base)


def _user(**kw):
    base = dict(
        id=1, tg_chat_id=555, name="Narek Q", email="n@example.com", gmail_address=None,
        gmail_refresh_token=None, timezone="Asia/Yerevan", email_digest=True,
        digest_sent_at=None, min_score_notify=6, paused=False,
    )
    base.update(kw)
    return base


def _job(**kw):
    base = dict(id=3, title="Frontend Dev", company="Acme", score=8,
                apply_url=None, url="https://jobs.am/3")
    base.update(kw)
    return base


def test_is_due_only_after_nine_local_and_once_a_day():
    assert digest.is_due(_user(), NOW)
    early = datetime(2026, 12, 19, 4, 0, tzinfo=timezone.utc)  # 08:00 Yerevan
    assert not digest.is_due(_user(), early)
    sent_today = datetime(2026, 12, 19, 5, 30, tzinfo=timezone.utc)
    assert not digest.is_due(_user(digest_sent_at=sent_today), NOW)
    yesterday = NOW - timedelta(days=1)
    assert digest.is_due(_user(digest_sent_at=yesterday), NOW)


def test_is_due_uses_users_zone():
    # 06:00 UTC is 09:00 in Moscow (due) but 07:00 in Berlin (not yet).
    assert digest.is_due(_user(timezone="Europe/Moscow"), NOW)
    assert not digest.is_due(_user(timezone="Europe/Berlin"), NOW)


def test_since_is_capped_to_a_week():
    old = NOW - timedelta(days=30)
    assert digest._since(_user(digest_sent_at=old), NOW) == NOW - digest.MAX_LOOKBACK
    assert digest._since(_user(), NOW) == NOW - timedelta(days=1)


def test_build_lists_jobs_and_interviews_and_escapes_html():
    iv = {"scheduled_at": "2026-12-20T07:00:00+00:00", "title": None,
          "job_title": "Backend", "company": "Beta"}
    subj, text, html = digest.build(
        _user(), [_job(title="<script>x</script>"), _job(id=4, apply_url="https://a/4")], [iv],
        web_url="https://jobfox.app/",
    )
    assert subj == "JobFox: 2 new matches, 1 interview soon"
    assert "Hi Narek," in text
    assert "Sun 20 Dec, 11:00: Backend at Beta" in text
    assert "https://a/4" in text and "https://jobs.am/3" in text
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert "https://jobfox.app/account" in text


def test_build_without_web_url_points_to_bot():
    _, text, _ = digest.build(_user(), [_job()], [])
    assert "/digest off" in text


def test_deliver_prefers_smtp_then_own_gmail(monkeypatch):
    sent = []
    monkeypatch.setattr(digest, "_send_smtp", lambda *a: sent.append(("smtp", a[0])))
    monkeypatch.setattr(digest.gmail_api, "send_message", lambda **kw: sent.append(("gmail", kw["to"])))

    monkeypatch.setattr(digest, "settings", lambda: _settings(gmail_address="bot@x", gmail_app_password="p"))
    assert digest.deliver(_user(), "s", "t", "h") == "smtp"

    monkeypatch.setattr(digest, "settings", lambda: _settings())
    u = _user(email=None, gmail_address="me@gmail.com", gmail_refresh_token="rt")
    assert digest.deliver(u, "s", "t", "h") == "gmail"
    assert sent == [("smtp", "n@example.com"), ("gmail", "me@gmail.com")]

    with pytest.raises(RuntimeError):
        digest.deliver(_user(), "s", "t", "h")


def test_send_due_digests_marks_first_and_skips_empty(monkeypatch):
    users = [_user(id=1), _user(id=2), _user(id=3, digest_sent_at=NOW - timedelta(hours=1))]
    calls = []
    monkeypatch.setattr(digest, "settings", lambda: _settings())
    monkeypatch.setattr(digest.db, "list_digest_users", lambda: users)
    monkeypatch.setattr(digest.db, "mark_digest_sent", lambda uid, when: calls.append(("mark", uid)))
    monkeypatch.setattr(digest.db, "digest_jobs", lambda uid, since, ms: [_job()] if uid == 1 else [])
    monkeypatch.setattr(digest.db, "list_interviews", lambda uid, since, limit: [])

    def fake_deliver(user, *a):
        calls.append(("send", user["id"]))
        return "smtp"

    monkeypatch.setattr(digest, "deliver", fake_deliver)
    assert digest.send_due_digests(now=NOW) == 1
    # user 3 already got today's digest; user 2 had nothing to say.
    assert calls == [("mark", 1), ("send", 1), ("mark", 2)]


def test_send_due_digests_survives_a_failed_send(monkeypatch):
    monkeypatch.setattr(digest, "settings", lambda: _settings())
    monkeypatch.setattr(digest.db, "list_digest_users", lambda: [_user(id=1), _user(id=2)])
    monkeypatch.setattr(digest.db, "mark_digest_sent", lambda *a: None)
    monkeypatch.setattr(digest.db, "digest_jobs", lambda *a: [_job()])
    monkeypatch.setattr(digest.db, "list_interviews", lambda *a, **k: [])

    def flaky(user, *a):
        if user["id"] == 1:
            raise RuntimeError("smtp down")
        return "smtp"

    monkeypatch.setattr(digest, "deliver", flaky)
    assert digest.send_due_digests(now=NOW) == 1


def test_digest_command_toggles_and_needs_email(monkeypatch):
    updates, msgs = [], []
    monkeypatch.setattr(bot.db, "update_user", lambda uid, **kw: updates.append(kw))
    monkeypatch.setattr(bot.telegram_api, "send_message", lambda chat, text, **kw: msgs.append(text))
    bot._cmd_digest(_user(email_digest=False), "on")
    assert updates == [{"email_digest": True}]
    bot._cmd_digest(_user(), "off")
    assert updates[-1] == {"email_digest": False}
    with pytest.raises(bot.CommandError):
        bot._cmd_digest(_user(email=None), "on")
    bot._cmd_digest(_user(email="a_b@x.com"), "")
    assert "a\\_b@x.com" in msgs[-1] and "*on*" in msgs[-1]
