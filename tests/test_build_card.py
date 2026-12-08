"""Тесты build_card: сайт перекрывает mid.ru (ФТ-3.7), конфликт — в журнал
(не усреднение), каталог — фолбэк (confidence 0.4), missing явный (ФТ-3.8),
телефоны каталога → E.164, валидация и сохранение в cards (БЗ-3)."""
import json

import pytest

from src.store.db import Database
from src.tools import build_card
from src.tools.base import ToolError
from src.tools.build_card import BuildCardTool, _card_type, assemble_card

CATALOG_ROW = {
    "url": "https://austria.mid.ru",
    "name": "Посольство России в Австрии (Вена)",
    "country": "Австрийская Республика",
    "address": "Prinz-Eugen-Straße 28, 1010 Wien",
    "email": "info.austria@mid.ru",
    "phones": '["+43/1/712 32 33"]',  # в каталоге не E.164 — нормализуется
    "checked_at": "2026-11-20T00:00:00+00:00",
}


def _extracted(**over):
    base = {
        "fields": {
            "website": {"value": "https://austria.mid.ru", "level": "l2_heuristic",
                        "confidence": 0.7, "pages": ["https://austria.mid.ru/"]},
            "email": {"value": ["info.austria@mid.ru", "consulate.austria@mid.ru"],
                      "level": "l2_heuristic", "confidence": 0.7, "pages": []},
            "address": {"value": "Reisnerstrasse 45-47, 1030, Wien",
                        "level": "l2_heuristic", "confidence": 0.7, "pages": []},
            "phones": {"value": ["+4317123233", "+4317121229"],
                       "level": "l2_heuristic", "confidence": 0.7, "pages": []},
        },
        "missing": ["head", "working_hours"],
        "pages": {"ok": 20, "errors": []},
    }
    base.update(over)
    return base


# -- assemble_card (чистая функция) --------------------------------------------------

def test_site_overrides_mid_and_conflict_is_logged():
    """ФТ-3.7: адрес сайта != адрес каталога — берём сайт, расхождение —
    в conflicts_with_mid (НЕ усредняем)."""
    card = assemble_card(CATALOG_ROW, _extracted(), "r1")
    assert card["address"] == "Reisnerstrasse 45-47, 1030, Wien"
    assert card["fields_provenance"]["address"] == {
        "source": "сайт представительства", "level": "l2_heuristic",
        "confidence": 0.7,
    }
    conflict = next(c for c in card["conflicts_with_mid"] if c["field"] == "address")
    assert conflict["mid_value"] == "Prinz-Eugen-Straße 28, 1010 Wien"
    assert conflict["site_value"] == "Reisnerstrasse 45-47, 1030, Wien"


def test_list_conflict_only_when_catalog_has_unconfirmed_values():
    """Каталог ⊆ сайта — не конфликт (каталог неполный); телефон из каталога,
    которого нет на сайте, — конфликт (Живой прогон 2026-11-20)."""
    card = assemble_card(CATALOG_ROW, _extracted(), "r1")
    assert not [c for c in card["conflicts_with_mid"] if c["field"] == "phones"]
    # каталог {+4317123233} ⊆ сайта {+4317123233, +4317121229} — неполнота, не расхождение

    stale = dict(CATALOG_ROW, phones='["+4317123233", "+4317129999"]')
    card2 = assemble_card(stale, _extracted(), "r1")
    conflict = next(c for c in card2["conflicts_with_mid"] if c["field"] == "phones")
    assert "+4317129999" in conflict["mid_value"]  # сайт его не подтверждает


def test_scalar_conflict_ignores_diacritics_and_url_path():
    """«Österreich» vs «Osterreich» — одна улица; запятые — форматирование;
    «https://x/ru/…» vs «https://x» — один сайт (сравниваем домен: в каталоге
    URL раздела, на сайте корень); каталожный email ⊆ сайта — неполнота.
    Всё вместе → конфликтов нет (ловшиеся живым прогоном 2026-11-20)."""
    row = dict(CATALOG_ROW,
               address="Reisnerstrasse 45-47, 1030, Wien, Osterreich",
               url="https://austria.mid.ru/ru/kontakty/")
    ext = _extracted()
    ext["fields"]["address"]["value"] = "Reisnerstrasse 45-47 1030 Wien Österreich"
    card = assemble_card(row, ext, "r1")
    assert card["conflicts_with_mid"] == []


def test_mid_fallback_when_site_gives_nothing():
    """Нет у сайта, есть в каталоге — каталог + «каталог mid.ru», conf 0.4."""
    ext = _extracted()
    ext["fields"].pop("phones")
    card = assemble_card(CATALOG_ROW, ext, "r1")
    assert card["phones"] == ["+4317123233"]  # «+43/1/712 32 33» → E.164
    assert card["fields_provenance"]["phones"] == {
        "source": "каталог mid.ru", "confidence": 0.4,
    }
    assert "phones" not in card["missing"]


def test_missing_fields_are_explicit():
    """ФТ-3.8: нет нигде — явно в missing, значение null/пусто."""
    card = assemble_card(CATALOG_ROW, _extracted(), "r1")
    assert "head" in card["missing"]
    assert "working_hours" in card["missing"]
    assert card["head"] is None
    assert card["working_hours"] is None
    assert "address" not in card["missing"]  # найден у сайта


