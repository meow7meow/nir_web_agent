"""Тесты каталога mid.ru: parse_catalog (разметка как на живой странице),
find_office (детерминированный fuzzy: синонимы, падежи, префиксы) и
инструмент catalog_search (БД, TTL, кэш)."""
import pytest

from src.etiquette import RateLimiter, RobotsChecker
from src.store.db import Database
from src.tools import catalog, fetch_page
from src.tools.catalog import CatalogSearchTool, find_office, parse_catalog

# Разметка повторяет живую страницу каталога (2026-11-20):
# section.address-block = страна, группы div.address__office-* = офисы,
# пустые span.masha_index — шум. Австрия ПЕРЕД Австралией (как в каталоге),
# чтобы проверить: «Австрия» не спутана с «Австралией» (общий префикс «австр»).
CATALOG_HTML = """
<html><body>
<section class="address-block">
  <span class="address__country-header"><span class="masha_index a1" rel="15"></span>Австрийская Республика</span>
  <div class="address__office-name"><span class="masha_index a2" rel="16"></span>Посольство России в Австрии (Вена)</div>
  <div class="address__office-address"><span class="masha_index a3" rel="17"></span>Reisnerstrasse 45-47, 1030, Wien, Osterreich</div>
  <div class="address__office-web"><a href="https://austria.mid.ru/" target="_blank"><span class="masha_index a4" rel="18"></span>https://austria.mid.ru/</a></div>
  <div class="address__office-email"><a href="mailto:info.austria@mid.ru" target="_blank">info.austria@mid.ru</a></div>
  <div class="address__office-phone"><span class="masha_index a5" rel="19"></span>+43 1 514 42 88 11</div>
</section>
<section class="address-block">
  <span class="address__country-header">Австралия</span>
  <div class="address__office-name">Посольство России в Австралии (Канберра)</div>
  <div class="address__office-address">344 Lonsdale Street, Canberra</div>
  <div class="address__office-web"><a href="https://canberra.mid.ru/">canberra.mid.ru</a></div>
  <div class="address__office-email"><a href="mailto:info.canberra@mid.ru">info.canberra@mid.ru</a></div>
  <div class="address__office-phone">+61 2 6250 1111</div>
  <div class="address__office-name">Генеральное консульство России в Сиднее</div>
  <div class="address__office-address">Level 5, 11-13 Market Street, Sydney</div>
  <div class="address__office-phone">+61 2 9261 3133, +61 2 9261 3134</div>
</section>
</body></html>
"""

AUSTRIA = {
    "country": "Австрийская Республика",
    "name": "Посольство России в Австрии (Вена)",
    "address": "Reisnerstrasse 45-47, 1030, Wien, Osterreich",
    "url": "https://austria.mid.ru/",
    "email": "info.austria@mid.ru",
    "phones": ["+43 1 514 42 88 11"],
}
CANBERRA = {
    "country": "Австралия",
    "name": "Посольство России в Австралии (Канберра)",
    "address": "344 Lonsdale Street, Canberra",
    "url": "https://canberra.mid.ru/",
    "email": "info.canberra@mid.ru",
    "phones": ["+61 2 6250 1111"],
}
SYDNEY = {
    "country": "Австралия",
    "name": "Генеральное консульство России в Сиднее",
    "address": "Level 5, 11-13 Market Street, Sydney",
    "url": "",
    "email": "",
    "phones": ["+61 2 9261 3133, +61 2 9261 3134"],
}


# -- parse_catalog -------------------------------------------------------------
def test_parse_catalog_records():
    records = parse_catalog(CATALOG_HTML)
    assert len(records) == 3
    assert records[0] == AUSTRIA
    assert records[1] == CANBERRA


def test_parse_catalog_office_without_web():
    """Офис без сайта и e-mail: url/email — пустые строки (не ошибка)."""
    records = parse_catalog(CATALOG_HTML)
    assert records[2] == SYDNEY


def test_parse_catalog_ignores_noise():
    """Пустые span.masha_index не попадают ни в какое поле."""
    for rec in parse_catalog(CATALOG_HTML):
        blob = " ".join([rec["name"], rec["country"], rec["address"],
                         rec["email"], *rec["phones"]])
        assert "masha" not in blob


