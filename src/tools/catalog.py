"""Каталог загранпредставительств mid.ru (режим 2, ФТ-3.2, ФТ-3.3).

Страница каталога берётся через fetch_page (headless + warm-up, БЗ-4),
парсится детерминированно из ПОЛНОГО HTML — список лежит дальше 32K
фрагмента БЗ-1 (DECISIONS.md, 2026-11-20) — и кладётся в таблицу
``catalog`` (запись — код модуля, не агент; БЗ-3).

Свежесть (решение 2026-12-07): справочник — живые данные, поэтому страница
читается на каждый прогон (catalog_ttl_s=0, bypass page_cache); внутри
одного прогона повторная загрузка не происходит (dedup). Если нужен кэш
между прогонами — catalog_ttl_s > 0.

Офиса нет в каталоге (или каталог недоступен) — объезд через веб-поиск:
агент находит официальный сайт и регистрирует его инструментом
``catalog_register`` (запись с source='web_search').

LLM здесь не участвует: это детерминированная часть режима 2.
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import ClassVar

from bs4 import BeautifulSoup

from .base import Tool, ToolError, register
from .fetch_page import fetch_full_html

#: Страница каталога (НИР_исследовательская_часть.md).
CATALOG_URL = (
    "https://mid.ru/ru/useful_information/links/"
    "adresa-i-internet-adresa-zagranpredstavitelstv-mid-rossii"
)


def parse_catalog(html: str) -> list[dict]:
    """Записи офисов из HTML каталога mid.ru.

    Разметка (проверена на живой странице 2026-11-20):
    ``section.address-block`` — одна страна (``span.address__country-header``),
    внутри — офисы: группы ``div.address__office-name/-address/-web/-email/-phone``,
    новый офис начинается с ``address__office-name`` (в стране может быть
    несколько: посольство + консульства). Пустые ``span.masha_index`` —
    шум разметки, игнорируются. Таблиц <tr> нет — это список div.

    Возвращает список ``{country, name, address, url, email, phones}``
    (phones — список строк; url/email — пустые строки, если поля нет).
    """
    soup = BeautifulSoup(html, "lxml")
    records: list[dict] = []
    for section in soup.select("section.address-block"):
        country_el = section.select_one(".address__country-header")
        country = country_el.get_text(" ", strip=True) if country_el else ""
        current: dict | None = None
        for el in section.select("div[class*='address__office-']"):
            kind = el["class"][0].split("address__office-")[-1]
            if kind == "name":
                if current is not None:
                    records.append(current)
                current = {
                    "country": country,
                    "name": el.get_text(" ", strip=True),
                    "address": "",
                    "url": "",
                    "email": "",
                    "phones": [],
                }
            elif current is not None:
                _fill_field(current, kind, el)
        if current is not None:
            records.append(current)
    return [r for r in records if r["name"]]


def _fill_field(rec: dict, kind: str, el) -> None:
    """Заполнить одно поле записи офисом (вид зависит от класса div)."""
    if kind == "address":
        rec["address"] = el.get_text(" ", strip=True)
    elif kind == "web":
        a = el.find("a", href=True)
        rec["url"] = a["href"].strip() if a else el.get_text(" ", strip=True)
    elif kind == "email":
        a = el.find("a", href=True)
        if a is not None and a["href"].lower().startswith("mailto:"):
            rec["email"] = a["href"][len("mailto:"):].strip()
        else:
            rec["email"] = el.get_text(" ", strip=True)
    elif kind == "phone":
        rec["phones"].append(el.get_text(" ", strip=True))


# -- детерминированный поиск по имени ----------------------------------------
_TOKEN_RE = re.compile(r"[а-яёa-z0-9]+")
#: «РФ» — аббревиатура, в каталоге везде «России».
_SYNONYMS = {"рф": "россии", "рос": "россии"}
#: Стоп-токены: предлоги и общие слова, не отличающие офисы
#: (иначе «Посольство в Нигерии» ложило бы 50% на слово «посольство»).
_STOPWORDS = {"в", "при", "г", "республика", "посольство", "консульство",
              "генеральное"}


def _norm_tokens(text: str) -> set[str]:
    text = re.sub(r"\(.*?\)", " ", text.casefold())  # (Вена) — город, не важно
    tokens = {_SYNONYMS.get(t, t) for t in _TOKEN_RE.findall(text)}
    return tokens - _STOPWORDS


def _token_match(a: str, b: str) -> bool:
    """Совпадение токена с учётом падежа: равенство либо общий префикс
    ≥80% коротшего (коротшие <5 символов — только равенство)."""
    if a == b:
        return True
    if len(a) < 5 or len(b) < 5:
        return False
    shorter, longer = sorted((a, b), key=len)
    common = 0
    for ca, cb in zip(shorter, longer):
        if ca != cb:
            break
        common += 1
    return common / len(shorter) >= 0.8


def find_office(catalog: list[dict], query: str) -> dict | None:
    """Детерминированный поиск офиса по имени: перекрытие токенов
    (синонимы рф→россии, падежи по префиксу) по названию + стране.

    Возвращает лучшую запись, если покрыто ≥50% токенов запроса,
    иначе None (агенту — наблюдение «не найден», НД-2).
    """
    q = _norm_tokens(query)
    if not q:
        return None
    best: dict | None = None
    best_score = 0.0
    for rec in catalog:
        hay = _norm_tokens(rec["name"] + " " + rec.get("country", ""))
        if not hay:
            continue
        covered = sum(1 for t in q if any(_token_match(t, h) for h in hay))
        score = covered / len(q)
        if score > best_score:
            best, best_score = rec, score
    return best if best_score >= 0.5 else None


# -- инструмент ----------------------------------------------------------------
@dataclass
class _Deps:
    """Зависимости; инжектятся в main/тестах (паттерн db_query)."""

    db: object = None
    # 0 — живой каталог: страница на каждый прогон (справочник — живые
    # данные, старый кэш = устаревшие ссылки/телефоны, решение 2026-12-07);
    # >0 — кэш между прогонами (секунды).
    catalog_ttl_s: int = 0
    # Внутри одного прогона LLM может вызвать catalog_search дважды —
    # страницу не перекачиваем чаще, чем раз в dedup_s (по умолчанию 2 мин).
    dedup_s: float = 120.0
    # Память последней загрузки страницы: {"records": [...], "mono": t}
    cache: dict = field(default_factory=lambda: {"records": [], "mono": 0.0})


_deps = _Deps()


def configure(**kwargs) -> None:
    """Связать зависимости (вызывается в src.main; в тестах — для моков)."""
    for key, value in kwargs.items():
        setattr(_deps, key, value)


@register
class CatalogSearchTool(Tool):
    name = "catalog_search"
    description = (
        "Ищет загранпредставительство России в каталоге МИД (mid.ru) по имени, "
        "например «Посольство РФ в Австрии». Возвращает официальный сайт "
        "представительства и резервные поля: страна, адрес, e-mail, телефоны. "
        "Каталог читается живым на каждый прогон (одна страница, headless); "
        "внутри прогона страница не перекачивается."
    )
    parameters: ClassVar[dict] = {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Название представительства, напр. «Посольство России в Австрии»",
            },
        },
        "required": ["query"],
    }

    def run(self, args: dict) -> dict:
        """Возвращает запись офиса: {country, name, address, url, email, phones}."""
        query = args["query"].strip()
        if not query:
            raise ToolError("catalog_search: пустое название")
        records = self._records()
        rec = find_office(records, query)
        if rec is None:
            raise ToolError(
                f"catalog_search: «{query}» не найден в каталоге "
                f"(проверено записей: {len(records)})"
            )
        return dict(rec)

    # -- подзадачи ---------------------------------------------------------
    def _records(self) -> list[dict]:
        """Каталог: свежий из таблицы (catalog_ttl_s > 0), внутри прогона —
        из памяти (dedup), иначе — скачать страницу ЖИВОЙ (no_cache:
        page_cache с TTL не должен отдавать старый снимок справочника)
        и распарсить."""
        fresh = self._fresh_records()
        if fresh is not None:
            return fresh
        c = _deps.cache
        if c["records"] and time.monotonic() - c["mono"] < _deps.dedup_s:
            return c["records"]
        html = fetch_full_html(CATALOG_URL, no_cache=True)
        records = parse_catalog(html)
        if not records:
            raise ToolError(
                f"catalog_search: каталог не дал записей ({CATALOG_URL}) — "
                "возможно, поменялась вёрстка"
            )
        self._store(records)
        c["records"] = records
        c["mono"] = time.monotonic()
        return records

    def _fresh_records(self) -> list[dict] | None:
        """Записи из таблицы catalog, если все не старше catalog_ttl_s."""
        if _deps.db is None:
            return None
        rows = _deps.db.read(
            "SELECT name, country, address, url, email, phones, checked_at "
            "FROM catalog WHERE checked_at != ''"
        )
        if not rows:
            return None
        now = datetime.now(timezone.utc)
        valid: list[dict] = []
        for row in rows:
            try:
                at = datetime.fromisoformat(row["checked_at"])
            except ValueError:
                continue
            if (now - at).total_seconds() > _deps.catalog_ttl_s:
                continue
            valid.append({
                "name": row["name"],
                "country": row["country"],
                "address": row["address"],
                "url": row["url"],
                "email": row["email"],
                "phones": json.loads(row["phones"] or "[]"),
            })
        return valid or None

    def _store(self, records: list[dict]) -> None:
        """Перезаписать таблицу catalog (запись — код модуля, БЗ-3)."""
        if _deps.db is None:
            return
        now = datetime.now(timezone.utc).isoformat()
        _deps.db.write("DELETE FROM catalog")
        for rec in records:
            _deps.db.write(
                "INSERT INTO catalog "
                "(url, name, country, address, email, phones, checked_at, source) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'mid.ru')",
                (
                    rec["url"], rec["name"], rec["country"], rec["address"],
                    rec["email"],
                    json.dumps(rec["phones"], ensure_ascii=False),
                    now,
                ),
            )


@register
class CatalogRegisterTool(Tool):
    name = "catalog_register"
    description = (
        "Регистрирует официальный сайт представительства, найденный веб-поиском, "
        "когда catalog_search его не нашёл (офиса нет в каталоге или каталог "
        "недоступен): запись с пометкой source='web_search'. Дальше — build_card "
        "по этому имени. Поля, которые в источнике не нашлись, не выдумывать."
    )
    parameters: ClassVar[dict] = {
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "description": "Название представительства (как в источнике)",
            },
            "url": {
                "type": "string",
                "description": "Официальный сайт представительства (http/https)",
            },
            "country": {"type": "string", "description": "Страна (если известна)"},
            "address": {"type": "string", "description": "Адрес (если найден)"},
            "email": {"type": "string", "description": "E-mail (если найден)"},
            "phones": {
                "type": "array", "items": {"type": "string"},
                "description": "Телефоны (если найдены)",
            },
        },
        "required": ["name", "url"],
    }

    def run(self, args: dict) -> dict:
        db = _deps.db
        if db is None:
            raise ToolError("catalog_register: база данных не настроена")
        name = str(args.get("name", "")).strip()
        url = str(args.get("url", "")).strip()
        if not name:
            raise ToolError("catalog_register: пустое название")
        # Веб-контент недоверенный (БЗ-1): URL проходит жёсткую схему,
        # в каталог — только http(s)-ссылка.
        if not re.match(r"^https?://[^\s/]+\.[^\s/]+", url):
            raise ToolError(
                f"catalog_register: «{url}» — не похоже на URL сайта "
                "(нужен http/https и домен)"
            )
        country = str(args.get("country", "")).strip()
        address = str(args.get("address", "")).strip()
        email = str(args.get("email", "")).strip()
        phones = [str(p).strip() for p in (args.get("phones") or [])
                  if str(p).strip()]
        now = datetime.now(timezone.utc).isoformat()
        db.write(
            "INSERT INTO catalog "
            "(url, name, country, address, email, phones, checked_at, source) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'web_search') "
            "ON CONFLICT(name, country, url) DO UPDATE SET "
            "address = excluded.address, email = excluded.email, "
            "phones = excluded.phones, checked_at = excluded.checked_at, "
            "source = 'web_search'",
            (url, name, country, address, email,
             json.dumps(phones, ensure_ascii=False), now),
        )
        return {"registered": True, "name": name, "url": url,
                "source": "web_search"}
