"""Общая часть для всех провайдеров ИИ и цепочка провайдеров.

Внутри бота сообщения хранятся в формате Gemini:
    {"role": "user" | "model", "parts": [{"text"}, {"inline_data"}, {"functionCall"}, {"functionResponse"}]}
Клиент OpenAI-совместимых API (Groq и др.) переводит этот формат в свой и обратно,
поэтому агенту и сопоставлению товаров неважно, какая модель отвечает.

Порядок провайдеров задаётся LLM_ORDER: если первый перегружен или исчерпал лимит,
запрос уходит следующему.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re

log = logging.getLogger(__name__)

# паузы перед повтором при перегрузке модели (секунды)
RETRY_DELAYS = (2.0, 5.0)
# если модель молчит дольше — она перегружена; ждать её повторно бессмысленно, идём к следующей
REQUEST_TIMEOUT = 30
TIMEOUT_STATUS = -1


class LLMError(RuntimeError):
    """Модель не смогла ответить."""


class Unsupported(LLMError):
    """Провайдер не умеет обрабатывать такой запрос (например, аудио) — пробуем следующего."""


class Retryable(Exception):
    def __init__(self, status: int, text: str):
        super().__init__(f"{status}: {text}")
        self.status = status


# ---------- части сообщений ----------


def media_part(data: bytes, mime_type: str) -> dict:
    return {"inline_data": {"mime_type": mime_type, "data": base64.b64encode(data).decode()}}


def image_part(data: bytes, mime_type: str = "image/jpeg") -> dict:
    return media_part(data, mime_type)


def text_part(text: str) -> dict:
    return {"text": text}


def response_text(content: dict) -> str:
    return "".join(
        p.get("text", "") for p in content.get("parts", []) if "text" in p and not p.get("thought")
    ).strip()


def function_calls(content: dict) -> list[dict]:
    return [p["functionCall"] for p in content.get("parts", []) if "functionCall" in p]


def parse_json(text: str) -> dict:
    text = text.strip()
    m = re.search(r"\{.*\}", text, re.DOTALL)
    try:
        return json.loads(m.group(0) if m else text)
    except (json.JSONDecodeError, AttributeError):
        log.warning("Модель вернула не-JSON: %s", text[:200])
        return {}


def clean_model_names(*values: str) -> list[str]:
    """Названия моделей из настроек: через запятую, без кавычек, пробелов и приставки models/."""
    result: list[str] = []
    for value in values:
        for name in (value or "").split(","):
            name = name.strip().strip("'\"").strip().removeprefix("models/")
            if name and name not in result:
                result.append(name)
    return result


# ---------- базовый клиент ----------


class ProviderClient:
    """Перебирает модели провайдера с повторами. Наследники реализуют _call."""

    name = "provider"

    def models(self) -> list[str]:
        raise NotImplementedError

    async def _call(self, model: str, contents, system, tools, json_output) -> dict:
        raise NotImplementedError

    async def generate(
        self,
        contents: list[dict],
        system: str | None = None,
        tools: list[dict] | None = None,
        json_output: bool = False,
    ) -> dict:
        """Возвращает ответ модели: {"role": "model", "parts": [...]}."""
        errors: list[str] = []
        for model in self.models():
            for attempt in range(len(RETRY_DELAYS) + 1):
                try:
                    return await self._call(model, contents, system, tools, json_output)
                except Retryable as e:
                    errors.append(f"{model}: {e}")
                    log.warning("%s %s, попытка %d: %s", self.name, model, attempt + 1, e)
                    if e.status in (404, 429, TIMEOUT_STATUS) or attempt == len(RETRY_DELAYS):
                        break  # лимит, нет модели или зависла — пробуем следующую
                    await asyncio.sleep(RETRY_DELAYS[attempt])
        raise LLMError(f"{self.name} недоступен: " + " | ".join(errors[-3:]))

    async def generate_json(self, parts: list[dict], system: str | None = None) -> dict:
        content = await self.generate([{"role": "user", "parts": parts}], system=system, json_output=True)
        return parse_json(response_text(content))

    async def transcribe(self, data: bytes, mime: str) -> str:
        raise Unsupported(f"{self.name} не умеет расшифровывать голосовые")


class LLMRouter(ProviderClient):
    """Цепочка провайдеров: первый, кто ответил, тот и отвечает."""

    name = "ИИ"

    def __init__(self, clients: list[ProviderClient]):
        if not clients:
            raise ValueError("Не настроен ни один провайдер ИИ (нужен GEMINI_API_KEY или OPENAI_API_KEY)")
        self.clients = clients

    def models(self) -> list[str]:
        return [f"{c.name}:{m}" for c in self.clients for m in c.models()]

    async def generate(self, contents, system=None, tools=None, json_output=False) -> dict:
        errors = []
        for client in self.clients:
            try:
                return await client.generate(contents, system=system, tools=tools, json_output=json_output)
            except LLMError as e:
                errors.append(str(e))
                log.warning("%s не ответил, пробую следующего: %s", client.name, e)
        raise LLMError(" || ".join(errors))

    async def transcribe(self, data: bytes, mime: str) -> str:
        errors = []
        for client in self.clients:
            try:
                return await client.transcribe(data, mime)
            except LLMError as e:
                errors.append(str(e))
        raise LLMError(" || ".join(errors))
