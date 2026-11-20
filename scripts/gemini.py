"""Клиент Gemini API (REST generateContent) без SDK.

Особенности моделей Gemini 3.x, которые здесь учтены:
- temperature/top_p/top_k не передаются (устарели);
- части ответа модели (включая thoughtSignature) возвращаются в историю как есть,
  иначе следующий шаг вызова функций вернёт ошибку 400;
- если вызов функции сделала другая модель (без thoughtSignature), подставляем
  служебную подпись, которую Gemini разрешает для таких случаев.
"""

from __future__ import annotations

import copy

import httpx

from .config import Settings
from .llm import (  # noqa: F401 — реэкспорт для обратной совместимости
    REQUEST_TIMEOUT,
    TIMEOUT_STATUS,
    LLMError,
    ProviderClient,
    Retryable,
    clean_model_names,
    function_calls,
    image_part,
    media_part,
    parse_json,
    response_text,
    text_part,
)

GeminiError = LLMError
API_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
FOREIGN_CALL_SIGNATURE = "skip_thought_signature_validator"


class GeminiClient(ProviderClient):
    name = "Gemini"

    def __init__(self, settings: Settings, http: httpx.AsyncClient):
        self.settings = settings
        self.http = http

    def models(self) -> list[str]:
        return clean_model_names(self.settings.gemini_model, self.settings.gemini_fallback_model)

    async def _call(self, model, contents, system, tools, json_output, with_thinking=True) -> dict:
        body: dict = {"contents": _prepare_contents(contents)}
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}
        if tools:
            body["tools"] = [{"functionDeclarations": tools}]
        gen: dict = {}
        if json_output:
            gen["responseMimeType"] = "application/json"
        if with_thinking and self.settings.gemini_thinking_level:
            gen["thinkingConfig"] = {"thinkingLevel": self.settings.gemini_thinking_level}
        if gen:
            body["generationConfig"] = gen

        try:
            r = await self.http.post(
                API_URL.format(model=model),
                headers={"x-goog-api-key": self.settings.gemini_api_key},
                json=body,
                timeout=REQUEST_TIMEOUT,
            )
        except httpx.TimeoutException as e:
            raise Retryable(TIMEOUT_STATUS, f"нет ответа за {REQUEST_TIMEOUT} с") from e
        except httpx.HTTPError as e:
            raise Retryable(0, f"сеть: {e}") from e
        if r.status_code in (404, 429, 500, 502, 503, 504):
            raise Retryable(r.status_code, _error_message(r))
        if r.status_code == 400 and with_thinking and "thinking" in r.text.lower():
            # модель не поддерживает выбранный уровень размышлений — повторяем без него
            return await self._call(model, contents, system, tools, json_output, with_thinking=False)
        if r.status_code != 200:
            raise LLMError(f"{model}: {r.status_code}: {_error_message(r)}")

        data = r.json()
        candidates = data.get("candidates") or []
        if not candidates or "content" not in candidates[0]:
            reason = (candidates[0].get("finishReason") if candidates else None) or data.get(
                "promptFeedback", {}
            )
            raise LLMError(f"Пустой ответ модели: {reason}")
        content = candidates[0]["content"]
        content.setdefault("role", "model")
        content.setdefault("parts", [])
        return content

    async def transcribe(self, data: bytes, mime: str) -> str:
        content = await self.generate(
            [
                {
                    "role": "user",
                    "parts": [
                        media_part(data, mime),
                        text_part(
                            "Расшифруй это голосовое сообщение дословно. Язык — русский или татарский. "
                            "Верни только текст сообщения без пояснений."
                        ),
                    ],
                }
            ]
        )
        return response_text(content)


def _prepare_contents(contents: list[dict]) -> list[dict]:
    """Вызовы функций, сделанные другим провайдером, получают служебную подпись."""
    if not any("functionCall" in p and "thoughtSignature" not in p for c in contents for p in c.get("parts", [])):
        return contents
    prepared = copy.deepcopy(contents)
    for content in prepared:
        seen_call = False
        for part in content.get("parts", []):
            if "functionCall" in part:
                if not seen_call and "thoughtSignature" not in part:
                    part["thoughtSignature"] = FOREIGN_CALL_SIGNATURE
                seen_call = True
    return prepared


def _error_message(r: httpx.Response) -> str:
    try:
        error = r.json().get("error", {})
        return f"{error.get('status', '')} {error.get('message', '')}".strip()[:300]
    except (ValueError, AttributeError):
        return r.text[:300]
