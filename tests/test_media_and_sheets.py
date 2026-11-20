"""Распознавание скриншота и запись передач в Google-таблицу."""

import dataclasses
import io
import json

import httpx
import respx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from PIL import Image

from app.instagram import IncomingMessage

from .conftest import make_bot
from .test_flow import CUSTOMER, gemini_call, gemini_text, mock_platforms


def png_bytes(color):
    out = io.BytesIO()
    Image.new("RGB", (64, 64), color).save(out, format="PNG")
    return out.getvalue()


def test_screenshot_matched_visually(settings, run):
    async def scenario():
        with respx.mock(assert_all_called=False) as mock:
            mock_platforms(mock)
            mock.get("https://graph.instagram.com/v25.0/me/media").mock(
                return_value=httpx.Response(
                    200,
                    json={
                        "data": [
                            {"id": "1", "permalink": "https://www.instagram.com/p/EXAMPLEpost1/", "media_type": "IMAGE", "media_url": "https://cdn.test/1.jpg"},
                            {"id": "2", "permalink": "https://www.instagram.com/p/EXAMPLEpost2/", "media_type": "VIDEO", "thumbnail_url": "https://cdn.test/2.jpg"},
                        ]
                    },
                )
            )
            mock.get(url__regex=r"https://cdn\.test/.*").mock(
                return_value=httpx.Response(200, content=png_bytes("red"), headers={"content-type": "image/png"})
            )
            gem = mock.post(url__regex=r"generativelanguage.*generateContent").mock(
                side_effect=[
                    gemini_text(json.dumps({"article": "ALF-001", "confidence": "high", "description": "платье"})),
                    gemini_text("Да, это платье Ләйсән, есть S и M"),
                ]
            )
            bot, _, http = await make_bot(settings)
            await bot.on_message(
                IncomingMessage(mid="s1", customer_id=CUSTOMER, text="Это есть?", images=["https://cdn.test/client.jpg"])
            )
            await bot.process(CUSTOMER)
            await http.aclose()

            visual = json.loads(gem.calls[0].request.content)
            parts = visual["contents"][0]["parts"]
            assert sum(1 for p in parts if "inline_data" in p) == 2  # скриншот + один коллаж из 2 эталонов
            assert "1. ALF-001" in "".join(p.get("text", "") for p in parts)
            assert visual["generationConfig"]["responseMimeType"] == "application/json"
            user_turn = json.loads(gem.calls[1].request.content)["contents"][-1]["parts"][0]["text"]
            assert "на нём товар ALF-001" in user_turn

    run(scenario())


def service_account():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()
    return {
        "type": "service_account",
        "client_email": "alfiya@test.iam.gserviceaccount.com",
        "private_key": pem,
        "private_key_id": "k1",
        "token_uri": "https://oauth2.googleapis.com/token",
    }


def test_handoff_logged_to_sheet_and_restored(settings, run):
    settings = dataclasses.replace(settings, sheet_id="SHEET", google_service_account=service_account())

    async def scenario():
        with respx.mock(assert_all_called=False) as mock:
            mock_platforms(mock)
            base = "https://sheets.googleapis.com/v4/spreadsheets/SHEET/values/"
            mock.get(url__regex=base + r".*A1%3AH1").mock(return_value=httpx.Response(200, json={}))
            mock.get("https://sheets.googleapis.com/v4/spreadsheets/SHEET").mock(
                return_value=httpx.Response(200, json={"sheets": [{"properties": {"title": "Каталог"}}]})
            )
            add_tab = mock.post("https://sheets.googleapis.com/v4/spreadsheets/SHEET:batchUpdate").mock(
                return_value=httpx.Response(200, json={})
            )
            append = mock.post(url__regex=base + r".*:append").mock(
                return_value=httpx.Response(200, json={"updates": {"updatedRange": "'Передачи'!A7:H7"}})
            )
            update = mock.put(url__regex=base + r".*G7").mock(return_value=httpx.Response(200, json={}))
            mock.get(url__regex=base + r"%27%D0%9A%D0%B0%D1%82.*").mock(  # вкладка «Каталог» не нужна — CSV
                return_value=httpx.Response(200, json={})
            )
            mock.post(url__regex=r"generativelanguage.*generateContent").mock(
                side_effect=[
                    gemini_call("handoff_to_manager", {"reason": "exchange_return", "summary": "Хочет вернуть платок"}),
                    gemini_text("Передала старшему менеджеру"),
                ]
            )
            bot, _, http = await make_bot(settings)
            await bot.on_message(IncomingMessage(mid="h1", customer_id=CUSTOMER, text="Хочу вернуть платок"))
            await bot.process(CUSTOMER)

            assert append.called and add_tab.called  # вкладка «Передачи» создана автоматически
            auth = append.calls[-1].request.headers["authorization"]
            assert auth.startswith("Bearer ey")  # подписанный JWT
            row = json.loads(append.calls[-1].request.content)["values"][0]
            assert row[1] == f"'{CUSTOMER}" and "Обмен" in row[3] and row[6] == "Ждёт менеджера"
            assert bot.handoff.active()[CUSTOMER].row == 7

            await bot.handoff.resume(CUSTOMER)
            assert json.loads(update.calls[0].request.content)["values"] == [["Алфия вернулась"]]

            # восстановление паузы после перезапуска сервера
            mock.get(url__regex=base + r".*A%3AH").mock(
                return_value=httpx.Response(200, json={"values": [["Дата"] * 8, row]})
            )
            bot2, _, http2 = await make_bot(settings)
            await bot2.handoff.restore()
            assert bot2.handoff.is_paused(CUSTOMER)
            await http.aclose()
            await http2.aclose()

    run(scenario())
