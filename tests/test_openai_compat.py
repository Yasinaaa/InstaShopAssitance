"""Groq и другие OpenAI-совместимые API, цепочка провайдеров."""

import dataclasses
import json

import httpx
import respx

import app.llm as llm_module
from app.instagram import IncomingMessage
from app.openai_compat import from_message, to_messages

from .conftest import make_bot
from .test_flow import CUSTOMER, gemini_text, mock_platforms

GROQ = "https://api.groq.com/openai/v1"


def groq_settings(settings, **extra):
    return dataclasses.replace(
        settings,
        openai_api_key="GROQ_KEY",
        openai_model="qwen/qwen3.8-27b",
        openai_fallback_model="openai/gpt-oss-120b",
        **extra,
    )


def chat_text(text):
    return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": text}}]})


def chat_tool_call(name, args, call_id="call_abc"):
    message = {
        "role": "assistant",
        "content": None,
        "tool_calls": [{"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}],
    }
    return httpx.Response(200, json={"choices": [{"message": message}]})


def test_message_translation_round_trip():
    contents = [
        {"role": "user", "parts": [{"text": "Привет"}]},
        {"role": "model", "parts": [{"functionCall": {"name": "handoff_to_manager", "args": {"reason": "purchase"}}}]},
        {"role": "user", "parts": [{"functionResponse": {"name": "handoff_to_manager", "response": {"status": "ok"}}}]},
        {"role": "user", "parts": [{"text": "Фото:"}, {"inline_data": {"mime_type": "image/jpeg", "data": "QUJD"}}]},
    ]
    messages = to_messages(contents, "Ты Алфия")
    assert messages[0] == {"role": "system", "content": "Ты Алфия"}
    call_id = messages[2]["tool_calls"][0]["id"]
    assert messages[3] == {"role": "tool", "tool_call_id": call_id, "content": '{"status": "ok"}'}
    assert messages[4]["content"][1]["image_url"]["url"] == "data:image/jpeg;base64,QUJD"

    parsed = from_message(
        {
            "content": "<think>размышляю</think>Готово",
            "tool_calls": [{"id": "x1", "function": {"name": "f", "arguments": '{"a": 1}'}}],
        }
    )
    assert parsed["parts"][0] == {"text": "Готово"}
    assert parsed["parts"][1]["functionCall"] == {"name": "f", "args": {"a": 1}, "id": "x1"}


def test_groq_handoff_flow(settings, run):
    settings = groq_settings(settings)

    async def scenario():
        with respx.mock(assert_all_called=False) as mock:
            ig_send, tg = mock_platforms(mock)
            groq = mock.post(f"{GROQ}/chat/completions").mock(
                side_effect=[
                    chat_tool_call("handoff_to_manager", {"reason": "purchase", "summary": "Хочет купить", "articles": ["ALF-001"]}),
                    chat_text("Передала старшему менеджеру 🙏"),
                ]
            )
            gemini = mock.post(url__regex=r"generativelanguage.*").mock(return_value=gemini_text("не должно вызываться"))
            bot, _, http = await make_bot(settings)
            await bot.on_message(IncomingMessage(mid="g1", customer_id=CUSTOMER, text="Беру платье"))
            reply = await bot.process(CUSTOMER)
            await http.aclose()

            assert reply == "Передала старшему менеджеру 🙏"
            assert not gemini.called
            first = json.loads(groq.calls[0].request.content)
            assert first["model"] == "qwen/qwen3.8-27b"
            assert first["tools"][0]["function"]["name"] == "handoff_to_manager"
            assert "2100" not in first["messages"][0]["content"]  # себестоимость
            second = json.loads(groq.calls[1].request.content)["messages"]
            assert second[-2]["tool_calls"][0]["id"] == "call_abc"
            assert second[-1]["role"] == "tool" and second[-1]["tool_call_id"] == "call_abc"
            assert tg.called and bot.handoff.is_paused(CUSTOMER)

    run(scenario())


def test_chain_falls_back_from_groq_to_gemini(settings, run, monkeypatch):
    monkeypatch.setattr(llm_module, "RETRY_DELAYS", (0, 0))
    settings = groq_settings(settings)

    async def scenario():
        with respx.mock(assert_all_called=False) as mock:
            mock_platforms(mock)
            groq = mock.post(f"{GROQ}/chat/completions").mock(
                return_value=httpx.Response(429, json={"error": {"message": "Rate limit reached"}})
            )
            gemini = mock.post(url__regex=r"generativelanguage.*").mock(return_value=gemini_text("Привет! Я Алфия"))
            bot, _, http = await make_bot(settings)
            await bot.on_message(IncomingMessage(mid="g2", customer_id=CUSTOMER, text="Привет"))
            reply = await bot.process(CUSTOMER)
            await http.aclose()
            assert reply == "Привет! Я Алфия"
            assert groq.call_count == 2  # обе модели Groq по разу (429 — сразу к следующей)
            assert gemini.call_count == 1

    run(scenario())


def test_voice_transcribed_with_whisper(settings, run):
    settings = groq_settings(settings)

    async def scenario():
        with respx.mock(assert_all_called=False) as mock:
            mock_platforms(mock)
            mock.get("https://cdn.test/voice.mp4").mock(
                return_value=httpx.Response(200, content=b"AUDIO", headers={"content-type": "audio/mp4"})
            )
            whisper = mock.post(f"{GROQ}/audio/transcriptions").mock(
                return_value=httpx.Response(200, json={"text": "Күлмәк бармы?"})
            )
            groq = mock.post(f"{GROQ}/chat/completions").mock(return_value=chat_text("Әйе, бар!"))
            bot, _, http = await make_bot(settings)
            await bot.on_message(IncomingMessage(mid="g3", customer_id=CUSTOMER, audio=["https://cdn.test/voice.mp4"]))
            reply = await bot.process(CUSTOMER)
            await http.aclose()
            assert reply == "Әйе, бар!"
            assert b"whisper-large-v3-turbo" in whisper.calls[0].request.content
            user_turn = json.loads(groq.calls[0].request.content)["messages"][-1]["content"]
            assert "Күлмәк бармы?" in user_turn

    run(scenario())


def test_llm_order_and_missing_keys(settings):
    from app.main import build_llm

    http = httpx.AsyncClient()
    names = lambda s: [c.name for c in build_llm(s, http).clients]  # noqa: E731
    assert names(groq_settings(settings)) == ["Groq", "Gemini"]
    assert names(groq_settings(settings, llm_order="gemini,openai")) == ["Gemini", "Groq"]
    assert names(settings) == ["Gemini"]  # без ключа Groq пропускается


def test_foreign_function_call_gets_signature_for_gemini():
    from app.gemini import FOREIGN_CALL_SIGNATURE, _prepare_contents

    contents = [
        {"role": "model", "parts": [{"functionCall": {"name": "f", "args": {}, "id": "call_1"}}]},
        {"role": "user", "parts": [{"functionResponse": {"name": "f", "response": {}, "id": "call_1"}}]},
    ]
    prepared = _prepare_contents(contents)
    assert prepared[0]["parts"][0]["thoughtSignature"] == FOREIGN_CALL_SIGNATURE
    assert "thoughtSignature" not in contents[0]["parts"][0]  # исходная история не меняется
