"""Автономный ночной цикл (loop engineering, курс 2; ФТ-2.6, Этап 4).

Один вызов — один цикл; планировщик (Task Scheduler / cron) — снаружи.
Работает БЕЗ LLM: детерминированный конвейер существующих инструментов
(check_proxy, web_search, parse_proxy_list, collect_pages,
extract_structured) — воспроизводимо и дёшево, а ночью у капчи никого нет
(решение 2026-11-20: unattended = немедленный провал, НД-2).

Две части цикла:

1. Прокси (ФТ-2.6): перепроверка пула (check_proxy — fail_count ведёт
   сам инструмент), удаление мёртвых (fail_count >= 3), добор кандидатов
   из источников (web_search → fetch с этикетом → parse_candidates →
   check_proxy).
2. Карточки: последние N карточек → повторный каскад extract_structured
   (L1→L2, без L3 — ночью «мозга» нет, и L3-поля не деградируют) →
   сравнение со сохранёнными значениями → новая версия карточки
   (сайт — источник истины, ФТ-3.7). Эпизоды (ФТ-4.2) и self-healing
   (ФТ-4.3/4.4) работают внутри каскада сами.

Режимы:
- ``offline`` — страницы только из page_cache (TTL игнорируется),
  прокси-часть честно пропускается (нет сети); демо и проверка без
  касания mid.ru;
- ``live`` — страницы через collect_pages (свежий сайт), прокси — сетевая
  проверка (капча interactive=False).

Сбой любой части фиксируется в details и не роняет цикл (НД-2);
итог цикла всегда пишется в night_runs (БЗ-3 — кодом модуля).
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from urllib.parse import urlparse

import httpx

from src.etiquette import RateLimiter, RobotsChecker, get_with_retries, make_client
from src.schemas.card import validate_card
from src.tools.base import ToolError
from src.tools.build_card import _MERGE_FIELDS, _netloc, _norm
from src.tools.check_proxy import CheckProxyTool
from src.tools.collect_pages import CollectPagesTool
from src.tools.extract_structured import _LIST_FIELDS, ExtractStructuredTool
from src.tools.parse_proxy_list import parse_candidates
from src.tools.web_search import WebSearchTool

# Поля, которые детерминированный каскад накрывает без LLM (L1/L2).
# head/working_hours ночью НЕ перепроверяются: L3 без «мозга» не работает,
# и значение уровня 3 не должно деградировать (обновляется только LLM-прогоном).
_FIELDS = ("address", "phones", "email", "website")
# Мёртвый прокси — порог последовательных неудач (ФТ-2.6: «удаление мёртвых»).
_DEAD_FAIL_COUNT = 3
# Лимиты добора: не бомбардировать источники (БЗ-4).
_MAX_SOURCES = 3
_MAX_CANDIDATES = 10

_robots = RobotsChecker()
_rate = RateLimiter()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _empty_proxies() -> dict:
    return {"checked": 0, "alive": 0, "removed": 0, "added": 0,
            "errors": [], "reasons": {}}


def make_cache_fetch(db):
    """Офлайн-fetch для extract_structured: страница из page_cache
    (TTL игнорируется — кэш это снимок прошлых прогонов); страницы нет —
    ToolError (каскад пропустит её, НД-2)."""

    def _fetch(url: str, proxy: str | None) -> str:
        rows = db.read("SELECT html FROM page_cache WHERE url = ?", (url,))
        if not rows:
            raise ToolError(f"offline: страницы нет в кэше: {url}")
        return rows[0]["html"]

    return _fetch


# ------------------------------------------------------------------ прокси

def _pool_rows(db) -> list[dict]:
    return db.read(
        "SELECT ip, port, source_url FROM proxies ORDER BY rating DESC, id")


def _search_sources() -> list[str]:
    """URL источников прокси: SERP (новые сайты — ТЗ 4.6), фолбэк —
    локальный каталог (web_search уже деградирует в него сам)."""
    res = WebSearchTool().run({"query": "free proxy list"})
    urls = [str(r.get("url") or "") for r in res.get("results", [])]
    return [u for u in urls if u.startswith("http")][:_MAX_SOURCES]


def _fetch_source(url: str) -> str:
    """Страница источника: этикет (robots, rate-limit, ретраи — БЗ-4/НД-1).

    Полный текст (не LLM-фрагмент): parse_candidates ищет ip:port в тексте.
    """
    if not _robots.is_allowed(url):
        raise ToolError("robots.txt: Disallow")
    _rate.wait(url)
    client = make_client()
    try:
        resp = get_with_retries(client, url)
    finally:
        client.close()
    if resp.status_code != 200:
        raise ToolError(f"HTTP {resp.status_code}")
    return resp.text


def _top_up_proxies(db, errors: list[str]) -> int:
    """Добор: web_search → источники → parse_candidates → check_proxy.

    Лимиты: не более _MAX_SOURCES источников и _MAX_CANDIDATES кандидатов
    (БЗ-4). Проверенный кандидат становится записью пула, жив он или нет —
    fail_count отметит мёртвых в следующем цикле.

    :returns: число проверенных (добавленных в пул) кандидатов.
    """
    checked = 0
    try:
        sources = _search_sources()
    except ToolError as e:
        errors.append(f"web_search: {e}")
        return 0
    pool = {(r["ip"], r["port"]) for r in _pool_rows(db)}
    for url in sources[:_MAX_SOURCES]:
        if checked >= _MAX_CANDIDATES:
            break
        try:
            text = _fetch_source(url)
        except (httpx.HTTPError, ToolError) as e:
            errors.append(f"источник {url}: {e}")
            continue
        for ip, port in parse_candidates(text):
            if checked >= _MAX_CANDIDATES:
                break
            if (ip, port) in pool:
                continue
            try:
                CheckProxyTool().run({"ip": ip, "port": port, "source_url": url})
            except ToolError as e:
                errors.append(f"{ip}:{port}: {e}")
                continue
            checked += 1
            pool.add((ip, port))
    return checked


def _night_proxies(db) -> dict:
    """ФТ-2.6: перепроверка пула (fail_count ведёт check_proxy),
    удаление мёртвых (fail_count >= _DEAD_FAIL_COUNT), добор из источников."""
    out = _empty_proxies()
    for row in _pool_rows(db):
        try:
            res = CheckProxyTool().run(
                {"ip": row["ip"], "port": row["port"],
                 "source_url": row["source_url"]})
        except ToolError as e:
            out["errors"].append(f"{row['ip']}:{row['port']}: {e}")
            continue
        out["checked"] += 1
        if res.get("ok"):
            out["alive"] += 1
    dead = db.read(
        "SELECT ip, port FROM proxies WHERE fail_count >= ?",
        (_DEAD_FAIL_COUNT,))
    db.write("DELETE FROM proxies WHERE fail_count >= ?", (_DEAD_FAIL_COUNT,))
    out["removed"] = len(dead)
    # Диагностика (WHY #20): структура оставшегося пула по стадиям неудач —
    # отличает «мёртвые хосты» от «фаервол дропает порт» и т. п.
    out["reasons"] = {
        r["fail_reason"]: r["n"] for r in db.read(
            "SELECT fail_reason, COUNT(*) AS n FROM proxies "
            "WHERE fail_reason IS NOT NULL GROUP BY fail_reason")}
    out["added"] = _top_up_proxies(db, out["errors"])
    return out


# --------------------------------------------------------------- карточки

def _cached_urls(db, netloc: str) -> list[str]:
    """Страницы домена из page_cache (офлайн; кэш мал — полный проход)."""
    rows = db.read("SELECT url FROM page_cache")
    return [r["url"] for r in rows
            if urlparse(r["url"]).netloc.lower() == netloc]


def _collected_urls(start_url: str) -> list[str]:
    """live: BFS-сбор сайта представительства (collect_pages; этикет и
    капчу ведут fetch_page/captcha-модули)."""
    res = CollectPagesTool().run({"start_url": start_url})
    return [str(u) for u in res.get("collected") or []]


def _recompute_missing(card: dict) -> list[str]:
    """ФТ-3.8: missing = пустые поля карточки (то же правило, что в
    build_card.assemble_card)."""
    return sorted(f for f in _MERGE_FIELDS if card.get(f) in (None, "", []))


def _apply_changes(card: dict, extracted: dict) -> list[dict]:
    """Ночная перепроверка: обновляет в карточке поля, найденные каскадом.

    - скаляры (address, website): замена, если значения различаются
      (сравнение без регистра/диакритики/запятых; website — по домену:
      те же правила, что сравнение конфликтов в build_card);
    - списки (phones, email): union — новый номер на сайте не повод
      выкинуть старый;
    - поле, которое каскад НЕ нашёл, не трогаем: без L3 это не доказательство
      того, что значение исчезло (нет деградации уровня 3 ночью).

    :returns: список изменений ``[{"field", "old", "new"}]`` — пусто, если
    карточка не изменилась.
    """
    found = extracted.get("fields", {})
    prov = card.setdefault("fields_provenance", {})
    changes: list[dict] = []
    for field, info in found.items():
        value = info.get("value")
        if value in (None, "", []):
            continue
        old = card.get(field)
        if field in _LIST_FIELDS:
            new_items = {str(v) for v in value}
            old_items = {str(v) for v in (old or [])}
            if new_items <= old_items:
                continue
            merged = list(old or [])
            for item in value:
                if item not in merged:
                    merged.append(item)
            card[field] = merged
            changes.append({"field": field, "old": old, "new": merged})
        elif field == "website":
            if _netloc(str(old or "")) == _netloc(str(value)):
                continue
            card[field] = value
            changes.append({"field": field, "old": old, "new": value})
        else:
            if _norm(old) == _norm(value):
                continue
            card[field] = value
            changes.append({"field": field, "old": old, "new": value})
        prov[field] = {
            "source": info.get("provenance", "сайт представительства"),
            "level": info.get("level", ""),
            "confidence": info.get("confidence", 0.0),
        }
    return changes


def _recheck_card(db, row: dict, run_id: str, offline: bool, out: dict) -> None:
    """Перепроверка одной карточки: сбор страниц → каскад → дифф → новая
    версия (только если что-то изменилось)."""
    name = row["name"]
    try:
        card = json.loads(row["card_json"])
    except (TypeError, ValueError):
        out["skipped"] += 1
        out["errors"].append(f"{name}: card_json не распарсился")
        return
    website = str(card.get("website") or "").strip()
    start_url = website if website.startswith("http") else f"https://{website}/"
    netloc = urlparse(start_url).netloc.lower()
    if not netloc:
        out["skipped"] += 1
        out["errors"].append(f"{name}: нет сайта для пересбора")
        return
    try:
        urls = _cached_urls(db, netloc) if offline else _collected_urls(start_url)
    except ToolError as e:
        out["skipped"] += 1
        out["errors"].append(f"{name}: {e}")
        return
    if not urls:
        why = (f"офлайн: в кэше нет страниц {netloc}" if offline
               else "collect_pages вернул 0 страниц")
        out["skipped"] += 1
        out["errors"].append(f"{name}: {why}")
        return
    try:
        extracted = ExtractStructuredTool().run(
            {"urls": urls, "fields": list(_FIELDS), "run_id": run_id})
    except ToolError as e:
        out["errors"].append(f"{name}: {e}")
        return
    out["checked"] += 1
    changes = _apply_changes(card, extracted)
    if not changes:
        return
    card["missing"] = _recompute_missing(card)
    card["collected_at"] = _now()
    card["run_id"] = run_id
    card["night_changes"] = changes
    errors = validate_card(card)
    if errors:
        out["errors"].append(f"{name}: валидация: {'; '.join(errors)}")
        return
    # БЗ-3: запись — кодом модуля; новая версия = отдельная строка
    # (run_id цикла, name) — история версий сохраняется.
    db.write(
        "INSERT INTO cards (run_id, name, card_json, collected_at) "
        "VALUES (?, ?, ?, ?) "
        "ON CONFLICT(run_id, name) DO UPDATE SET "
        "card_json = excluded.card_json, collected_at = excluded.collected_at",
        (run_id, name, json.dumps(card, ensure_ascii=False), card["collected_at"]),
    )
    out["changed"] += 1
    out["cards"].append(name)


def _night_cards(db, run_id: str, offline: bool, card_limit: int) -> dict:
    """Последние N карточек (по collected_at; на офис — свежайшая версия)."""
    out = {"checked": 0, "changed": 0, "skipped": 0,
           "errors": [], "cards": []}
    rows = db.read(
        "SELECT run_id, name, card_json, collected_at FROM cards "
        "ORDER BY collected_at DESC, name")
    latest: dict[str, dict] = {}
    for r in rows:
        latest.setdefault(r["name"], r)
    for row in list(latest.values())[:card_limit]:
        _recheck_card(db, row, run_id, offline, out)
    return out


# ------------------------------------------------------------------ цикл

def run_night_cycle(db, *, offline: bool = False, card_limit: int = 5,
                    run_id: str | None = None) -> dict:
    """Один ночной цикл: пул прокси + перепроверка карточек.

    Планирование — снаружи (Task Scheduler/cron): вызов = один цикл.
    Без LLM (ночью человека у капчи нет: unattended = немедленный провал).
    Сбой части — в details, цикл продолжается (НД-2); итог — в night_runs.

    :param db: Database (инициализированная).
    :param offline: без сети — страницы из page_cache, прокси пропускаются.
    :param card_limit: сколько последних карточек перепроверить.
    :param run_id: метка цикла (по умолчанию night-<время UTC>).
    :returns: отчёт цикла: ``{"run_id", "offline", "proxies", "cards"}``.
    """
    run_id = run_id or f"night-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}"
    started = _now()
    errors: list[str] = []
    if offline:
        proxies = _empty_proxies()
        errors.append("прокси: offline — пропущено (нет сети)")
    else:
        try:
            proxies = _night_proxies(db)
            errors.extend(proxies["errors"])
        except Exception as e:  # noqa: BLE001 — НД-2: сбой части не краш
            proxies = _empty_proxies()
            errors.append(f"прокси: {e}")
    try:
        cards = _night_cards(db, run_id, offline, card_limit)
        errors.extend(cards["errors"])
    except Exception as e:  # noqa: BLE001 — НД-2: сбой части не краш
        cards = {"checked": 0, "changed": 0, "skipped": 0, "errors": [], "cards": []}
        errors.append(f"карточки: {e}")
    details = json.dumps(
        {"errors": errors, "cards_changed": cards["cards"],
         "proxy_reasons": proxies.get("reasons") or {}},
        ensure_ascii=False)
    db.write(
        "INSERT INTO night_runs (run_id, started_at, finished_at, offline, "
        "proxies_checked, proxies_alive, proxies_added, proxies_removed, "
        "cards_checked, cards_changed, details) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(run_id) DO UPDATE SET "
        "finished_at = excluded.finished_at, details = excluded.details",
        (run_id, started, _now(), 1 if offline else 0,
         proxies["checked"], proxies["alive"], proxies["added"],
         proxies["removed"], cards["checked"], cards["changed"], details))
    return {"run_id": run_id, "offline": offline, "proxies": proxies,
            "cards": cards}
