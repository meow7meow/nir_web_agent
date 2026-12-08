"""Сборка карточки представительства (режим 2, ФТ-3.6..3.8) — детерминированно.

Вход: запись каталога mid.ru (найденное представительство) + результат
extract_structured (сайт — источник истины) + run_id.

Правила:
- сайт ПЕРЕКРЫВАЕТ mid.ru (ФТ-3.7): есть значение у сайта — берём его,
  provenance «сайт представительства» (confidence по уровню: 0.9 L1 /
  0.7 L2 / 0.5 L3);
- нет у сайта, есть в каталоге — берём каталог, «каталог mid.ru»,
  confidence 0.4 (каталог может устаревать — честная оценка ниже L3);
- конфликт (оба дали, значения различаются) — НЕ усредняем: берём сайт
  и фиксируем расхождение в conflicts_with_mid (ТЗ п.4.5); правила
  сравнения (пойманы живым прогоном 2026-11-20): скаляры — без учёта
  регистра/пробелов/диакритики (Ö≡O), website — без завершающего «/»,
  списки — конфликт только если в каталоге есть значения, которых нет
  на сайте (каталог-подмножество — неполнота, а не расхождение);
- нет нигде — явный missing (ФТ-3.8), поле null;
- телефоны из каталога нормализуются в E.164 тем же правилом, что и с сайта
  (ФТ-3.6), мусор отбрасывается;
- type — детерминированное правило по имени; city/fax не заполняем
  (детерминированной эвристики нет — материал уровня 3);
- validate_card: ошибки — карточка НЕ сохраняется (наблюдение, НД-2).

Запись в cards — только кодом модуля (БЗ-3), идемпотентно на (run_id, name).
"""
from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import ClassVar

from src.schemas.card import validate_card

from .base import Tool, ToolError, register
from .extract_structured import normalize_phone

# confidence каталожных данных (решение 2026-11-20): ниже L3 (0.5),
# т.к. mid.ru может устаревать — источник истины только сайт.
_MID_CONFIDENCE = 0.4

# Поля карточки, для которых есть и «сайтовая» и «каталожная» сторона.
_MERGE_FIELDS = ("address", "phones", "email", "website", "head", "working_hours")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _card_type(name: str) -> str:
    """Тип представительства по имени (детерминированное правило, ТЗ п.4.5)."""
    low = name.lower()
    if "генеральное консульство" in low:
        return "генеральное консульство"
    if "посольство" in low:
        return "посольство"
    if "консульск" in low:
        return "консульство"
    if "представительств" in low:
        return "представительство"
    return "иное"


def _mid_phones(raw: str) -> list[str]:
    """Телефоны из каталога (JSON-строка) → E.164; мусор честно отбрасывается."""
    try:
        items = json.loads(raw or "[]")
    except ValueError:
        return []
    phones: list[str] = []
    for item in items:
        v = normalize_phone(str(item))
        if v and v not in phones:
            phones.append(v)
    return phones


def _norm(value: object) -> str:
    """Нормализация скалярного значения для сравнения.

    Регистр/пробелы/запятые/диакритика не считаются расхождением:
    «Österreich» и «Osterreich» — одна улица, «Woollahra, NSW» и
    «Woollahra NSW» — одно написание (поймано живым прогоном 2026-11-20).
    """
    s = unicodedata.normalize("NFKC", str(value))
    s = "".join(c for c in unicodedata.normalize("NFD", s)
                if not unicodedata.combining(c))
    s = s.replace(",", " ")
    return re.sub(r"\s+", " ", s).strip().lower()


def _site_value(extracted: dict, field: str) -> tuple[object, str, float] | None:
    """Значение поля с сайта + (level, confidence); None — поля нет."""
    info = extracted.get("fields", {}).get(field)
    if not info or info.get("value") in (None, "", []):
        return None
    return info["value"], info.get("level", ""), info.get("confidence", 0.0)


def _netloc(s: str) -> str:
    """website = «сайт», а не «страница»: схема и путь не считаются
    расхождением (каталог хранит URL раздела, сайт отдаёт корень —
    golden set 2026-11-20: ложный конфликт на Каире)."""
    return s.split("://", 1)[-1].split("/", 1)[0]


def _conflict(field: str, mid_value: object, site_value: object,
              list_field: bool) -> dict | None:
    """Расхождение «сайт vs каталог» — запись для conflicts_with_mid.

    Скаляр: без учёта регистра/пробелов/диакритики; у website — и схемы
    с путём (сравниваем домен). Список: конфликт только если в каталоге
    есть значения, которых нет на сайте (каталог-подмножество — неполнота
    каталога, не расхождение).
    """
    if list_field:
        mid_set = {str(v) for v in (mid_value or [])}
        site_set = {str(v) for v in (site_value or [])}
        same = not (mid_set - site_set)
    else:
        mid_n, site_n = _norm(mid_value), _norm(site_value)
        if field == "website":
            mid_n = _netloc(mid_n)
            site_n = _netloc(site_n)
        same = mid_n == site_n
    if same:
        return None
    return {
        "field": field,
        "mid_value": ", ".join(str(v) for v in mid_value) if list_field else str(mid_value),
        "site_value": ", ".join(str(v) for v in site_value) if list_field else str(site_value),
    }


