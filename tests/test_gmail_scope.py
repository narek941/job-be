from fastapi.testclient import TestClient

from jobfox import gmail_api


def test_grants_send() -> None:
    assert gmail_api.grants_send("email https://www.googleapis.com/auth/gmail.send openid")
    assert gmail_api.grants_send("https://www.googleapis.com/auth/gmail.compose")
    assert not gmail_api.grants_send("email https://www.googleapis.com/auth/userinfo.email openid")


def test_callback_rejects_grant_without_send(monkeypatch) -> None:
    from jobfox import main

    sent: list[str] = []
    monkeypatch.setattr(main.gmail_api, "parse_state", lambda s: 42)
    monkeypatch.setattr(main.db, "get_user_by_chat", lambda c: {"id": 1})
    monkeypatch.setattr(main.telegram_api, "send_message", lambda chat, text, **k: sent.append(text))
    monkeypatch.setattr(main.gmail_api, "exchange_code", lambda c: (_ for _ in ()).throw(AssertionError("no exchange")))
    monkeypatch.setattr(main.db, "update_user", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no save")))

    client = TestClient(main.app)
    r = client.get("/oauth/google/callback", params={
        "code": "c", "state": "s",
        "scope": "email https://www.googleapis.com/auth/userinfo.email openid",
    })
    assert r.status_code == 400
    assert "Send email on your behalf" in r.text
    assert sent and "tick the box" in sent[0]
