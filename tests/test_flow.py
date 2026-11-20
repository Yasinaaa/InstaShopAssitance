"""Сквозные сценарии с подменой внешних API (Gemini, Instagram, Telegram)."""

import json

import httpx
import respx

from app.instagram import IncomingMessage, SharedMedia
from app.main import handle_telegram

from .conftest import make_bot

CUSTOMER = "998877665544"
GEMINI = respx.Route  # для подсказок типов


def gemini_text(text):
    return httpx.Response(200, json={"candidates": [{"content": {"role": "model", "parts": [{"text": text}]}}]})


def gemini_call(name, args, signature="SIG-123"):
    part = {"functionCall": {"name": name, "args": args}, "thoughtSignature": signature}
    return httpx.Response(200, json={"candidates": [{"content": {"role": "model", "parts": [part]}}]})


def mock_platforms(mock):
    ig_send = mock.post("https://graph.instagram.com/v25.0/me/messages").mock(
        return_value=httpx.Response(200, json={"recipient_id": CUSTOMER, "message_id": "bot-mid"})
    )
    mock.get(f"https://graph.instagram.com/v25.0/{CUSTOMER}").mock(
        return_value=httpx.Response(200, json={"name": "Гульнара", "username": "gulnara_test"})
    )
    tg = mock.post("https://api.telegram.org/botTG_TOKEN/sendMessage").mock(
        return_value=httpx.Response(200, json={"ok": True, "result": {}})
    )
    return ig_send, tg


def sent_texts(route):
    return [
        json.loads(call.request.content)["message"]["text"]
        for call in route.calls
        if "message" in json.loads(call.request.content)
    ]


def test_simple_question_uses_catalog_without_cost(settings, run):
    async def scenario():
        with respx.mock(assert_all_called=False) as mock:
            ig_send, tg = mock_platforms(mock)
            gem = mock.post(url__regex=r"generativelanguage.*generateContent").mock(
                return_value=gemini_text("Привет! Я Алфия. Платье есть в размерах S и M 🌷")
            )
            bot, _, http = await make_bot(settings)
            await bot.on_message(IncomingMessage(mid="c1", customer_id=CUSTOMER, text="Платье Ләйсән есть?"))
            reply = await bot.process(CUSTOMER)
            await http.aclose()

            body = json.loads(gem.calls[0].request.content)
            system = body["systemInstruction"]["parts"][0]["text"]
            assert "ALF-001" in system and "5900 ₽" in system
            assert "2100" not in system  # себестоимость
            assert "temperature" not in json.dumps(body.get("generationConfig", {}))
            assert reply.startswith("Привет")
            assert sent_texts(ig_send) == [reply]
            assert not tg.called

    run(scenario())


