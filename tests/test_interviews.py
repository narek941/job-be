from datetime import datetime, timezone

import pytest

from jobfox import bot, interviews


NOW = datetime(2026, 12, 19, 10, 0, tzinfo=timezone.utc)  # 14:00 in Yerevan


def test_parse_local_iso_date_in_user_zone():
    got = interviews.parse_local("2026-12-24", "15:00", "Asia/Yerevan", now=NOW)
    assert got == datetime(2026, 12, 24, 11, 0, tzinfo=timezone.utc)


def test_parse_local_day_month_rolls_into_next_year():
    got = interviews.parse_local("05.01", "09:30", "Asia/Yerevan", now=NOW)
    assert got == datetime(2027, 1, 5, 5, 30, tzinfo=timezone.utc)


def test_parse_local_tomorrow_and_other_zone():
    got = interviews.parse_local("tomorrow", "10:00", "Europe/Moscow", now=NOW)
    assert got == datetime(2026, 12, 20, 7, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize("date,time", [("24/13/2026", "10:00"), ("soon", "10:00"), ("2026-12-24", "25:00"), ("2026-02-30", "10:00")])
def test_parse_local_rejects_garbage(date, time):
    with pytest.raises(ValueError):
        interviews.parse_local(date, time, "Asia/Yerevan", now=NOW)


def test_parse_iso_requires_offset():
    assert interviews.parse_iso("2026-12-24T15:00:00+04:00") == datetime(2026, 12, 24, 11, 0, tzinfo=timezone.utc)
    with pytest.raises(ValueError):
        interviews.parse_iso("2026-12-24T15:00:00")


def test_classifier_time_naive_is_user_zone_and_garbage_is_none():
    assert interviews.parse_classifier_time("2026-12-24T15:00", "Asia/Yerevan") == datetime(
        2026, 12, 24, 11, 0, tzinfo=timezone.utc
    )
    assert interviews.parse_classifier_time("next Tuesday", "Asia/Yerevan") is None
    assert interviews.parse_classifier_time(None, "Asia/Yerevan") is None


def test_timezone_validation():
    assert interviews.is_valid_timezone("Asia/Yerevan")
    assert interviews.is_valid_timezone("UTC")
    assert not interviews.is_valid_timezone("Mars/Base")
    assert not interviews.is_valid_timezone("EST5EDT_nonsense")


def _iv(**kw):
    base = dict(
        id=7, kind="day", scheduled_at="2026-12-24T11:00:00+00:00", timezone="Asia/Yerevan",
        tg_chat_id=555, job_title="Frontend_Dev", company="Acme", notes=None, url="https://x/j",
    )
    base.update(kw)
    return base


def test_reminder_text_shows_local_time_and_escapes_markdown():
    text = interviews.reminder_text(_iv())
    assert "Interview tomorrow" in text
    assert "Thu 24 Dec, 15:00" in text
    assert "Frontend\\_Dev at Acme" in text
    assert "about an hour" in interviews.reminder_text(_iv(kind="hour"))


def test_send_due_reminders_marks_before_sending_and_survives_failures(monkeypatch):
    marked, sent = [], []
    monkeypatch.setattr(interviews.db, "list_due_reminders", lambda now: [_iv(), _iv(id=8, kind="hour")])
    monkeypatch.setattr(interviews.db, "mark_reminded", lambda i, k: marked.append((i, k)))

    def send(chat_id, text, **kw):
        if "hour" in text:
            raise RuntimeError("telegram down")
        sent.append(text)

    monkeypatch.setattr(interviews.telegram_api, "send_message", send)
    assert interviews.send_due_reminders(now=NOW) == 1
    assert marked == [(7, "day"), (8, "hour")]
    assert len(sent) == 1


def test_record_from_reply_skips_past_and_unparseable(monkeypatch):
    added = []
    monkeypatch.setattr(interviews.db, "add_interview", lambda *a, **kw: added.append((a, kw)) or {"id": 1})
    user = {"id": 1, "timezone": "Asia/Yerevan"}
    assert interviews.record_from_reply(user, 3, "2020-01-01T10:00") is None
    assert interviews.record_from_reply(user, 3, "whenever") is None
    assert interviews.record_from_reply(user, 3, "2099-01-01T10:00", "Call with HR") == {"id": 1}
    assert added[0][1]["source"] == "auto" and added[0][1]["job_id"] == 3


# --- bot ---------------------------------------------------------------

def _capture(monkeypatch):
    sent = []
    monkeypatch.setattr(bot.telegram_api, "send_message", lambda chat_id, text, **kw: sent.append(text))
    return sent


def test_when_saves_interview_and_marks_job(monkeypatch):
    sent = _capture(monkeypatch)
    calls = {}
    monkeypatch.setattr(bot.db, "get_job", lambda jid: {"id": jid, "user_id": 1, "status": "applied"})
    monkeypatch.setattr(bot.db, "utcnow", lambda: NOW)
    monkeypatch.setattr(bot.interviews, "parse_local", lambda d, t, tz: datetime(2026, 12, 24, 11, tzinfo=timezone.utc))

    def add(uid, when, **kw):
        calls["add"] = (uid, when, kw)
        return {"id": 9, "scheduled_at": when.isoformat(), "job_title": "Dev", "company": "Acme"}

    monkeypatch.setattr(bot.db, "add_interview", add)
    monkeypatch.setattr(bot.db, "update_job", lambda jid, **kw: calls.setdefault("update", kw))
    monkeypatch.setattr(bot.db, "add_event", lambda *a: calls.setdefault("event", a))
    monkeypatch.setattr(bot.analytics, "track", lambda *a, **kw: None)

    bot._cmd_when({"id": 1, "tg_chat_id": 5, "timezone": "Asia/Yerevan"}, "#42 24.12 15:00 Zoom call")

    assert calls["add"][2] == {"job_id": 42, "notes": "Zoom call"}
    assert calls["update"] == {"status": "interview"}
    assert "Thu 24 Dec, 15:00" in sent[0]


def test_when_rejects_someone_elses_job(monkeypatch):
    monkeypatch.setattr(bot.db, "get_job", lambda jid: {"id": jid, "user_id": 2, "status": "applied"})
    with pytest.raises(bot.CommandError):
        bot._cmd_when({"id": 1, "tg_chat_id": 5, "timezone": None}, "42 24.12 15:00")


def test_when_usage_on_missing_args():
    with pytest.raises(bot.CommandError):
        bot._cmd_when({"id": 1, "tg_chat_id": 5, "timezone": None}, "42")


def test_timezone_command_validates(monkeypatch):
    sent = _capture(monkeypatch)
    updated = {}
    monkeypatch.setattr(bot.db, "update_user", lambda uid, **kw: updated.update(kw))
    with pytest.raises(bot.CommandError):
        bot._cmd_timezone({"id": 1, "tg_chat_id": 5}, "Nowhere")
    bot._cmd_timezone({"id": 1, "tg_chat_id": 5}, "Europe/Moscow")
    assert updated == {"timezone": "Europe/Moscow"}
    assert "Europe/Moscow" in sent[-1]
