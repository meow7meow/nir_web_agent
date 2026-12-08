"""Запись прокси (схема пула; поля заполняет check_proxy, ФТ-2.4..2.5)."""
from __future__ import annotations

PROXY_FIELDS = [
    "ip", "port", "protocol", "country", "anonymous",
    "latency_ms", "source_url", "checked_at", "fail_count", "rating",
    "fail_reason",
]

PROXY_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "ip": {"type": "string"},
        "port": {"type": "integer"},
        "protocol": {"type": "string"},
        "country": {"type": "string"},
        "anonymous": {"type": "boolean"},
        "latency_ms": {"type": "integer"},
        "source_url": {"type": "string"},
        "checked_at": {"type": "string"},  # ISO 8601
        "fail_count": {"type": "integer"},
        "rating": {"type": "number"},
        "fail_reason": {"type": "string"},  # стадия неудачи (WHY #20); None — до проверки
    },
    "required": ["ip", "port"],
}


def new_proxy_record(ip: str, port: int, **overrides) -> dict:
    """Пустая запись пула со значениями по умолчанию."""
    record = {
        "ip": ip,
        "port": port,
        "protocol": "http",
        "country": "",
        "anonymous": False,
        "latency_ms": None,
        "source_url": "",
        "checked_at": "",
        "fail_count": 0,
        "rating": 0.0,
        "fail_reason": None,
    }
    record.update(overrides)
    return record


def validate_proxy(record: dict) -> list[str]:
    """Лёгкая проверка записи; :returns: список ошибок (пустой = ок)."""
    errors: list[str] = []
    for field in PROXY_SCHEMA["required"]:
        if record.get(field) in (None, ""):
            errors.append(f"нет поля или оно пусто: {field}")
    port = record.get("port")
    if isinstance(port, int) and not 1 <= port <= 65535:
        errors.append(f"port вне диапазона: {port}")
    return errors
