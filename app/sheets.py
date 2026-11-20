"""Google Sheets: чтение каталога и журнал передач менеджеру.

Авторизация — сервисный аккаунт Google. Токен подписывается локально (self-signed JWT),
поэтому лишних библиотек и запросов к OAuth-серверу не нужно.
"""

from __future__ import annotations

import asyncio
import csv
import io
import logging
import re
import time
from pathlib import Path
from urllib.parse import quote

import httpx
from google.auth import jwt

from .catalog import Catalog, parse_rows
from .config import Settings, sheets_setup_problem

log = logging.getLogger(__name__)

SHEETS_API = "https://sheets.googleapis.com/v4/spreadsheets"


class SheetsClient:
    def __init__(self, sheet_id: str, service_account_info: dict, http: httpx.AsyncClient):
        self.sheet_id = sheet_id
        self.http = http
        self._creds = jwt.Credentials.from_service_account_info(
            service_account_info, audience="https://sheets.googleapis.com/"
        )

    def _token(self) -> str:
        if not self._creds.valid:
            self._creds.refresh(None)  # подпись локальная, сеть не нужна
        return self._creds.token if isinstance(self._creds.token, str) else self._creds.token.decode()

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self._token()}"}

    @staticmethod
    def _range(sheet: str, cells: str = "") -> str:
        name = "'" + sheet.replace("'", "''") + "'"
        return quote(f"{name}!{cells}" if cells else name, safe="")

    async def get_values(self, sheet: str, cells: str = "") -> list[list[str]]:
        url = f"{SHEETS_API}/{self.sheet_id}/values/{self._range(sheet, cells)}"
        r = await self.http.get(url, headers=self._headers(), params={"valueRenderOption": "FORMATTED_VALUE"})
        r.raise_for_status()
        return r.json().get("values", [])

    async def append_row(self, sheet: str, values: list) -> int | None:
        """Добавляет строку и возвращает её номер."""
        url = f"{SHEETS_API}/{self.sheet_id}/values/{self._range(sheet, 'A1')}:append"
        r = await self.http.post(
            url,
            headers=self._headers(),
            params={"valueInputOption": "USER_ENTERED", "insertDataOption": "INSERT_ROWS"},
            json={"values": [values]},
        )
        r.raise_for_status()
        updated = r.json().get("updates", {}).get("updatedRange", "")
        m = re.search(r"![A-Z]+(\d+)", updated)
        return int(m.group(1)) if m else None

    async def ensure_sheet(self, sheet: str) -> None:
        """Создаёт вкладку, если её ещё нет."""
        r = await self.http.get(
            f"{SHEETS_API}/{self.sheet_id}", headers=self._headers(), params={"fields": "sheets.properties.title"}
        )
        r.raise_for_status()
        titles = {s["properties"]["title"] for s in r.json().get("sheets", [])}
        if sheet in titles:
            return
        r = await self.http.post(
            f"{SHEETS_API}/{self.sheet_id}:batchUpdate",
            headers=self._headers(),
            json={"requests": [{"addSheet": {"properties": {"title": sheet}}}]},
        )
        r.raise_for_status()

    async def update_cell(self, sheet: str, cell: str, value: str) -> None:
        url = f"{SHEETS_API}/{self.sheet_id}/values/{self._range(sheet, cell)}"
        r = await self.http.put(
            url, headers=self._headers(), params={"valueInputOption": "USER_ENTERED"}, json={"values": [[value]]}
        )
        r.raise_for_status()


class CatalogStore:
    """Каталог с кэшем. Источник — Google-таблица или локальный CSV (для тестов)."""

    def __init__(self, settings: Settings, sheets: SheetsClient | None):
        self.settings = settings
        self.sheets = sheets
        self._catalog: Catalog | None = None
        self._loaded_at = 0.0
        self._lock = asyncio.Lock()

    async def get(self) -> Catalog:
        async with self._lock:
            fresh = time.monotonic() - self._loaded_at < self.settings.catalog_cache_seconds
            if self._catalog is not None and fresh:
                return self._catalog
            try:
                rows = await self._load_rows()
                self._catalog = Catalog(parse_rows(rows))
                self._loaded_at = time.monotonic()
                log.info("Каталог загружен: %d товаров", len(self._catalog.products))
                for article, names in self._catalog.duplicates.items():
                    log.warning(
                        "В таблице артикул %s стоит у разных товаров: %s — дай каждому свой артикул",
                        article,
                        ", ".join(names),
                    )
            except Exception:
                log.exception("Не удалось загрузить каталог")
                if self._catalog is None:
                    raise
                # если таблица временно недоступна — работаем со старой копией
            return self._catalog

    async def _load_rows(self) -> list[list[str]]:
        if self.settings.catalog_csv_path:
            text = Path(self.settings.catalog_csv_path).read_text(encoding="utf-8-sig")
            return [row for row in csv.reader(io.StringIO(text))]
        if not self.sheets:
            problem = sheets_setup_problem(self.settings) or "Google-таблица не настроена"
            raise RuntimeError(f"Каталог не загружен: {problem}. Для теста без таблицы укажи CATALOG_CSV_PATH.")
        return await self.sheets.get_values(self.settings.catalog_sheet_name)