def test_purchase_handoff_notifies_manager_and_pauses(settings, run):
    async def scenario():
        with respx.mock(assert_all_called=False) as mock:
            ig_send, tg = mock_platforms(mock)
            gem = mock.post(url__regex=r"generativelanguage.*generateContent").mock(
                side_effect=[
                    gemini_call(
                        "handoff_to_manager",
                        {"reason": "purchase", "summary": "Хочет купить платье", "articles": ["ALF-001"], "details": "M, молочный"},
                    ),
                    gemini_text("Передала старшему менеджеру, он скоро напишет 🙏"),
                ]
            )
            bot, _, http = await make_bot(settings)
            await bot.on_message(IncomingMessage(mid="c2", customer_id=CUSTOMER, text="Беру платье M молочное"))
            await bot.process(CUSTOMER)

            # второй запрос к Gemini содержит ответ модели с thoughtSignature и результат инструмента
            second = json.loads(gem.calls[1].request.content)["contents"]
            assert second[-2]["parts"][0]["thoughtSignature"] == "SIG-123"
            assert second[-1]["parts"][0]["functionResponse"]["name"] == "handoff_to_manager"

            note = json.loads(tg.calls[0].request.content)
            assert "Покупка" in note["text"] and "@gulnara_test" in note["text"] and "ALF-001" in note["text"]
            assert note["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == f"resume:{CUSTOMER}"
            assert bot.handoff.is_paused(CUSTOMER)

            # пока диалог у менеджера, Алфия молчит
            await bot.on_message(IncomingMessage(mid="c3", customer_id=CUSTOMER, text="А когда ответят?"))
            assert await bot.process(CUSTOMER) is None
            assert gem.call_count == 2

            # кнопка «Вернуть Алфию» в Telegram
            mock.post("https://api.telegram.org/botTG_TOKEN/editMessageReplyMarkup").mock(
                return_value=httpx.Response(200, json={"ok": True})
            )
            mock.post("https://api.telegram.org/botTG_TOKEN/answerCallbackQuery").mock(
                return_value=httpx.Response(200, json={"ok": True})
            )
            update = {
                "callback_query": {
                    "id": "cb1",
                    "data": f"resume:{CUSTOMER}",
                    "message": {"message_id": 5, "chat": {"id": 111}},
                }
            }
            await handle_telegram(update, bot, bot.handoff.telegram, settings)
            assert not bot.handoff.is_paused(CUSTOMER)
            await http.aclose()

    run(scenario())


def test_link_is_resolved_before_llm(settings, run):
    async def scenario():
        with respx.mock(assert_all_called=False) as mock:
            mock_platforms(mock)
            gem = mock.post(url__regex=r"generativelanguage.*generateContent").mock(return_value=gemini_text("Да, есть!"))
            bot, _, http = await make_bot(settings)
            msg = IncomingMessage(
                mid="c4",
                customer_id=CUSTOMER,
                text="Есть такое?",
                links=["https://www.instagram.com/p/EXAMPLEpost2/?igsh=abc"],
            )
            await bot.on_message(msg)
            await bot.process(CUSTOMER)
            await http.aclose()
            user_turn = json.loads(gem.calls[0].request.content)["contents"][-1]["parts"][0]["text"]
            assert "[Система:" in user_turn and "ALF-002" in user_turn

    run(scenario())


def test_shared_post_resolved_by_media_id(settings, run):
    async def scenario():
        with respx.mock(assert_all_called=False) as mock:
            mock_platforms(mock)
            mock.get("https://graph.instagram.com/v25.0/me/media").mock(
                return_value=httpx.Response(
                    200,
                    json={
                        "data": [
                            {
                                "id": "1813",
                                "permalink": "https://www.instagram.com/p/EXAMPLEpost3/",
                                "media_type": "IMAGE",
                                "media_url": "https://cdn/3.jpg",
                            }
                        ]
                    },
                )
            )
            gem = mock.post(url__regex=r"generativelanguage.*generateContent").mock(return_value=gemini_text("Есть!"))
            bot, _, http = await make_bot(settings)
            msg = IncomingMessage(mid="c5", customer_id=CUSTOMER, shared=[SharedMedia("post", media_id="1813")])
            await bot.on_message(msg)
            await bot.process(CUSTOMER)
            await http.aclose()
            user_turn = json.loads(gem.calls[0].request.content)["contents"][-1]["parts"][0]["text"]
            assert "ALF-003" in user_turn

    run(scenario())


def test_human_reply_pauses_bot_but_own_echo_does_not(settings, run):
    async def scenario():
        with respx.mock(assert_all_called=False) as mock:
            mock_platforms(mock)
            mock.post(url__regex=r"generativelanguage.*generateContent").mock(return_value=gemini_text("Привет!"))
            bot, _, http = await make_bot(settings)
            await bot.on_message(IncomingMessage(mid="c6", customer_id=CUSTOMER, text="Привет"))
            await bot.process(CUSTOMER)
            # эхо собственного ответа Алфии
            await bot.on_message(IncomingMessage(mid="bot-mid", customer_id=CUSTOMER, text="Привет!", is_echo=True))
            assert not bot.handoff.is_paused(CUSTOMER)
            # менеджер написал сам из приложения Instagram
            await bot.on_message(IncomingMessage(mid="human-1", customer_id=CUSTOMER, text="Добрый день!", is_echo=True))
            assert bot.handoff.is_paused(CUSTOMER)
            await http.aclose()

    run(scenario())


def test_duplicate_webhook_is_ignored(settings, run):
    async def scenario():
        bot, _, http = await make_bot(settings)
        msg = IncomingMessage(mid="dup", customer_id=CUSTOMER, text="Привет")
        await bot.on_message(msg)
        await bot.on_message(msg)
        assert len(bot.conversations[CUSTOMER].pending) == 1
        bot.conversations[CUSTOMER].task.cancel()
        await http.aclose()

    run(scenario())


def test_llm_failure_falls_back_to_manager(settings, run):
    async def scenario():
        with respx.mock(assert_all_called=False) as mock:
            ig_send, tg = mock_platforms(mock)
            mock.post(url__regex=r"generativelanguage.*generateContent").mock(
                return_value=httpx.Response(429, json={"error": "quota"})
            )
            bot, _, http = await make_bot(settings)
            await bot.on_message(IncomingMessage(mid="c7", customer_id=CUSTOMER, text="Сәлам! Күлмәк бармы?"))
            reply = await bot.process(CUSTOMER)
            await http.aclose()
            assert "өлкән менеджер" in reply  # клиент писал по-татарски
            assert tg.called and bot.handoff.is_paused(CUSTOMER)
            assert sent_texts(ig_send) == [reply]

    run(scenario())


def test_overloaded_model_retried_then_fallback(settings, run, monkeypatch):
    import dataclasses

    import app.llm as llm_module

    monkeypatch.setattr(llm_module, "RETRY_DELAYS", (0, 0))
    settings = dataclasses.replace(settings, gemini_fallback_model="model-b, model-c")

    async def scenario():
        with respx.mock(assert_all_called=False) as mock:
            mock_platforms(mock)
            busy = {"error": {"code": 503, "status": "UNAVAILABLE", "message": "high demand"}}
            main = mock.post(url__regex=r".*/models/gemini-3\.8-flash:generateContent").mock(
                return_value=httpx.Response(503, json=busy)
            )
            b = mock.post(url__regex=r".*/models/model-b:generateContent").mock(
                return_value=httpx.Response(429, json={"error": {"status": "RESOURCE_EXHAUSTED"}})
            )
            c = mock.post(url__regex=r".*/models/model-c:generateContent").mock(
                side_effect=[httpx.Response(503, json=busy), gemini_text("Привет!")]
            )
            bot, _, http = await make_bot(settings)
            await bot.on_message(IncomingMessage(mid="r1", customer_id=CUSTOMER, text="Привет"))
            reply = await bot.process(CUSTOMER)
            await http.aclose()
            assert reply == "Привет!"
            assert main.call_count == 3  # 1 + 2 повтора
            assert b.call_count == 1  # 429 — сразу к следующей
            assert c.call_count == 2
            assert not bot.handoff.is_paused(CUSTOMER)

    run(scenario())


def test_timeout_skips_to_fallback(settings, run, monkeypatch):
    import dataclasses

    import app.llm as llm_module

    monkeypatch.setattr(llm_module, "RETRY_DELAYS", (0, 0))
    settings = dataclasses.replace(settings, gemini_fallback_model="model-b")

    async def scenario():
        with respx.mock(assert_all_called=False) as mock:
            mock_platforms(mock)
            main = mock.post(url__regex=r".*/models/gemini-3\.8-flash:generateContent").mock(
                side_effect=httpx.ReadTimeout("timeout")
            )
            mock.post(url__regex=r".*/models/model-b:generateContent").mock(return_value=gemini_text("Привет!"))
            bot, _, http = await make_bot(settings)
            await bot.on_message(IncomingMessage(mid="t1", customer_id=CUSTOMER, text="Привет"))
            assert await bot.process(CUSTOMER) == "Привет!"
            assert main.call_count == 1  # зависшую модель не ждём повторно
            await http.aclose()

    run(scenario())
