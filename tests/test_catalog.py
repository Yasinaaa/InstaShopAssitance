from app.catalog import Catalog, extract_links, link_key, map_columns, parse_rows


def test_link_keys():
    assert link_key("https://www.instagram.com/p/AbC_1-2/?igsh=xyz") == "post:AbC_1-2"
    assert link_key("instagram.com/reel/AbC123") == "post:AbC123"
    assert link_key("https://www.instagram.com/shop.name/p/AbC123/") == "post:AbC123"
    assert link_key("https://instagram.com/stories/shop.name/3456789012/?utm=1") == "story:3456789012"
    assert link_key("https://www.instagram.com/stories/highlights/1789/") == "highlight:1789"
    assert link_key("https://example.com/p/AbC") is None


def test_extract_links_from_cell_and_text():
    cell = "https://www.instagram.com/p/A1/\nhttps://www.instagram.com/p/B2/, https://instagram.com/stories/x/99"
    assert len(extract_links(cell)) == 3
    assert extract_links("смотри www.instagram.com/p/C3/ спасибо!") == ["www.instagram.com/p/C3/"]


def test_cost_column_is_never_read():
    header = ["Артикул", "Название", "Себестоимость", "Цена продажи", "Остаток"]
    cols = map_columns(header)
    assert "cost" not in cols
    assert cols["price"] == 3

    rows = [header, ["X-1", "Платье", "1234567", "5000 ₽", "2"]]
    catalog = Catalog(parse_rows(rows))
    prompt = catalog.to_prompt()
    assert "5000 ₽" in prompt
    assert "1234567" not in prompt


def test_variants_grouped_by_article(settings):
    import csv

    rows = list(csv.reader(open(settings.catalog_csv_path, encoding="utf-8")))
    catalog = Catalog(parse_rows(rows))
    dress = catalog.get("alf-001")
    assert dress is not None
    assert len(dress.variants) == 3
    assert dress.in_stock
    assert not catalog.get("ALF-004").in_stock
    assert catalog.by_link("https://instagram.com/p/EXAMPLEpost1/?igsh=1").article == "ALF-001"
    assert catalog.by_link("https://www.instagram.com/stories/your_shop/3400000000000000001/").article == "ALF-001"
    assert catalog.by_link("https://www.instagram.com/reel/EXAMPLEreel2/").article == "ALF-002"
    assert [p.article for p in catalog.find_articles_in_text("Новинка! арт. ALF-003 уже в продаже")] == ["ALF-003"]
    assert "2100" not in catalog.to_prompt()  # себестоимость из примера


def test_empty_stock_cell():
    rows = [["Артикул", "Название", "Остаток"], ["A-1", "Жилет", ""]]
    assert "остаток не указан" in Catalog(parse_rows(rows)).to_prompt()
