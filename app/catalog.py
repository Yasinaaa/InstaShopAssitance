"""Каталог товаров: разбор таблицы, нормализация ссылок Instagram и текст для промпта.

Важно: колонка «Себестоимость» отбрасывается ещё при разборе таблицы,
поэтому она физически не может попасть ни в промпт, ни в ответ клиенту.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# ---------- Ссылки Instagram ----------

_POST_RE = re.compile(
    r"(?:instagram\.com|instagr\.am)/(?:[A-Za-z0-9_.]+/)?(?:p|reel|reels|tv)/([A-Za-z0-9_-]+)",
    re.IGNORECASE,
)
_STORY_RE = re.compile(
    r"(?:instagram\.com|instagr\.am)/stories/(?!highlights/)[A-Za-z0-9_.]+/(\d+)", re.IGNORECASE
)
_HIGHLIGHT_RE = re.compile(r"instagram\.com/stories/highlights/(\d+)", re.IGNORECASE)
_URL_RE = re.compile(r"https?://[^\s<>\"']+|(?:www\.)?instagram\.com/[^\s<>\"']+", re.IGNORECASE)


def link_key(url: str) -> str | None:
    """Превращает ссылку на пост/рилс/сториз в ключ для сравнения.

    https://www.instagram.com/p/ABC/?igsh=x    -> "post:ABC"
    https://www.instagram.com/reel/ABC/        -> "post:ABC"
    https://www.instagram.com/stories/shop/123 -> "story:123"
    """
    if not url:
        return None
    if m := _STORY_RE.search(url):
        return f"story:{m.group(1)}"
    if m := _HIGHLIGHT_RE.search(url):
        return f"highlight:{m.group(1)}"
    if m := _POST_RE.search(url):
        return f"post:{m.group(1)}"  # shortcode чувствителен к регистру
    return None


def extract_links(text: str) -> list[str]:
    """Все ссылки на Instagram из произвольного текста (или ячейки таблицы)."""
    if not text:
        return []
    found = []
    for raw in _URL_RE.findall(text):
        url = raw.rstrip(".,;)")
        if "instagr" in url.lower():
            found.append(url)
    return found


# ---------- Товары ----------


@dataclass
class Variant:
    size: str
    color: str
    price: str
    stock: int | None  # None — остаток не указан


@dataclass
class Product:
    article: str
    name: str
    composition: str = ""
    links: list[str] = field(default_factory=list)
    variants: list[Variant] = field(default_factory=list)

    @property
    def link_keys(self) -> set[str]:
        return {k for k in (link_key(u) for u in self.links) if k}

    @property
    def in_stock(self) -> bool:
        return any((v.stock or 0) > 0 for v in self.variants)

    @property
    def colors(self) -> list[str]:
        return _unique(v.color for v in self.variants if v.color)


def _unique(items) -> list:
    seen, out = set(), []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


# Заголовки колонок (без учёта регистра). Порядок важен: «себестоимость» проверяется раньше «цены».
_COLUMN_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("cost", ("себестоим", "cost")),
    ("article", ("артикул", "article", "sku")),
    ("name", ("название", "наименование", "name")),
    ("links", ("публикац", "ссылк", "link", "post")),
    ("size", ("размер", "size")),
    ("color", ("цвет", "color", "colour")),
    ("composition", ("состав", "composition", "material")),
    ("price", ("цена", "price")),
    ("stock", ("остаток", "количество", "наличие", "stock", "qty")),
]


def map_columns(header: list[str]) -> dict[str, int]:
    mapping: dict[str, int] = {}
    for idx, title in enumerate(header):
        t = title.strip().lower()
        if not t:
            continue
        for key, needles in _COLUMN_RULES:
            if any(n in t for n in needles):
                if key not in mapping:
                    mapping[key] = idx
                break
    mapping.pop("cost", None)  # себестоимость никогда не читаем
    return mapping


def _parse_stock(value: str) -> int | None:
    digits = re.sub(r"[^\d-]", "", value or "")
    if digits in ("", "-"):
        return None
    try:
        return max(int(digits), 0)
    except ValueError:
        return None


def parse_rows(rows: list[list[str]]) -> list[Product]:
    """rows[0] — заголовок. Каждая строка — вариант товара (артикул + размер + цвет)."""
    if not rows:
        return []
    cols = map_columns(rows[0])
    if "article" not in cols and "name" not in cols:
        raise ValueError("В таблице не найдены колонки «Артикул» или «Название»")

    def cell(row: list[str], key: str) -> str:
        idx = cols.get(key)
        if idx is None or idx >= len(row):
            return ""
        return str(row[idx]).strip()

    # Товар = артикул + название. Если у разных вещей по ошибке один артикул,
    # они не склеиваются в один товар, а остаются отдельными (и попадают в предупреждения).
    products: dict[tuple[str, str], Product] = {}
    first_by_article: dict[str, Product] = {}
    for row in rows[1:]:
        article = cell(row, "article") or cell(row, "name")
        if not article:
            continue
        name = cell(row, "name")
        if name:
            key = (article, name.lower())
            product = products.get(key)
        else:
            product = first_by_article.get(article)  # вариант без названия — к уже известному товару
            key = (article, product.name.lower() if product else article.lower())
        if product is None:
            product = Product(article=article, name=name or article)
            products[key] = product
            first_by_article.setdefault(article, product)
        if not product.composition:
            product.composition = cell(row, "composition")
        for url in extract_links(cell(row, "links")):
            if url not in product.links:
                product.links.append(url)
        product.variants.append(
            Variant(
                size=cell(row, "size"),
                color=cell(row, "color"),
                price=cell(row, "price"),
                stock=_parse_stock(cell(row, "stock")),
            )
        )
    return list(products.values())


def duplicate_articles(products: list[Product]) -> dict[str, list[str]]:
    """Артикулы, которые стоят у разных товаров: {артикул: [названия]}."""
    names: dict[str, list[str]] = {}
    for p in products:
        names.setdefault(p.article, []).append(p.name)
    return {article: n for article, n in names.items() if len(n) > 1}


class Catalog:
    def __init__(self, products: list[Product]):
        self.products = products
        self.duplicates = duplicate_articles(products)
        self._by_article = {p.article.lower(): p for p in products}
        self._by_key: dict[str, Product] = {}
        for p in products:
            for key in p.link_keys:
                self._by_key.setdefault(key, p)

    def get(self, article: str) -> Product | None:
        return self._by_article.get((article or "").strip().lower())

    def by_link(self, url: str) -> Product | None:
        key = link_key(url)
        return self._by_key.get(key) if key else None

    def by_key(self, key: str) -> Product | None:
        return self._by_key.get(key)

    def find_articles_in_text(self, text: str) -> list[Product]:
        """Артикулы, упомянутые в тексте (например, в подписи к посту)."""
        if not text:
            return []
        low = text.lower()
        found = []
        for article, product in self._by_article.items():
            if len(article) >= 3 and re.search(rf"(?<![\w-]){re.escape(article)}(?![\w-])", low):
                found.append(product)
        return found

    def to_prompt(self) -> str:
        """Каталог в компактном виде для системного промпта (без себестоимости)."""
        if not self.products:
            return "(каталог пуст)"
        lines = []
        for p in self.products:
            head = f"{p.article} | {p.name}"
            if p.article in self.duplicates:
                head += " (этот артикул по ошибке стоит у нескольких товаров — называй товар по названию)"
            if p.composition:
                head += f" | состав: {p.composition}"
            lines.append(head)
            for v in p.variants:
                parts = [x for x in (v.size and f"размер {v.size}", v.color) if x]
                label = ", ".join(parts) or "вариант"
                if v.stock is None:
                    stock = "остаток не указан"
                elif v.stock == 0:
                    stock = "нет в наличии"
                else:
                    stock = f"в наличии: {v.stock}"
                price = f"{v.price}" if v.price else "цена не указана"
                lines.append(f"  — {label}: {price}; {stock}")
        return "\n".join(lines)