def test_parse_catalog_empty_html():
    assert parse_catalog("<html><body>нет секций</body></html>") == []


# -- find_office ---------------------------------------------------------------
def test_find_office_full_name():
    rec = find_office(parse_catalog(CATALOG_HTML), "Посольство России в Австрии")
    assert rec["url"] == "https://austria.mid.ru/"


def test_find_office_synonym_rf():
    """«РФ» — синоним «России» (в каталоге везде «России»)."""
    rec = find_office(parse_catalog(CATALOG_HTML), "Посольство РФ в Австрии")
    assert rec["url"] == "https://austria.mid.ru/"


def test_find_office_single_country_word():
    """Одно слово-страна: «Австрия» — Австрия, не Австралия (префикс «австр»)."""
    records = parse_catalog(CATALOG_HTML)
    assert find_office(records, "Австрия")["url"] == "https://austria.mid.ru/"
    assert find_office(records, "Австралия")["url"] == "https://canberra.mid.ru/"


def test_find_office_by_city():
    rec = find_office(parse_catalog(CATALOG_HTML), "Сидней")
    assert rec["name"] == "Генеральное консульство России в Сиднее"


def test_find_office_by_official_country_name():
    """Официальное название страны (из country-заголовка) тоже ищет."""
    rec = find_office(parse_catalog(CATALOG_HTML), "Австрийская Республика")
    assert rec["url"] == "https://austria.mid.ru/"


def test_find_office_not_found():
    assert find_office(parse_catalog(CATALOG_HTML), "Посольство в Нигерии") is None


def test_find_office_empty_query():
    assert find_office(parse_catalog(CATALOG_HTML), "   ") is None


# -- инструмент catalog_search --------------------------------------------------
@pytest.fixture()
def env(tmp_path):
    """Общая БД у fetch_page (page_cache) и catalog (таблица catalog)."""
    db = Database(str(tmp_path / "t.db"))
    db.init()
    sleeps: list[float] = []
    fetch_page.configure(
        db=db,
        headless_fetch=None,
        headless_browser=None,
        rate_limiter=RateLimiter(min_interval_s=1.0, sleep=sleeps.append),
        robots=RobotsChecker(fetch_text=lambda domain: ""),
    )
    # Счётчик headless-сборов чистим, дедуп-кэш обнуляем (модульный —
    # иначе тесты друг за другом «видят» чужой каталог).
    catalog.configure(
        db=db, dedup_s=120.0, catalog_ttl_s=0,
        cache={"records": [], "mono": 0.0},
    )
    yield db
    fetch_page.configure(
        db=None, headless_fetch=None, headless_browser=None,
        rate_limiter=RateLimiter(min_interval_s=1.0), robots=RobotsChecker(),
    )
    catalog.configure(
        db=None, dedup_s=120.0, catalog_ttl_s=0,
        cache={"records": [], "mono": 0.0},
    )


def make_tool(fetch_html: str):
    """Инструмент + фейковый headless-сбор (сетей нет)."""
    calls: list[tuple] = []

    def fake(url, proxy):
        calls.append((url, proxy))
        return fetch_html

    fetch_page.configure(headless_fetch=fake)
    return CatalogSearchTool(), calls


def test_tool_returns_record_and_fills_db(env):
    tool, calls = make_tool(CATALOG_HTML)
    out = tool.run({"query": "Посольство РФ в Австрии"})
    assert out == AUSTRIA
    assert calls == [(catalog.CATALOG_URL, None)]  # mid.ru → headless, без прокси
    rows = env.read("SELECT name, url FROM catalog ORDER BY name")
    assert len(rows) == 3  # каталог сохранён (запись — код модуля, БЗ-3)
    assert {"name": AUSTRIA["name"], "url": "https://austria.mid.ru/"} in rows


def test_tool_second_call_without_network(env):
    """Повтор внутри «прогона» — из дедуп-кэша, headless-сбор один раз."""
    tool, calls = make_tool(CATALOG_HTML)
    tool.run({"query": "Посольство РФ в Австрии"})
    out = tool.run({"query": "Сидней"})
    assert out == SYDNEY
    assert len(calls) == 1


