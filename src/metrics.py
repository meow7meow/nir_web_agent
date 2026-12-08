"""Метрики качества (ТЗ 4.6) — чистые функции: без сети, без LLM, без БД.

- F1 по полям (адрес/телефоны/e-mail) против ручной разметки golden set:
  микро-среднее по офисам. Разметка — файл ``data/golden_annotation.json``
  (ключ — name карточки ТОЧНО, телефоны в E.164):

      {
        "Посольство России в Австрии (Вена)": {
          "address": "Reisnerstrasse 45-47, 1030 Wien",
          "phones": ["+4312802008"],
          "email": ["consulate.austria@mid.ru"]
        }
      }

- «Доля карточек, собранных без LLM-уровня» (цель ≥50%): все обязательные
  поля (адрес/телефоны/e-mail/сайт — критерий Этапа 2) заполнены, и уровень
  provenance не l3_llm. Каталог mid.ru — не LLM (детерминированный парсер),
  поэтому каталожные значения считают «без LLM».

Отчёт (src/report.py, вкладка «Метрики») собирает цифры из БД через
эти же функции; сравнение значений — те же нормализации, что в build_card
(регистр/запятые/пробелы — не ошибка, диакритика сохраняется).
"""
from __future__ import annotations

import json
import os
import re
from typing import Any

from src.tools.build_card import _norm

# Поля, которые ТЗ 4.6 включает в F1: «F1 ≥ 0.8 по адрес/телефоны/e-mail».
F1_FIELDS = ("address", "phones", "email")
# Обязательные поля по критерию Этапа 2 («все обязательные поля
# (адрес, телефоны, e-mail, сайт) заполнены уровнями 1–2»).
_REQUIRED_FIELDS = ("address", "phones", "email", "website")

_EMPTY = (None, "", [])


def _norm_item(field: str, value: Any) -> str:
    """Одно значение поля → канонический вид для сравнения.

    phones — только «+» и цифры (пробелы/дефисы/слэши — формат, E.164);
    email — нижний регистр; остальное (address) — _norm из build_card
    (NFKC, нижний регистр, запятые → пробелы; диакритика сохраняется:
    «Straße» ≠ «strasse» — разметку лучше копировать из карточки).
    """
    s = str(value).strip()
    if field == "phones":
        s = re.sub(r"[^\d+]", "", s)
    elif field == "email":
        s = s.lower()
    else:
        s = _norm(s)
    return s


def _value_set(field: str, value: Any) -> set[str]:
    """Значение поля карточки/разметки → множество нормализованных
    элементов (пусто/None — пустое множество)."""
    if value in _EMPTY:
        return set()
    items = value if (field in ("phones", "email")
                      and isinstance(value, (list, tuple))) else [value]
    return {_norm_item(field, i) for i in items if str(i).strip()}


def _prf_from_counts(tp: int, fp: int, fn: int) -> dict:
    """P/R/F1 из подсчёта; «ничего не ждали и ничего не нашли» = 1.0."""
    precision = tp / (tp + fp) if (tp + fp) else (1.0 if not fn else 0.0)
    recall = tp / (tp + fn) if (tp + fn) else (1.0 if not fp else 0.0)
    # f1 = 0.0, если и precision, и recall нулевые (совпадений нет);
    # «ничего не ждали и ничего не нашли» уже разобрано выше (1.0/1.0)
    f1 = (2 * precision * recall / (precision + recall)
          if (precision + recall) else 0.0)
    return {"precision": round(precision, 4), "recall": round(recall, 4),
            "f1": round(f1, 4), "tp": tp, "fp": fp, "fn": fn}


def prf(predicted: set[str], gold: set[str]) -> dict:
    """precision/recall/F1 для двух множеств значений."""
    return _prf_from_counts(len(predicted & gold),
                            len(predicted - gold),
                            len(gold - predicted))


def golden_f1(annotations: dict, cards: dict) -> dict:
    """F1 по полям F1_FIELDS против ручной разметки (ТЗ 4.6).

    :param annotations: ``{name: {"address", "phones", "email"}}`` —
        разметка golden set (15–20 представительств).
    :param cards: ``{name: card}`` — актуальные карточки (свежайшие).
        Офис из разметки без карточки — считается как «не собрали»
        (всё gold — false negative).
    :returns: ``{"fields": {f: {precision, recall, f1, tp, fp, fn}},
        "offices": n, "without_card": [names]}``.
    """
    totals = {f: {"tp": 0, "fp": 0, "fn": 0} for f in F1_FIELDS}
    without_card: list[str] = []
    for name in sorted(annotations):
        ann = annotations.get(name) or {}
        card = cards.get(name)
        if not isinstance(card, dict):
            without_card.append(name)
            card = {}
        for f in F1_FIELDS:
            m = prf(_value_set(f, card.get(f)), _value_set(f, ann.get(f)))
            t = totals[f]
            t["tp"] += m["tp"]
            t["fp"] += m["fp"]
            t["fn"] += m["fn"]
    fields = {
        f: _prf_from_counts(t["tp"], t["fp"], t["fn"])
        for f, t in totals.items()
    }
    return {
        "fields": fields,
        "offices": len(annotations),
        "without_card": without_card,
    }


def card_without_llm(card: dict) -> tuple[bool, list[str]]:
    """Собрана ли карточка «без LLM-уровня» (ТЗ 4.6, цель ≥50%):
    все обязательные поля заполнены и ни одно из них не l3_llm.

    :returns: (да/нет, список причин «нет»).
    """
    prov = card.get("fields_provenance") or {}
    reasons: list[str] = []
    for f in _REQUIRED_FIELDS:
        if card.get(f) in _EMPTY:
            reasons.append(f"{f}: пусто")
            continue
        p = prov.get(f) if isinstance(prov, dict) else None
        level = str(p.get("level") or "") if isinstance(p, dict) else ""
        if level.startswith("l3"):
            reasons.append(f"{f}: l3_llm")
    return (not reasons, reasons)


def cards_without_llm_ratio(cards: list[dict]) -> dict:
    """Доля карточек «без LLM-уровня» + разбор по офисам."""
    per = []
    for c in sorted(cards, key=lambda c: str(c.get("name") or "")):
        ok, reasons = card_without_llm(c)
        per.append({"name": str(c.get("name") or ""),
                    "without_llm": ok, "reasons": reasons})
    n = len(per)
    k = sum(1 for p in per if p["without_llm"])
    return {"count": k, "total": n,
            "ratio": round(k / n, 4) if n else 0.0, "per_office": per}


def load_annotation(path: str) -> dict:
    """Разметка golden set (JSON); файла нет — пустая разметка."""
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    return data if isinstance(data, dict) else {}