def assemble_card(catalog_row: dict, extracted: dict, run_id: str) -> dict:
    """Карточка из каталожной записи и результатов extract_structured.

    Чистая функция (без БД) — юнит-тестируема; сохранение — в инструменте.
    :param catalog_row: запись таблицы catalog (dict с url/name/country/…).
    :param extracted: результат extract_structured (fields/missing/…).
    """
    # Откуда «каталожная» сторона: каталог mid.ru (основной путь) или
    # веб-поиск (офиса нет в каталоге — объезд, 2026-12-07).
    mid_source = ("каталог mid.ru"
                  if str(catalog_row.get("source", "mid.ru")) == "mid.ru"
                  else "веб-поиск")
    provenance: dict[str, dict] = {}
    conflicts: list[dict] = []
    card: dict = {
        "name": catalog_row.get("name", ""),
        "type": _card_type(catalog_row.get("name", "")),
        "country": catalog_row.get("country", ""),
        "city": None,
        "address": None,
        "phones": [],
        "fax": None,
        "email": [],
        "website": None,
        "working_hours": None,
        "head": None,
        "fields_provenance": provenance,
        "conflicts_with_mid": conflicts,
        "collected_at": _now(),
        "run_id": run_id,
    }
    provenance["type"] = {"source": mid_source, "confidence": _MID_CONFIDENCE}

    mid_phones = _mid_phones(catalog_row.get("phones", ""))
    mid_email = [e.strip() for e in str(catalog_row.get("email", "")).split() if e.strip()]
    mid_values: dict[str, object] = {
        "address": catalog_row.get("address", ""),
        "phones": mid_phones,
        "email": mid_email,
        "website": catalog_row.get("url", ""),
        "head": "",
        "working_hours": "",
    }

    for field in _MERGE_FIELDS:
        site = _site_value(extracted, field)
        mid = mid_values[field]
        mid_present = mid not in (None, "", [])
        if site is not None:
            value, level, confidence = site
            card[field] = value
            provenance[field] = {"source": "сайт представительства",
                                  "level": level, "confidence": confidence}
            if mid_present:
                conflict = _conflict(field, mid, value,
                                     list_field=field in ("phones", "email"))
                if conflict:
                    conflicts.append(conflict)
        elif mid_present:
            card[field] = mid
            provenance[field] = {"source": mid_source,
                                  "confidence": _MID_CONFIDENCE}

    missing = sorted(
        f for f in _MERGE_FIELDS if card[f] in (None, "", [])
    )
    card["missing"] = missing
    return card


@dataclass
class _Deps:
    db: object = None  # Database: cards (БЗ-3: запись — только кодом модуля)


_deps = _Deps()


def configure(**kwargs) -> None:
    """Связать зависимости (вызывается в src.main; в тестах — для моков)."""
    for key, value in kwargs.items():
        setattr(_deps, key, value)


@register
class BuildCardTool(Tool):
    name = "build_card"
    description = (
        "Собирает карточку представительства: каталог mid.ru (по имени) + "
        "результат extract_structured (сайт — источник истины, ФТ-3.7); "
        "конфликты — в conflicts_with_mid, недостающие — в missing; "
        "валидирует (E.164) и сохраняет в cards."
    )
    parameters: ClassVar[dict] = {
        "type": "object",
        "properties": {
            "office": {
                "type": "string",
                "description": "Имя представительства в каталоге (выход catalog_search)",
            },
            "extracted": {
                "type": "object",
                "description": "Результат extract_structured (fields/missing/…)",
            },
            "run_id": {
                "type": "string",
                "description": "Идентификатор прогона (по умолчанию — метка времени)",
            },
        },
        "required": ["office", "extracted"],
    }

    def run(self, args: dict) -> dict:
        db = _deps.db
        if db is None:
            raise ToolError("build_card: база данных не настроена")
        office = str(args.get("office", "")).strip()
        extracted = args.get("extracted")
        if not office:
            raise ToolError("build_card: пусто поле office")
        if not isinstance(extracted, dict):
            raise ToolError("build_card: extracted должен быть объектом (результат extract_structured)")
        # Свежая строка в приоритете: после объезда через поиск
        # catalog_register обновил запись (checked_at = now) — берём её,
        # а не старый каталожный снимок с тем же именем.
        rows = db.read(
            "SELECT * FROM catalog WHERE name = ? "
            "ORDER BY checked_at DESC, rowid DESC LIMIT 1", (office,))
        if not rows:
            raise ToolError(f"build_card: «{office}» не найден в каталоге")
        run_id = str(args.get("run_id") or f"run-{datetime.now(timezone.utc):%Y%m%dT%H%M%S%f}Z")
        card = assemble_card(rows[0], extracted, run_id)
        errors = validate_card(card)
        if errors:
            # НД-2: невалидная карточка — наблюдение, в БД не попадает.
            raise ToolError(f"build_card: валидация: {'; '.join(errors)}")
        db.write(
            "INSERT INTO cards (run_id, name, card_json, collected_at) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(run_id, name) DO UPDATE SET "
            "card_json = excluded.card_json, collected_at = excluded.collected_at",
            (run_id, card["name"], json.dumps(card, ensure_ascii=False),
             card["collected_at"]),
        )
        return {"saved": True, "run_id": run_id, "card": card}
