"""Понимаем, о каком товаре речь: ссылка, пересланный пост, ответ на сториз, скриншот, голосовое.

Результат — короткие служебные заметки для агента вида
"[Система: клиент прислал скриншот. Это товар A-001 «Платье Ләйсән».]"
Сначала пробуем точные способы (ссылка, ID публикации), и только потом — сравнение картинок.
"""

from __future__ import annotations

import io
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from .catalog import Catalog, Product, link_key
from .config import PROMPTS_DIR, Settings
from .llm import LLMError, ProviderClient, image_part, text_part
from .instagram import IncomingMessage, InstagramClient, SharedMedia

log = logging.getLogger(__name__)

MAX_IMAGES_PER_MESSAGE = 3
TILE = 256  # размер клетки коллажа с фото товаров


@dataclass
class Resolution:
    notes: list[str] = field(default_factory=list)
    articles: list[str] = field(default_factory=list)
    transcript: str = ""

    def add(self, note: str, product: Product | None = None) -> None:
        self.notes.append(note)
        if product and product.article not in self.articles:
            self.articles.append(product.article)


def product_label(p: Product) -> str:
    return f"{p.article} «{p.name}»"


def shrink_image(data: bytes, max_side: int = 512) -> bytes | None:
    """Уменьшаем картинку, чтобы экономить токены бесплатного лимита."""
    try:
        img = Image.open(io.BytesIO(data))
        img = img.convert("RGB")
        img.thumbnail((max_side, max_side))
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=85)
        return out.getvalue()
    except Exception:
        return None


def shop_post_not_in_catalog(what: str, caption: str) -> str:
    extra = f" Подпись к публикации: «{caption.strip()[:200]}»." if caption and caption.strip() else ""
    return (
        f"Клиент прислал {what} самого магазина, но товара из неё нет в каталоге (таблицу ещё не заполнили).{extra} "
        "Не говори, что такого товара нет: скажи, что уточнишь у старшего менеджера, и передай диалог (reason: other)."
    )