def test_tool_live_catalog_per_run(env):
    """Живой каталог (ttl 0): отдельный «прогон» — отдельная сборка страницы
    (dedup_s=0 снимает внутри-прогонное ограничение, 2026-12-07)."""
    tool, calls = make_tool(CATALOG_HTML)
    catalog.configure(dedup_s=0)
    tool.run({"query": "Австрия"})
    env.write("UPDATE catalog SET checked_at = '2020-01-01T00:00:00+00:00'")
    tool.run({"query": "Австралия"})
    assert len(calls) == 2


def test_tool_ttl_cache_between_runs(env):
    """catalog_ttl_s > 0 — между «прогонами» таблица fresh, без сборки."""
    tool, calls = make_tool(CATALOG_HTML)
    catalog.configure(catalog_ttl_s=7 * 86400, dedup_s=0)
    tool.run({"query": "Австрия"})
    tool.run({"query": "Австралия"})  # из таблицы catalog, сбор один раз
    assert len(calls) == 1


def test_tool_empty_query(env):
    tool, _ = make_tool(CATALOG_HTML)
    with pytest.raises(Exception, match="пустое название"):
        tool.run({"query": "  "})


def test_tool_not_found_is_observation(env):
    """НД-2: «не найден» — ToolError-наблюдение, а не краш."""
    tool, _ = make_tool(CATALOG_HTML)
    with pytest.raises(Exception, match="не найден в каталоге"):
        tool.run({"query": "Посольство в Нигерии"})


def test_tool_parse_failure_is_observation(env):
    """Вёрстка поменялась и секций нет — ToolError с подсказкой (НД-2)."""
    tool, _ = make_tool("<html><body>новый дизайн без address-block</body></html>")
    with pytest.raises(Exception, match="не дал записей"):
        tool.run({"query": "Австрия"})


# -- catalog_register (объезд через веб-поиск, 2026-12-07) --------------------
def test_register_writes_web_search(env):
    """Найденный поиском сайт — в каталог с source='web_search'."""
    from src.tools.catalog import CatalogRegisterTool

    out = CatalogRegisterTool().run({
        "name": "Представительство РФ в Санкт-Петербурге",
        "url": "https://spb.mid.ru/",
        "country": "Россия",
        "address": "Литейный пр., 4",
        "email": "spb@mid.ru",
        "phones": ["+7 812 300-00-00"],
    })
    assert out == {"registered": True,
                   "name": "Представительство РФ в Санкт-Петербурге",
                   "url": "https://spb.mid.ru/", "source": "web_search"}
    rows = env.read("SELECT name, url, country, source FROM catalog")
    assert len(rows) == 1
    assert rows[0]["source"] == "web_search"
    assert rows[0]["url"] == "https://spb.mid.ru/"


def test_register_upsert_same_office(env):
    """Повторная регистрация того же офиса — обновление, не дубль."""
    from src.tools.catalog import CatalogRegisterTool

    t = CatalogRegisterTool()
    t.run({"name": "Офис", "url": "https://office.example/"})
    t.run({"name": "Офис", "url": "https://office.example/",
           "address": "Новый адрес"})
    rows = env.read("SELECT address FROM catalog")
    assert len(rows) == 1
    assert rows[0]["address"] == "Новый адрес"


def test_register_invalid_url(env):
    """Не-URL в каталог не попадает (БЗ-1: недоверенный веб-контент)."""
    from src.tools.catalog import CatalogRegisterTool

    with pytest.raises(Exception, match="не похоже на URL"):
        CatalogRegisterTool().run(
            {"name": "Офис", "url": "javascript:alert(1)"})


def test_register_empty_name(env):
    from src.tools.catalog import CatalogRegisterTool

    with pytest.raises(Exception, match="пустое название"):
        CatalogRegisterTool().run({"name": "  ", "url": "https://x.example/"})


def test_register_no_db(env):
    """БД не настроена — ToolError-наблюдение (НД-2)."""
    from src.tools.catalog import CatalogRegisterTool

    catalog.configure(db=None)
    try:
        with pytest.raises(Exception, match="база данных не настроена"):
            CatalogRegisterTool().run(
                {"name": "Офис", "url": "https://x.example/"})
    finally:
        catalog.configure(db=env)
