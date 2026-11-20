"""Случаи из реальной переписки с магазином."""

import json

import httpx
import respx

from app.catalog import Catalog, parse_rows
from app.instagram import IncomingMessage, SharedMedia

from .conftest import make_bot
from .test_flow import CUSTOMER, gemini_text, mock_platforms

HEADER = ["Артикул", "Название", "Публикации", "Размер", "Цвет", "Себестоимость", "Цена продажи", "Остаток"]


def test_same_article_for_different_items_is_not_merged():
    rows = [
        HEADER,
        ["ALF-001", "Сарафан", "https://www.instagram.com/p/Df4xFH1taiM/?x=1", "S", "бежевый", "2100", "5900 ₽", "2"],
        ["ALF-001", "Платье «Ләйсән»", "https://www.instagram.com/p/Df4xLPct5qD/", "M", "красный", "2100", "5900 ₽", "1"],
        ["ALF-001", "Рубашка Сылу", "https://www.instagram.com/p/Df4xRXlNpD_/?knvt=1", "M", "изумрудный", "2100", "5900 ₽", "3"],
        ["ALF-001", "", "", "L", "изумрудный", "2100", "5900 ₽", "1"],  # вариант без названия — к первому товару
    ]
    catalog = Catalog(parse_rows(rows))
    assert [p.name for p in catalog.products] == ["Сарафан", "Платье «Ләйсән»", "Рубашка Сылу"]
    shirt = catalog.by_link("https://www.instagram.com/p/Df4xRXlNpD_/?bqrl=MTFjcWh2MXp4aTBlYw==")
    assert shirt.name == "Рубашка Сылу"
    assert catalog.duplicates == {"ALF-001": ["Сарафан", "Платье «Ләйсән»", "Рубашка Сылу"]}
    assert "называй товар по названию" in catalog.to_prompt()
    assert len(catalog.products[0].variants) == 2


def test_shop_post_missing_from_sheet_is_not_called_unavailable(settings, run):
    async def scenario():
        with respx.mock(assert_all_called=False) as mock:
            mock_platforms(mock)
            mock.get("https://graph.instagram.com/v25.0/me/media").mock(
                return_value=httpx.Response(
                    200,
                    json={"data": [{
                        "id": "555",
                        "permalink": "https://www.instagram.com/p/NEWshirt1/",
                        "media_type": "IMAGE",
                        "media_url": "https://cdn.test/shirt.jpg",
                        "caption": "Полосатая рубашка",
                    }]},
                )
            )
            mock.get(url__regex=r"https://(cdn|lookaside)\.test/.*").mock(
                return_value=httpx.Response(200, content=b"not-an-image")
            )
            gem = mock.post(url__regex=r"generativelanguage.*").mock(return_value=gemini_text("Уточню у старшего менеджера"))
            bot, _, http = await make_bot(settings)
            await bot.on_message(
                IncomingMessage(
                    mid="r1",
                    customer_id=CUSTOMER,
                    text="Я про это https://www.instagram.com/p/NEWshirt1/?bqrl=abc",
                    links=["https://www.instagram.com/p/NEWshirt1/?bqrl=abc"],
                    shared=[SharedMedia("post", media_id="555", url="https://lookaside.test/p.jpg", title="Полосатая рубашка")],
                )
            )
            await bot.process(CUSTOMER)
            await http.aclose()

            assert gem.call_count == 1  # без эталонных фото картинку модели не показываем — сразу агент
            user_turn = json.loads(gem.calls[0].request.content)["contents"][-1]["parts"][0]["text"]
            assert "самого магазина" in user_turn and "Полосатая рубашка" in user_turn
            assert "ALF-001" not in user_turn

    run(scenario())
