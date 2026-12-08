"""Инструмент extract_structured: трёхуровневый каскад извлечения (ФТ-3.5..3.7).

Каскад — по полю (не по странице): уровень выше не запускается, пока нижний
даёт результат (ФТ-3.5):

- Уровень 1 (0 затрат): селектор-шаблоны из семантической памяти
  (таблица selector_templates, ФТ-4.3). Попадание — стратегия сохраняется
  (hits+1, сброс misses); промах — misses+1; с 3-го промаха шаблон
  считается деградированным (ФТ-4.4): не применяется дальше, домен
  фиксируется в failures (kind='l1_degraded'), сбор продолжается
  уровнями 2–3. Самоисцеление: шаблон переобучается из результата
  уровня 2 (успешная стратегия сохраняется и применяется при следующих
  обращениях к домену); после первого попадания отметка домена снимается.
- Уровень 2 (0 затрат): текстовые эвристики и regex (ФТ-3.5/3.6):
  телефоны — tel:-ссылки и regex с нормализацией в E.164 (8XXXXXXXXXX → +7,
  00 — международный префикс), e-mail — mailto: и синтаксический regex с
  отсечением мусора, адрес — тег <address>, затем «название улицы + номер
  дома», website — домен страницы. Для head/working_hours надёжной
  детерминированной эвристики нет — сразу уровень 3. Результат уровня 2
  — источник обучения шаблонов уровня 1: запоминается селектор элемента,
  из которого взято значение (сначала семантический — tel:/mailto:/
  address, затем позиционный CSS-путь).
- Уровень 3 (LLM): хук llm_extract на санитизированный фрагмент
  (≤8K токенов, БЗ-1) с требованием вернуть JSON. Пока не подключён
  (решение 2026-11-20: «мозг» — в самый последний момент); поле, не
  найденное на уровнях 1–2, явно помечается missing (ФТ-3.8).

Результат (ФТ-3.6): по полю — {"value", "level", "provenance":
"сайт представительства"|"LLM", "confidence": 0.9/0.7/0.5, "pages"}.
Источник истины — сайт представительства (ФТ-3.7): расхождения с mid.ru
логируются в карточке (conflicts_with_mid), а не «усредняются».

После каждого прогона — запись в журнал запусков (таблица episodes,
эпизодическая память, ФТ-4.2): что искали, что нашли, какие стратегии
удались. Записи — только кодом модуля (БЗ-3).
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import ClassVar
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from .base import Tool, ToolError, register
from .fetch_page import fetch_full_html

# Поля со множеством значений: объединяются (union) по страницам;
# остальные — первое непустое значение в порядке страниц.
_LIST_FIELDS = frozenset({"phones", "email"})

_CONFIDENCE = {"l1_selector": 0.9, "l2_heuristic": 0.7, "l3_llm": 0.5}
_PROVENANCE_SITE = "сайт представительства"
_PROVENANCE_LLM = "LLM"

# E.164 (ФТ-3.6): плюс, первая цифра 1–9, всего 8–15 цифр.
_E164_RE = re.compile(r"^\+[1-9]\d{6,14}$")
# Кандидат-строка с телефоном (сканируется ПО СТРОКАМ: телефон не ломается
# переносом строки).
# «/» — в формате международных номеров («+43/1/712 32 33», сайт посольства
# в Австрии, поймано живым прогоном 2026-11-20); E.164-валидация отсекает
# URL/даты, которые «/» могло бы втянуть в цепочку.
# U+2010–U+2012/U+2212 — типографские дефисы: шапка austria.mid.ru печатает
# номера через U+2011 (поймано демо-трассировкой 2026-11-20 — без них такая
# строка давала 6-цифровые осколки, не E.164).
_PHONE_RUN_RE = re.compile(r"[\d+\-()./\s\u2010\u2011\u2012\u2212]{6,25}")
# Синтаксис e-mail (ФТ-3.6).
_EMAIL_RE = re.compile(
    r"[A-Za-z0-9._%+-]+@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)*\.[A-Za-z]{2,}"
)
# «Мусор» для e-mail: расширение файла в «домене» (logo@2x.png и т.п.).
_BAD_EMAIL_TLDS = frozenset({
    "png", "jpg", "jpeg", "gif", "webp", "svg", "css", "js", "html",
    "txt", "zip", "pdf", "doc", "xls", "mp4", "woff",
})
# Уличные топонимики для эвристики адреса (L2); в нижнем регистре.
_ADDR_KEYWORDS = (
    "улица", "ул.", "проспект", "пр-т", "переулок", "пер.", "бульвар",
    "бул.", "площадь", "тупик", "шоссе", "аллея", "street", "strasse",
    "straße", "rue", "avenue", "allee", "boulevard", "plaza",
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize_phone(raw: str) -> str | None:
    """Сырой телефон (значение tel: или строка из текста) → E.164.

    Правила: «+…» — проверка E.164; «00…» — международный префикс,
    отбрасывается; «8XXXXXXXXXX» и «7XXXXXXXXXX» (11 цифр) → +7XXXXXXXXXX.
    Локальный номер без кода страны не преобразуется и не угадывается.
    :returns: номер E.164 или None, если это не телефон (мусор, ФТ-3.6).
    """
    s = raw.strip()
    while s and s[0] not in "+0123456789":
        s = s[1:]
    while s and s[-1] not in "0123456789":
        s = s[:-1]
    if not s:
        return None
    digits = re.sub(r"\D", "", s)
    if not digits:
        return None
    if s.startswith("+"):
        e164 = "+" + digits
    elif digits.startswith("00"):
        e164 = "+" + digits[2:]
    elif digits[:1] in ("7", "8") and len(digits) == 11:
        e164 = "+7" + digits[1:]
    else:
        return None
    return e164 if _E164_RE.match(e164) else None


def _valid_email(raw: str) -> str | None:
    """Синтаксис e-mail + отсечение мусора (ФТ-3.6); в нижнем регистре."""
    s = raw.strip()
    if not _EMAIL_RE.fullmatch(s):
        return None
    if s.rsplit(".", 1)[-1].lower() in _BAD_EMAIL_TLDS:
        return None
    return s.lower()


def _visible_text(soup: BeautifulSoup) -> str:
    """Текст страницы построчно (пустые строки отброшены)."""
    lines = [ln.strip() for ln in soup.get_text("\n").splitlines()]
    return "\n".join(ln for ln in lines if ln)


@dataclass
class _Page:
    """Страница, распарсенная один раз на все поля каскада."""

    url: str
    domain: str
    origin: str
    soup: BeautifulSoup
    text: str


# -- Уровень 2: эвристики ---------------------------------------------------------

def _l2_phones(page: _Page) -> list[str] | None:
    found: list[str] = []
    for a in page.soup.find_all("a", href=True):
        href = a["href"].strip()
        if href.lower().startswith("tel:"):
            v = normalize_phone(href[4:])
            if v and v not in found:
                found.append(v)
    for line in page.text.splitlines():
        for run in _PHONE_RUN_RE.findall(line):
            v = normalize_phone(run)
            if v and v not in found:
                found.append(v)
    return sorted(found) or None


def _l2_emails(page: _Page) -> list[str] | None:
    found: list[str] = []
    for a in page.soup.find_all("a", href=True):
        href = a["href"].strip()
        if href.lower().startswith("mailto:"):
            addr = _valid_email(href[7:].split("?", 1)[0])
            if addr and addr not in found:
                found.append(addr)
    for m in _EMAIL_RE.findall(page.text):
        addr = _valid_email(m)
        if addr and addr not in found:
            found.append(addr)
    return sorted(found) or None


_ADDR_PREFIX_RE = re.compile(r"^\s*(адрес|address)\s*[:\-]?\s*", re.IGNORECASE)


def _clean_address(value: str) -> str:
    """«Адрес: …» — артефакт строки страницы, не данные (golden set 2026-11-20:
    дал ложный конфликт с каталогом на Сиднее/Будапеште)."""
    return _ADDR_PREFIX_RE.sub("", value).strip()


def _l2_address(page: _Page) -> str | None:
    tag = page.soup.find("address")
    if tag:
        value = " ".join(tag.get_text(" ", strip=True).split())
        if value:
            return _clean_address(value)
    for line in page.text.splitlines():
        low = line.lower()
        if any(k in low for k in _ADDR_KEYWORDS) and any(c.isdigit() for c in line):
            return _clean_address(" ".join(line.split()))
    return None


def _l2_value(field: str, page: _Page) -> str | list[str] | None:
    if field == "phones":
        return _l2_phones(page)
    if field == "email":
        return _l2_emails(page)
    if field == "address":
        return _l2_address(page)
    if field == "website":
        return page.origin
    # head, working_hours и прочие: детерминированной эвристики нет —
    # сразу уровень 3 (LLM).
    return None


# -- Уровень 1: селектор-шаблоны (ФТ-4.3/4.4) -------------------------------------

def _l1_value(field: str, page: _Page, selector: str) -> str | list[str] | None:
    """Значение поля по шаблону: те же правила извлечения, что и уровень 2,
    но только по элементам, которые нашёл селектор."""
    try:
        els = page.soup.select(selector)
    except Exception:  # noqa: BLE001 — невалидный шаблон = промах (деградация)
        return None
    if not els:
        return None
    if field in _LIST_FIELDS:
        found: list[str] = []
        for el in els:
            href = (el.get("href") or "").strip()
            low = href.lower()
            raws: list[str] = []
            if field == "phones" and low.startswith("tel:"):
                raws.append(href[4:])
            elif field == "email" and low.startswith("mailto:"):
                raws.append(href[7:].split("?", 1)[0])
            text = el.get_text(" ", strip=True)
            if field == "phones":
                raws.extend(_PHONE_RUN_RE.findall(text))
            else:
                raws.extend(_EMAIL_RE.findall(text))
            for raw in raws:
                v = normalize_phone(raw) if field == "phones" else _valid_email(raw)
                if v and v not in found:
                    found.append(v)
        return sorted(found) or None
    text = els[0].get_text(" ", strip=True) or ""
    if field == "address":
        # Нормализация как в L2 (решение 2026-11-20): префикс «Адрес:» —
        # артефакт строки, не данные.
        return _clean_address(" ".join(text.split())) or None
    return text or None


# -- Зависимости -------------------------------------------------------------------

@dataclass
class _Deps:
    """Зависимости; инжектятся в main/тестах (паттерн db_query)."""

    db: object = None  # Database: selector_templates/failures (БЗ-3: запись — модульным кодом)
    fetch: object = None  # callable(url, proxy) -> полный html (мок в тестах)
    llm_extract: object = None  # L3-хук: callable(field, pages) -> значение


_deps = _Deps()


def configure(**kwargs) -> None:
    """Связать зависимости (вызывается в src.main; в тестах — для моков)."""
    for key, value in kwargs.items():
        setattr(_deps, key, value)


def _fetch_html(url: str, proxy: str | None) -> str:
    fetch = _deps.fetch or (lambda u, p: fetch_full_html(u, p))
    return fetch(url, proxy)


def _template_for(domain: str, field: str) -> str | None:
    """Действующий шаблон (misses < 3) или None: нет шаблона / деградирован."""
    db = _deps.db
    if db is None:
        return None
    rows = db.read(
        "SELECT selector, misses FROM selector_templates WHERE domain = ? AND field = ?",
        (domain, field),
    )
    if not rows or rows[0]["misses"] >= 3:
        return None
    return rows[0]["selector"]


def _record_hit(domain: str, field: str) -> None:
    db = _deps.db
    db.write(  # type: ignore[union-attr]
        "UPDATE selector_templates SET hits = hits + 1, misses = 0 "
        "WHERE domain = ? AND field = ?",
        (domain, field),
    )
    # Self-healing (ФТ-4.4): деградировавших шаблонов у домена больше нет —
    # отметка «требует обновления шаблонов» снимается.
    rows = db.read(  # type: ignore[union-attr]
        "SELECT COUNT(*) AS n FROM selector_templates "
        "WHERE domain = ? AND misses >= 3",
        (domain,),
    )
    if rows and rows[0]["n"] == 0:
        db.write(  # type: ignore[union-attr]
            "DELETE FROM failures WHERE domain = ? AND kind = 'l1_degraded'",
            (domain,),
        )


def _record_miss(domain: str, field: str) -> int:
    """misses+1; при достижении 3 — домен «требует обновления шаблонов» (ФТ-4.4)."""
    db = _deps.db
    db.write(  # type: ignore[union-attr]
        "UPDATE selector_templates SET misses = misses + 1 "
        "WHERE domain = ? AND field = ?",
        (domain, field),
    )
    rows = db.read(
        "SELECT misses FROM selector_templates WHERE domain = ? AND field = ?",
        (domain, field),
    )
    misses = rows[0]["misses"] if rows else 0
    if misses >= 3:
        exists = db.read(
            "SELECT 1 FROM failures WHERE domain = ? AND kind = 'l1_degraded'",
            (domain,),
        )
        if not exists:
            db.write(
                "INSERT INTO failures (domain, kind, at) VALUES (?, ?, ?)",
                (domain, "l1_degraded", _now()),
            )
    return misses


# -- Обучение шаблонов (семантическая память, ФТ-4.3) -------------------------------

def _css_path(el) -> str | None:
    """Детерминированный CSS-путь к элементу: по id, если есть, иначе
    по позиции среди одноимённых соседей (nth-of-type).

    Позиционный путь живёт в пределах текущей вёрстки — после смены
    вёрстки он даёт промах, и self-healing переобучает шаблон из
    результата уровня 2 (без правки кода).
    """
    parts: list[str] = []
    node = el
    for _ in range(5):  # не выше — путь остаётся селективным и читаемым
        name = getattr(node, "name", None)
        if name is None or name in ("[document]", "html", "body"):
            break
        el_id = node.get("id") if hasattr(node, "get") else None
        if el_id:
            parts.append(f"#{el_id}")
            break
        parent = node.parent
        same_tag = [
            c for c in (parent.children if parent is not None else [])
            if getattr(c, "name", None) == name
        ]
        if len(same_tag) > 1:
            parts.append(f"{name}:nth-of-type({same_tag.index(node) + 1})")
        else:
            parts.append(name)
        node = parent
    return " > ".join(reversed(parts)) if parts else None


def _elements_with_text(page: _Page, needle: str, limit: int = 3) -> list:
    """Элементы, чей текст содержит фрагмент (без учёта регистра), от самых
    внутренних к внешним: внутренний — точнейшая цель для шаблона, внешние —
    резерв, если по внутреннему верификация не пройдёт."""
    needle = needle.strip().casefold()
    if not needle:
        return []
    hits: list[tuple[int, object]] = []
    for el in page.soup.find_all(True):
        text = " ".join(el.get_text(" ", strip=True).split()).casefold()
        if needle not in text:
            continue
        depth, node = 0, el
        while node is not None and getattr(node, "name", None) is not None:
            depth += 1
            node = node.parent
        hits.append((depth, el))
    hits.sort(key=lambda item: item[0], reverse=True)
    return [el for _, el in hits[:limit]]


def _raw_run_for_phone(page: _Page, e164: str) -> str | None:
    """Сырой фрагмент текста страницы, нормализующийся в данный E.164
    (L2 возвращает уже нормализованный номер, а шаблон должен указывать
    на исходный)."""
    for line in page.text.splitlines():
        for run in _PHONE_RUN_RE.findall(line):
            if normalize_phone(run) == e164:
                return run
    return None


def _first_item(value: str | list[str]) -> str:
    return value[0] if isinstance(value, list) else str(value)


def _candidate_selectors(
    field: str, page: _Page, value: str | list[str]
) -> list[str]:
    """Кандидаты-селекторы шаблона, по убыванию предпочтительности:
    сначала семантические (не зависят от class-имён), затем позиционный
    путь к элементу, в котором найдено значение.

    :param value: значение уровня 2 для ЭТОЙ страницы.
    """
    if field == "website":
        return []  # origin — селектор не нужен, шаблон бессмысленен
    cands: list[str] = []
    if field == "phones" and page.soup.select('a[href^="tel:"]'):
        cands.append('a[href^="tel:"]')
    if field == "email" and page.soup.select('a[href^="mailto:"]'):
        cands.append('a[href^="mailto:"]')
    if field == "address" and page.soup.find("address") is not None:
        cands.append("address")
    if field in ("phones", "email", "address"):
        if field == "phones":
            needle = _raw_run_for_phone(page, _first_item(value)) or ""
        else:
            needle = _first_item(value)
        for el in _elements_with_text(page, needle):
            path = _css_path(el)
            if path and path not in cands:
                cands.append(path)
    return cands


def _learn(field: str, found: list[tuple[_Page, str | list[str]]]) -> None:
    """ФТ-4.3: сохранить успешную стратегию — CSS-селектор, который
    точно воспроизводит значение уровня 2 на странице, где оно найдено.

    Кандидат пишется только после верификации: _l1_value по нему на той
    же странице вернул именно значение L2. Шаблон, который «видит меньше»
    (например, только tel:-ссылки, хотя номера есть ещё в тексте), не
    сохраняется — иначе следующий прогон дал бы меньше данных. Существующий
    шаблон заменяется: уровень 2 запущен, значит уровень 1 промахнулся на
    всех страницах — старый шаблон в текущей вёрстке не находит ничего.
    """
    db = _deps.db
    if db is None:
        return
    for page, value in found:
        for candidate in _candidate_selectors(field, page, value):
            if _l1_value(field, page, candidate) != value:
                continue
            db.write(
                "INSERT INTO selector_templates "
                "(domain, field, selector, created_at, hits, misses) "
                "VALUES (?, ?, ?, ?, 0, 0) "
                "ON CONFLICT(domain, field) DO UPDATE SET "
                "selector = excluded.selector, created_at = excluded.created_at, "
                "hits = 0, misses = 0",
                (page.domain, field, candidate, _now()),
            )
            return


# -- Каскад -------------------------------------------------------------------------

def _merge(field: str, values: list[tuple[str, str | list[str]]]) -> str | list[str]:
    """Множественные поля — union по страницам; остальные — первое значение."""
    if field not in _LIST_FIELDS:
        return values[0][1]
    seen: list[str] = []
    for _, value in values:
        for item in value if isinstance(value, list) else [value]:
            if item not in seen:
                seen.append(item)
    return sorted(seen)


def _cascade(
    field: str,
    pages: list[_Page],
    degraded: list[str],
) -> tuple[str | list[str] | None, str | None, list[str]]:
    """(значение, уровень, страницы-источники); None — поле не найдено."""
    # Уровень 1: селектор-шаблоны (ФТ-4.3).
    l1: list[tuple[str, str | list[str]]] = []
    sel_cache: dict[str, str | None] = {}
    for page in pages:
        if page.domain not in sel_cache:
            sel_cache[page.domain] = _template_for(page.domain, field)
        selector = sel_cache[page.domain]
        if selector is None:
            continue
        value = _l1_value(field, page, selector)
        if value in (None, "", []):
            if _record_miss(page.domain, field) >= 3:
                key = f"{page.domain}:{field}"
                if key not in degraded:
                    degraded.append(key)
            continue
        _record_hit(page.domain, field)
        l1.append((page.url, value))
    if l1:
        return _merge(field, l1), "l1_selector", [u for u, _ in l1]

    # Уровень 2: эвристики.
    l2: list[tuple[_Page, str | list[str]]] = []
    for p in pages:
        v = _l2_value(field, p)
        if v not in (None, "", []):
            l2.append((p, v))
    if l2:
        _learn(field, l2)  # ФТ-4.3: успешная стратегия — в семантическую память
        return (
            _merge(field, [(p.url, v) for p, v in l2]),
            "l2_heuristic",
            [p.url for p, _ in l2],
        )

    # Уровень 3: LLM (хук; подключается в самый последний момент).
    if _deps.llm_extract is not None:
        value = _deps.llm_extract(field, pages)
        if value not in (None, "", []):
            return _merge(field, [("_llm_", value)]), "l3_llm", ["LLM"]
    return None, None, []


@register
class ExtractStructuredTool(Tool):
    name = "extract_structured"
    description = (
        "Извлекает поля со страниц сайта представительства каскадом: "
        "L1 селектор-шаблоны → L2 эвристики/regex (телефоны → E.164, e-mail, "
        "адрес, website) → L3 LLM (подключается последним). Возвращает "
        "значения с provenance и confidence (ФТ-3.5..3.7)."
    )
    parameters: ClassVar[dict] = {
        "type": "object",
        "properties": {
            "urls": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Страницы сайта представительства (результат collect_pages)",
            },
            "fields": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Поля: address, phones, email, website, head, working_hours",
            },
            "proxy": {"type": "string", "description": "Опциональный прокси ip:port"},
            "run_id": {
                "type": "string",
                "description": "Идентификатор прогона (журнал запусков, ФТ-4.2); "
                               "по умолчанию — метка времени",
            },
        },
        "required": ["urls", "fields"],
    }

    def run(self, args: dict) -> dict:
        urls = [str(u).strip() for u in args.get("urls") or [] if str(u).strip()]
        fields = [str(f).strip() for f in args.get("fields") or [] if str(f).strip()]
        if not urls:
            raise ToolError("extract_structured: пустой список страниц (urls)")
        if not fields:
            raise ToolError("extract_structured: пустой список полей (fields)")
        proxy = args.get("proxy")
        run_id = str(args.get("run_id") or f"run-{datetime.now(timezone.utc):%Y%m%dT%H%M%S%f}Z")

        pages: list[_Page] = []
        errors: list[str] = []
        for url in urls:
            p = urlparse(url)
            if p.scheme not in ("http", "https") or not p.netloc:
                errors.append(f"{url}: некорректный URL")
                continue
            try:
                html = _fetch_html(url, proxy)
            except ToolError as e:
                errors.append(f"{url}: {e}")  # НД-2: сбой страницы — не краш
                continue
            soup = BeautifulSoup(html, "lxml")
            pages.append(
                _Page(
                    url=url,
                    domain=p.netloc.lower(),
                    origin=f"{p.scheme}://{p.netloc}",
                    soup=soup,
                    text=_visible_text(soup),
                )
            )

        fields_out: dict = {}
        missing: list[str] = []
        degraded: list[str] = []
        for field in fields:
            value, level, pages_hit = _cascade(field, pages, degraded)
            if value in (None, "", []):
                missing.append(field)
                continue
            provenance = _PROVENANCE_LLM if level == "l3_llm" else _PROVENANCE_SITE
            fields_out[field] = {
                "value": value,
                "level": level,
                "provenance": provenance,
                "confidence": _CONFIDENCE[level],
                "pages": pages_hit,
            }

        # Журнал запусков (эпизодическая память, ФТ-4.2): что искали,
        # что нашли, какие стратегии удались. Запись — кодом модуля (БЗ-3).
        if _deps.db is not None and pages:
            domain = pages[0].domain
            for field in fields:
                level = fields_out[field]["level"] if field in fields_out else ""
                _deps.db.write(  # type: ignore[union-attr]
                    "INSERT INTO episodes "
                    "(run_id, domain, field, level, found, at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (run_id, domain, field, level,
                     1 if field in fields_out else 0, _now()),
                )

        result: dict = {
            "fields": fields_out,
            "missing": missing,
            "pages": {"ok": len(pages), "errors": errors},
        }
        if degraded:
            result["degraded_templates"] = degraded
        if missing and _deps.llm_extract is None:
            result["l3_note"] = (
                "L3 (LLM) не подключен — «мозг» подключается в самый последний "
                "момент (решение 2026-11-20); поля из missing достаются на ур. 3."
            )
        return result