def make_collage(images: list[bytes], tile: int = TILE) -> bytes:
    """Склеивает фото товаров в одну картинку с номерами 1, 2, 3…

    Одна картинка вместо десятка — меньше токенов и работает с моделями,
    которые принимают не больше 2–3 изображений за запрос (например, на Groq).
    """
    cols = min(4, len(images)) or 1
    rows = (len(images) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * tile, rows * tile), "white")
    draw = ImageDraw.Draw(sheet)
    try:
        font = ImageFont.load_default(size=tile // 7)
    except TypeError:  # старый Pillow
        font = ImageFont.load_default()
    for index, data in enumerate(images):
        x, y = (index % cols) * tile, (index // cols) * tile
        try:
            img = Image.open(io.BytesIO(data)).convert("RGB")
            img.thumbnail((tile - 8, tile - 8))
            sheet.paste(img, (x + (tile - img.width) // 2, y + (tile - img.height) // 2))
        except Exception:
            pass
        label = str(index + 1)
        box = draw.textbbox((0, 0), label, font=font)
        w, h = box[2] - box[0] + 12, box[3] - box[1] + 12
        draw.rectangle([x + 4, y + 4, x + 4 + w, y + 4 + h], fill="black")
        draw.text((x + 10, y + 8 - box[1]), label, fill="white", font=font)
        draw.rectangle([x, y, x + tile - 1, y + tile - 1], outline="#cccccc")
    out = io.BytesIO()
    sheet.save(out, format="JPEG", quality=85)
    return out.getvalue()


class ProductMatcher:
    def __init__(self, settings: Settings, llm: ProviderClient, instagram: InstagramClient | None):
        self.settings = settings
        self.llm = llm
        self.instagram = instagram
        self._ref_cache: dict[str, tuple[float, bytes | None]] = {}
        self._visual_prompt = (PROMPTS_DIR / "visual_match.md").read_text(encoding="utf-8")

    async def resolve(self, msg: IncomingMessage, catalog: Catalog) -> Resolution:
        res = Resolution()

        for url in msg.links:
            key = link_key(url)
            product = catalog.by_key(key) if key else None
            if product:
                res.add(f"Клиент прислал ссылку на публикацию товара {product_label(product)}.", product)
            elif key and key.startswith("highlight:"):
                res.add("Клиент прислал ссылку на «Актуальное» — конкретный товар по ней не определить.")
            elif key:
                info = await self.instagram.media_by_key(key) if self.instagram else None
                if info:
                    res.add(shop_post_not_in_catalog("ссылку на публикацию", info.caption))
                else:
                    res.add("Клиент прислал ссылку на публикацию, которой нет в каталоге магазина.")

        for shared in msg.shared:
            await self._resolve_shared(shared, catalog, res)

        for url in msg.images[:MAX_IMAGES_PER_MESSAGE]:
            data = await self._download(url)
            if data is None:
                res.add("Клиент прислал картинку, но её не удалось открыть.")
                continue
            await self._visual_match(data, catalog, res, source="скриншот/фото")

        for url in msg.audio[:1]:
            res.transcript = await self._transcribe(url)
            if res.transcript:
                res.add(f"Клиент прислал голосовое сообщение. Расшифровка: «{res.transcript}»")
            else:
                res.add("Клиент прислал голосовое сообщение, но его не удалось расшифровать.")

        if msg.videos:
            res.add("Клиент прислал видео — видео ты смотреть не умеешь.")
        return res

    async def match_image(self, data: bytes, catalog: Catalog, source: str = "фото") -> Resolution:
        """Сопоставить картинку с каталогом (используется и в локальном чате)."""
        res = Resolution()
        await self._visual_match(data, catalog, res, source=source)
        return res

    # ---------- пересланные публикации и сториз ----------

    async def _resolve_shared(self, shared: SharedMedia, catalog: Catalog, res: Resolution) -> None:
        if shared.kind == "story_mention":
            res.add("Клиент упомянул магазин в своей сторис.")
            return

        what = {"post": "публикацию", "reel": "рилс", "story_reply": "ответ на сториз магазина"}[shared.kind]
        # 1) ID публикации -> ссылка -> каталог
        info = None
        if shared.media_id and self.instagram:
            info = await self.instagram.media_by_id(shared.media_id)
            if info and (product := catalog.by_key(info.key)):
                res.add(f"Клиент прислал {what}: это товар {product_label(product)}.", product)
                return
        caption = (info.caption if info else "") or shared.title
        # 2) артикул в подписи к посту
        found = catalog.find_articles_in_text(caption)
        if len(found) == 1:
            res.add(f"Клиент прислал {what}: в подписи указан товар {product_label(found[0])}.", found[0])
            return
        # 3) сравнение картинки (у рилс по ссылке видео — не сравниваем)
        if shared.url and shared.kind != "reel":
            data = await self._download(shared.url)
            if data and await self._visual_match(data, catalog, res, source=what, report_failure=not info):
                return
        if info:
            # публикация магазина есть, а в таблице её нет — не говорим «нет такого товара»
            res.add(shop_post_not_in_catalog(what, caption))
        elif not res.notes or not res.notes[-1].startswith(f"Клиент прислал {what}"):
            extra = f" Подпись к публикации: «{caption[:200]}»." if caption else ""
            res.add(f"Клиент прислал {what}, но товар определить не удалось.{extra}")

    # ---------- сравнение картинок ----------

    async def _visual_match(
        self, data: bytes, catalog: Catalog, res: Resolution, source: str, report_failure: bool = True
    ) -> bool:
        """Сопоставляет картинку с фото товаров. True — товар найден (заметка добавлена)."""
        client_img = shrink_image(data)
        if client_img is None:
            if report_failure:
                res.add(f"Клиент прислал {source}, но это не картинка.")
            return False

        candidates = await self._candidates(catalog)
        if not candidates:
            # без эталонных фото модель может только гадать — не просим её об этом
            if report_failure:
                res.add(f"Клиент прислал {source}, но фото товаров для сравнения нет — товар определить не удалось.")
            return False
        parts = [text_part("Изображение от клиента:"), image_part(client_img)]
        with_images = {id(product) for product, _ in candidates}
        if candidates:
            listing = "\n".join(
                f"{i}. {p.article}: {p.name}; цвета: {', '.join(p.colors) or '—'}"
                for i, (p, _) in enumerate(candidates, start=1)
            )
            parts.append(text_part("Коллаж с фото товаров магазина. Номер на фото — номер в списке:\n" + listing))
            parts.append(image_part(make_collage([ref for _, ref in candidates])))
        rest = [f"{p.article}: {p.name}" for p in catalog.products if id(p) not in with_images]
        if rest:
            parts.append(text_part("Товары без фото (сопоставляй только по тексту на изображении):\n" + "\n".join(rest)))

        try:
            answer = await self.llm.generate_json(parts, system=self._visual_prompt)
        except LLMError:
            log.exception("Ошибка сравнения картинок")
            if report_failure:
                res.add(f"Клиент прислал {source}, но распознать товар сейчас не получилось.")
            return False

        # по номеру клетки коллажа товар определяется однозначно, даже если артикулы повторяются
        product = None
        try:
            number = int(answer.get("number"))
            if 1 <= number <= len(candidates):
                product = candidates[number - 1][0]
        except (TypeError, ValueError):
            pass
        if product is None:
            product = catalog.get(str(answer.get("article") or ""))
        confidence = str(answer.get("confidence", "low")).lower()
        description = str(answer.get("description", "")).strip()
        if product and confidence == "high":
            res.add(f"Клиент прислал {source}: на нём товар {product_label(product)}.", product)
            return True
        if product and confidence == "medium":
            res.add(
                f"Клиент прислал {source}: похоже на {product_label(product)}, но не точно — уточни у клиента.",
                product,
            )
            return True
        if report_failure:
            extra = f" На изображении: {description}." if description else ""
            res.add(f"Клиент прислал {source}, но товар из каталога определить не удалось.{extra}")
        return False

    async def _candidates(self, catalog: Catalog) -> list[tuple[Product, bytes]]:
        """Эталонные фото товаров: из публикаций магазина или из локальной папки."""
        ordered = sorted(catalog.products, key=lambda p: not p.in_stock)  # сначала то, что в наличии
        result = []
        for product in ordered:
            if len(result) >= self.settings.visual_max_candidates:
                break
            ref = await self._reference_image(product)
            if ref:
                result.append((product, ref))
        return result

    async def _reference_image(self, product: Product) -> bytes | None:
        cached = self._ref_cache.get(product.article)
        if cached and time.monotonic() - cached[0] < 3600:
            return cached[1]

        ref: bytes | None = None
        if self.settings.reference_images_dir:
            folder = Path(self.settings.reference_images_dir)
            for ext in ("jpg", "jpeg", "png", "webp"):
                path = folder / f"{product.article}.{ext}"
                if path.exists():
                    ref = shrink_image(path.read_bytes(), 384)
                    break
        if ref is None and self.instagram:
            for key in sorted(product.link_keys, key=lambda k: not k.startswith("post:")):
                info = await self.instagram.media_by_key(key)
                if info and info.image_url:
                    data = await self._download(info.image_url)
                    ref = shrink_image(data, 384) if data else None
                    if ref:
                        break
        self._ref_cache[product.article] = (time.monotonic(), ref)
        return ref

    # ---------- вспомогательное ----------

    async def _download(self, url: str) -> bytes | None:
        if not self.instagram or not url:
            return None
        got = await self.instagram.download(url)
        return got[0] if got else None

    async def _transcribe(self, url: str) -> str:
        if not self.instagram:
            return ""
        got = await self.instagram.download(url)
        if not got:
            return ""
        data, mime = got
        if not mime.startswith("audio/"):
            mime = "audio/mp4"
        try:
            return await self.llm.transcribe(data, mime)
        except LLMError:
            log.exception("Не удалось расшифровать голосовое")
            return ""
