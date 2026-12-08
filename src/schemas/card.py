"""Карточка представительства (ТЗ п.4.5).

Источник истины — сайт представительства; данные mid.ru используются только
для поиска сайта, конфликты фиксируются в conflicts_with_mid (ФТ-3.8).
"""
from __future__ import annotations

import re

_PHONE_RE = re.compile(r"^\+[1-9]\d{6,14}$")  # E.164 (ФТ-3.6)

TYPE_ENUM = [
    "посольство",
    "генеральное консульство",
    "консульство",
    "представительство",
    "иное",
]

CARD_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "type": {"type": "string", "enum": TYPE_ENUM},
        "country": {"type": "string"},
        "city": {"type": "string"},
        "address": {"type": ["string", "null"]},
        "phones": {"type": "array", "items": {"type": "string"}},
        "fax": {"type": ["string", "null"]},
        "email": {"type": "array", "items": {"type": "string"}},
        "website": {"type": "string"},
        "working_hours": {"type": ["string", "null"]},
        "head": {"type": ["string", "null"]},
        # поле -> {"source": "сайт представительства|каталог mid.ru|LLM",
        #          "confidence": 0.0-1.0}  (ФТ-3.6)
        "fields_provenance": {"type": "object"},
        "conflicts_with_mid": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "field": {"type": "string"},
                    "mid_value": {"type": "string"},
                    "site_value": {"type": "string"},
                },
            },
        },
        "collected_at": {"type": "string"},  # ISO 8601
        "run_id": {"type": "string"},
    },
    "required": ["name", "website", "collected_at", "run_id"],
}


def validate_card(data: dict) -> list[str]:
    """Лёгкая валидация (без jsonschema): обязательные поля + формат телефонов.

    :returns: список ошибок; пустой список — карточка корректна.
    """
    errors: list[str] = []
    for field in CARD_SCHEMA["required"]:
        if data.get(field) in (None, ""):
            errors.append(f"нет поля или оно пусто: {field}")
    for phone in data.get("phones", []):
        if not _PHONE_RE.match(str(phone)):
            errors.append(f"телефон не в формате E.164: {phone}")
    for conflict in data.get("conflicts_with_mid", []):
        for key in ("field", "mid_value", "site_value"):
            if key not in conflict:
                errors.append(f"conflicts_with_mid: нет ключа {key}")
    return errors
