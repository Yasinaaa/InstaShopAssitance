import hashlib
import hmac
import json

from fastapi.testclient import TestClient

from app.main import create_app


def test_webhook_verification_and_signature(settings):
    app = create_app(settings)
    with TestClient(app) as client:
        ok = client.get(
            "/webhook/instagram",
            params={"hub.mode": "subscribe", "hub.verify_token": "verify", "hub.challenge": "42"},
        )
        assert ok.status_code == 200 and ok.text == "42"
        assert client.get("/webhook/instagram", params={"hub.mode": "subscribe", "hub.verify_token": "x"}).status_code == 403

        body = json.dumps({"object": "instagram", "entry": []}).encode()
        assert client.post("/webhook/instagram", content=body, headers={"x-hub-signature-256": "sha256=bad"}).status_code == 401
        sig = "sha256=" + hmac.new(b"secret", body, hashlib.sha256).hexdigest()
        assert client.post("/webhook/instagram", content=body, headers={"x-hub-signature-256": sig}).status_code == 200

        assert client.post("/webhook/telegram", json={}).status_code == 401
        assert client.get("/health").json() == {"status": "ok"}
        assert "Политика" in client.get("/privacy").text


def test_telegram_secret_with_illegal_chars(settings):
    import dataclasses

    from app.telegram import webhook_secret

    assert webhook_secret("abc_DEF-123") == "abc_DEF-123"
    weird = "a+b/c=="
    safe = webhook_secret(weird)
    assert len(safe) == 64 and safe.isalnum()

    app = create_app(dataclasses.replace(settings, telegram_webhook_secret=weird))
    with TestClient(app) as client:
        assert client.post("/webhook/telegram", json={}, headers={"x-telegram-bot-api-secret-token": weird}).status_code == 401
        assert client.post("/webhook/telegram", json={}, headers={"x-telegram-bot-api-secret-token": safe}).status_code == 200
