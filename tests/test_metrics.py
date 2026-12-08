"""Тесты метрик качества (src/metrics, ТЗ 4.6): P/R/F1 по множествам,
нормализация (формат телефонов, регистр e-mail, диакритика адресов),
F1 по нескольким офисам (микро-среднее), «без LLM-уровня», загрузка
разметки golden set."""
import json

from src.metrics import (
    _norm_item,
    _value_set,
    card_without_llm,
    cards_without_llm_ratio,
    golden_f1,
    load_annotation,
    prf,
)


def test_prf_sets():
    # пусто-пусто — полное совпадение
    assert prf(set(), set()) == {"precision": 1.0, "recall": 1.0,
                                 "f1": 1.0, "tp": 0, "fp": 0, "fn": 0}
    # ничего не нашли
    m = prf(set(), {"a"})
    assert m == {"precision": 0.0, "recall": 0.0, "f1": 0.0,
                 "tp": 0, "fp": 0, "fn": 1}
    # лишнее нашли
    m = prf({"a", "b"}, {"a"})
    assert (m["tp"], m["fp"], m["fn"]) == (1, 1, 0)
    assert m["precision"] == 0.5 and m["recall"] == 1.0
    assert m["f1"] == round(2 * 0.5 * 1.0 / 1.5, 4)
    assert prf({"a"}, {"a"})["f1"] == 1.0


def test_norm_item_formats():
    # телефоны: форматирование — не ошибка (E.164)
    assert (_norm_item("phones", "+43 1280 2008")
            == _norm_item("phones", "+4312802008") == "+4312802008")
    assert _norm_item("phones", "+43/1/280-2008") == "+4312802008"
    # e-mail: регистр — не ошибка
    assert _norm_item("email", "X@MID.RU") == "x@mid.ru"
    # адрес: регистр/запятые/пробелы — не ошибка (тот же _norm, что и
    # в build_card); диакритика сохраняется (straße == straße)
    assert (_norm_item("address", "Prinz-Eugen-Straße 28, 1010 Wien")
            == _norm_item("address", "prinz-eugen-straße 28, 1010  wien"))
    assert _norm_item("address", "straße") != _norm_item("address", "strasse")


def test_value_set():
    assert _value_set("phones", []) == set()
    assert _value_set("phones", None) == set()
    assert _value_set("address", "   ") == set()
    assert _value_set("phones", ["+4312802008", "+4312802008"]) \
        == {"+4312802008"}
    assert _value_set("address", "ул. 1") == {"ул. 1"}  # точка — часть _norm


def _card(address="ул. Офиса 1", phones=None, email=None,
          website="https://example.mid.ru", level="l2_heuristic"):
    phones = phones if phones is not None else ["+4312802008"]
    email = email if email is not None else ["x@y.mid.ru"]
    prov = {f: {"level": level, "source": "сайт", "confidence": 0.7}
            for f in ("address", "phones", "email", "website")}
    return {"name": "Офис", "address": address, "phones": phones,
            "email": email, "website": website,
            "fields_provenance": prov}


def test_card_without_llm():
    ok, reasons = card_without_llm(_card())
    assert ok and not reasons
    # каталог (без level) — тоже «без LLM»
    card = _card()
    for p in card["fields_provenance"].values():
        p.pop("level")
    assert card_without_llm(card) == (True, [])
    # l3 на НЕобязательном поле (head) не влияет
    card = _card()
    card["head"] = "И. О."
    card["fields_provenance"]["head"] = {"level": "l3_llm"}
    assert card_without_llm(card) == (True, [])
    # l3 на обязательном — нет
    card = _card()
    card["fields_provenance"]["phones"]["level"] = "l3_llm"
    ok, reasons = card_without_llm(card)
    assert not ok and any("phones" in r for r in reasons)
    # пустое обязательное поле — нет
    ok, reasons = card_without_llm(_card(website=""))
    assert not ok and any("website" in r for r in reasons)


def test_cards_without_llm_ratio():
    cards = [_card(), _card(), _card(website=""), _card()]
    r = cards_without_llm_ratio(cards)
    assert (r["count"], r["total"]) == (3, 4)
    assert r["ratio"] == 0.75
    assert [p["name"] for p in r["per_office"]] == ["Офис"] * 4
    assert cards_without_llm_ratio([]) == {
        "count": 0, "total": 0, "ratio": 0.0, "per_office": []}


def test_golden_f1_micro_average():
    ann = {
        "Офис А": {"address": "улица А 1", "phones": ["+43111", "+43222"],
                   "email": ["a@x.ru"]},
        "Офис Б": {"address": "улица Б 2", "phones": ["+43333"],
                   "email": []},
    }
    cards = {
        "Офис А": {"address": "Улица А 1", "phones": ["+43111", "+43999"],
                   "email": ["A@x.ru"]},
        # «Офис Б» — карточки нет: всё его gold — false negative
    }
    gf = golden_f1(ann, cards)
    assert gf["offices"] == 2
    assert gf["without_card"] == ["Офис Б"]
    # phones: А tp1 fp1 fn1 + Б fn1 → tp1 fp1 fn2 → P=0.5, R=1/3
    p = gf["fields"]["phones"]
    assert (p["tp"], p["fp"], p["fn"]) == (1, 1, 2)
    assert p["precision"] == 0.5
    assert p["recall"] == round(1 / 3, 4)
    # address: А совпал (регистр) + Б fn → P=1.0, R=0.5
    a = gf["fields"]["address"]
    assert (a["tp"], a["fp"], a["fn"]) == (1, 0, 1)
    assert a["precision"] == 1.0 and a["recall"] == 0.5
    # email: А совпал (регистр) + Б оба пустые (1.0) → tp1 fp0 fn0
    e = gf["fields"]["email"]
    assert (e["tp"], e["fp"], e["fn"]) == (1, 0, 0)
    assert e["f1"] == 1.0


def test_golden_f1_all_matched():
    ann = {"Офис": {"address": "ул. 1", "phones": ["+4312802008"],
                    "email": ["x@y.mid.ru"]}}
    cards = {"Офис": {"address": "УЛ. 1", "phones": ["+43 1280 2008"],
                      "email": ["X@Y.MID.RU"]}}
    gf = golden_f1(ann, cards)
    assert gf["without_card"] == []
    for f in ("address", "phones", "email"):
        assert gf["fields"][f]["f1"] == 1.0, f


def test_load_annotation(tmp_path):
    p = str(tmp_path / "g.json")
    assert load_annotation(p) == {}  # файла нет — пустая разметка
    with open(p, "w", encoding="utf-8") as f:
        json.dump({"Офис": {"address": "ул. 1"}}, f, ensure_ascii=False)
    assert load_annotation(p) == {"Офис": {"address": "ул. 1"}}
    with open(p, "w", encoding="utf-8") as f:
        json.dump(["не словарь"], f)
    assert load_annotation(p) == {}
