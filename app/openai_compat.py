"""Клиент OpenAI-совместимых API: Groq (бесплатно), OpenRouter, OpenAI и другие.

Переводит сообщения из внутреннего формата (как у Gemini) в формат Chat Completions и обратно.
По умолчанию настроен на Groq: https://console.groq.com
"""

from __future__ import annotations

import json
import logging
import re

import httpx

from .config import Settings
from .llm import (
    REQUEST_TIMEOUT,
    TIMEOUT_STATUS,
    LLMError,
    ProviderClient,
    Retryable,
    Unsupported,
    clean_model_names,
)

log = logging.getLogger(__name__)

_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)


class OpenAICompatClient(ProviderClient):
    def __init__(self, settings: Settings, http: httpx.AsyncClient):
        self.settings = settings
        self.http = http
        self.base_url = settings.openai_base_url.rstrip("/")
        self.name = _provider_name(self.base_url)

    def models(self) -> list[str]:
        return clean_model_names(self.settings.openai_model, self.settings.openai_fallback_model)

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.settings.openai_api_key}"}

    async def _call(self, model, contents, system, tools, json_output, with_json_mode=True) -> dict:
        body: dict = {"model": model, "messages": to_messages(contents, system)}
        if tools:
            body["tools"] = [{"type": "function", "function": t} for t in tools]
        if json_output and with_json_mode:
            body["response_format"] = {"type": "json_object"}

        try:
            r = await self.http.post(
                f"{self.base_url}/chat/completions", headers=self._headers(), json=body, timeout=REQUEST_TIMEOUT
            )
        except httpx.TimeoutException as e:
            raise Retryable(TIMEOUT_STATUS, f"нет ответа за {REQUEST_TIMEOUT} с") from e
        except httpx.HTTPError as e:
            raise Retryable(0, f"сеть: {e}") from e

        if r.status_code in (404, 429, 500, 502, 503, 504):
            raise Retryable(r.status_code, _error_message(r))
        if r.status_code == 400 and json_output and with_json_mode and "response_format" in r.text:
            return await self._call(model, contents, system, tools, json_output, with_json_mode=False)
        if r.status_code != 200:
            raise LLMError(f"{model}: {r.status_code}: {_error_message(r)}")

        choices = r.json().get("choices") or []
        if not choices:
            raise LLMError(f"{model}: пустой ответ")
        return from_message(choices[0].get("message") or {})

    async def transcribe(self, data: bytes, mime: str) -> str:
        model = self.settings.openai_transcribe_model
        if not model:
            raise Unsupported(f"{self.name}: модель для голосовых не задана")
        ext = {"audio/mpeg": "mp3", "audio/ogg": "ogg", "audio/wav": "wav", "audio/webm": "webm"}.get(mime, "m4a")
        try:
            r = await self.http.post(
                f"{self.base_url}/audio/transcriptions",
                headers=self._headers(),
                data={"model": model, "response_format": "json"},
                files={"file": (f"voice.{ext}", data, mime or "audio/mp4")},
                timeout=REQUEST_TIMEOUT * 2,
            )
        except httpx.HTTPError as e:
            raise LLMError(f"{self.name}: расшифровка не удалась: {e}") from e
        if r.status_code != 200:
            raise LLMError(f"{self.name}: расшифровка {r.status_code}: {_error_message(r)}")
        return (r.json().get("text") or "").strip()


# ---------- перевод форматов ----------


def to_messages(contents: list[dict], system: str | None) -> list[dict]:
    messages: list[dict] = []
    if system:
        messages.append({"role": "system", "content": system})
    pending_ids: list[str] = []  # id вызовов, на которые ещё не пришёл ответ
    counter = 0

    for content in contents:
        role = content.get("role", "user")
        parts = content.get("parts", [])

        if role == "model":
            text = "".join(p.get("text", "") for p in parts if "text" in p and not p.get("thought"))
            calls = []
            for p in parts:
                if "functionCall" not in p:
                    continue
                call = p["functionCall"]
                call_id = call.get("id") or f"call_{counter}"
                counter += 1
                pending_ids.append(call_id)
                calls.append(
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {
                            "name": call.get("name", ""),
                            "arguments": json.dumps(call.get("args") or {}, ensure_ascii=False),
                        },
                    }
                )
            message: dict = {"role": "assistant", "content": text or None}
            if calls:
                message["tool_calls"] = calls
            messages.append(message)
            continue

        # role == "user": ответы инструментов идут отдельными сообщениями role=tool
        user_parts = []
        for p in parts:
            if "functionResponse" in p:
                response = p["functionResponse"]
                call_id = response.get("id") or (pending_ids.pop(0) if pending_ids else f"call_{counter}")
                if call_id in pending_ids:
                    pending_ids.remove(call_id)
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "content": json.dumps(response.get("response") or {}, ensure_ascii=False),
                    }
                )
            elif "text" in p:
                user_parts.append({"type": "text", "text": p["text"]})
            elif "inline_data" in p:
                mime = p["inline_data"].get("mime_type", "")
                if not mime.startswith("image/"):
                    raise Unsupported(f"вложение {mime} не поддерживается")
                user_parts.append(
                    {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{p['inline_data']['data']}"}}
                )
        if user_parts:
            only_text = all(x["type"] == "text" for x in user_parts)
            messages.append(
                {
                    "role": "user",
                    "content": "\n".join(x["text"] for x in user_parts) if only_text else user_parts,
                }
            )
    return messages


def from_message(message: dict) -> dict:
    parts = []
    text = _THINK_RE.sub("", message.get("content") or "").strip()
    if text:
        parts.append({"text": text})
    for call in message.get("tool_calls") or []:
        function = call.get("function") or {}
        try:
            args = json.loads(function.get("arguments") or "{}")
        except json.JSONDecodeError:
            args = {}
        parts.append({"functionCall": {"name": function.get("name", ""), "args": args, "id": call.get("id", "")}})
    return {"role": "model", "parts": parts}


def _provider_name(base_url: str) -> str:
    for marker, name in (("groq", "Groq"), ("openrouter", "OpenRouter"), ("openai.com", "OpenAI")):
        if marker in base_url:
            return name
    return "OpenAI-совместимый API"


def _error_message(r: httpx.Response) -> str:
    try:
        error = r.json().get("error", {})
        if isinstance(error, dict):
            return str(error.get("message") or error)[:300]
        return str(error)[:300]
    except ValueError:
        return r.text[:300]