def test_junk_phones_from_catalog_dropped():
    row = dict(CATALOG_ROW, phones='["2026-11-20", "+43/1/712 32 33", "123"]')
    ext = _extracted()
    ext["fields"].pop("phones")
    card = assemble_card(row, ext, "r1")
    assert card["phones"] == ["+4317123233"]


def test_type_and_country_from_catalog():
    card = assemble_card(CATALOG_ROW, _extracted(), "r1")
    assert card["type"] == "посольство"
    assert card["country"] == "Австрийская Республика"
    assert card["name"] == "Посольство России в Австрии (Вена)"
    assert card["website"] == "https://austria.mid.ru"
    assert card["run_id"] == "r1"
    assert card["collected_at"]


def test_card_type_rules():
    assert _card_type("Посольство России в Австрии") == "посольство"
    assert _card_type("Генеральное консульство России в Сиднее") == "генеральное консульство"
    assert _card_type("Консульский отдел Посольства России") == "консульство"
    assert _card_type("Представительство РФ при …") == "представительство"
    assert _card_type("Постпредство России при международных организациях") == "иное"


# -- инструмент: сохранение и валидация ---------------------------------------------

@pytest.fixture
def db(tmp_path):
    database = Database(str(tmp_path / "t.db"))
    database.init()
    build_card.configure(db=database)
    yield database
    build_card.configure(db=None)


def _seed(db):
    db.write(
        "INSERT INTO catalog (url, name, country, address, email, phones, checked_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (CATALOG_ROW["url"], CATALOG_ROW["name"], CATALOG_ROW["country"],
         CATALOG_ROW["address"], CATALOG_ROW["email"], CATALOG_ROW["phones"],
         CATALOG_ROW["checked_at"]),
    )


def test_tool_saves_card_idempotently(db):
    _seed(db)
    tool = BuildCardTool()
    out = tool.run({"office": CATALOG_ROW["name"], "extracted": _extracted(),
                    "run_id": "r1"})
    assert out["saved"] is True
    rows = db.read("SELECT card_json FROM cards WHERE run_id = ? AND name = ?",
                   ("r1", CATALOG_ROW["name"]))
    assert len(rows) == 1
    card = json.loads(rows[0]["card_json"])
    assert card["conflicts_with_mid"]  # адрес разошёлся (Prinz-Eugen vs Reisner)
    tool.run({"office": CATALOG_ROW["name"], "extracted": _extracted(), "run_id": "r1"})
    assert db.read("SELECT COUNT(*) AS n FROM cards")[0]["n"] == 1  # идемпотентно


def test_tool_rejects_invalid_card_without_saving(db):
    """Нет website нигде — обязательное поле (validate_card) — в cards не попадает."""
    row = dict(CATALOG_ROW, url="")
    db.write(
        "INSERT INTO catalog (url, name, country, address, email, phones, checked_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (row["url"], row["name"], row["country"], row["address"],
         row["email"], row["phones"], row["checked_at"]),
    )
    ext = _extracted()
    ext["fields"].pop("website")
    with pytest.raises(ToolError, match="валидация.*website"):
        BuildCardTool().run({"office": row["name"], "extracted": ext, "run_id": "r2"})
    assert db.read("SELECT COUNT(*) AS n FROM cards")[0]["n"] == 0


def test_tool_office_not_found_is_observation(db):
    _seed(db)
    with pytest.raises(ToolError, match="не найден в каталоге"):
        BuildCardTool().run({"office": "Посольство в Атлантиде",
                             "extracted": _extracted(), "run_id": "r3"})


def test_web_search_source_labelled_provenance():
    """Объезд через поиск: «каталожная» сторона подписана «веб-поиск»,
    а не «каталог mid.ru» (2026-12-07)."""
    row = dict(CATALOG_ROW, source="web_search", url="https://spb.mid.ru")
    ext = _extracted()
    ext["fields"].pop("phones")
    ext["fields"].pop("email")
    card = assemble_card(row, ext, "r1")
    assert card["fields_provenance"]["type"]["source"] == "веб-поиск"
    assert card["fields_provenance"]["phones"] == {
        "source": "веб-поиск", "confidence": 0.4,
    }
    assert card["fields_provenance"]["email"] == {
        "source": "веб-поиск", "confidence": 0.4,
    }


def test_tool_fresh_catalog_row_wins(db):
    """Свежая строка (catalog_register после объезда) берётся в приоритете
    перед старым каталожным снимком с тем же именем (country неизвестен
    агенту — другая строка UNIQUE (name, country, url))."""
    _seed(db)
    db.write(
        "INSERT INTO catalog (url, name, country, address, email, phones, "
        "checked_at, source) VALUES (?, ?, ?, ?, ?, ?, ?, 'web_search')",
        (CATALOG_ROW["url"], CATALOG_ROW["name"], "",
         "Новый адрес", CATALOG_ROW["email"], "[]",
         "2026-12-07T00:00:00+00:00"),
    )
    out = BuildCardTool().run({"office": CATALOG_ROW["name"],
                               "extracted": _extracted(), "run_id": "r4"})
    card = out["card"]
    assert card["address"] == "Reisnerstrasse 45-47, 1030, Wien"  # сайт — истина
    conflict = next(c for c in card["conflicts_with_mid"] if c["field"] == "address")
    assert conflict["mid_value"] == "Новый адрес"  # сравнили со СВЕЖЕЙ строкой
    assert card["fields_provenance"]["type"]["source"] == "веб-поиск"
