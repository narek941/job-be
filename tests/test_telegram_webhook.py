"""ensure_webhook_updates keeps button taps (callback_query) flowing."""
from __future__ import annotations

from jobfox import telegram_api


def _fake(info):
    calls = []

    def post(method, payload):
        calls.append((method, payload))
        return info if method == "getWebhookInfo" else True

    return calls, post


def test_reregisters_when_callbacks_are_filtered_out(monkeypatch):
    calls, post = _fake({"url": "https://x.example/telegram/webhook",
                         "allowed_updates": ["message"]})
    monkeypatch.setattr(telegram_api, "_post", post)
    telegram_api.ensure_webhook_updates("s3cret")
    method, payload = calls[-1]
    assert method == "setWebhook"
    assert payload["url"] == "https://x.example/telegram/webhook"
    assert payload["allowed_updates"] == ["callback_query", "message"]
    assert payload["secret_token"] == "s3cret"


def test_leaves_default_all_updates_alone(monkeypatch):
    calls, post = _fake({"url": "https://x.example/telegram/webhook", "allowed_updates": []})
    monkeypatch.setattr(telegram_api, "_post", post)
    telegram_api.ensure_webhook_updates("s3cret")
    assert [m for m, _ in calls] == ["getWebhookInfo"]


def test_leaves_correct_list_alone(monkeypatch):
    calls, post = _fake({"url": "https://x.example/telegram/webhook",
                         "allowed_updates": ["message", "callback_query"]})
    monkeypatch.setattr(telegram_api, "_post", post)
    telegram_api.ensure_webhook_updates("")
    assert [m for m, _ in calls] == ["getWebhookInfo"]


def test_never_sets_a_webhook_when_none_is_registered(monkeypatch):
    calls, post = _fake({"url": "", "allowed_updates": ["message"]})
    monkeypatch.setattr(telegram_api, "_post", post)
    telegram_api.ensure_webhook_updates("s3cret")
    assert [m for m, _ in calls] == ["getWebhookInfo"]
