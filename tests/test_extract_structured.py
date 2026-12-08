"""Тесты extract_structured: каскад L1→L2 (ФТ-3.5), E.164/e-mail/адрес
(ФТ-3.6), деградация шаблона после 3 промахов (ФТ-4.4), сбой страницы —
наблюдение (НД-2)."""
import pytest

from src.store.db import Database
from src.tools import extract_structured
from src.tools.base import ToolError
from src.tools.extract_structured import (
    ExtractStructuredTool,
    _valid_email,
    normalize_phone,
)

# «Контакты» сайта представительства: tel:-ссылка + телефон в тексте,
# mailto: + e-mail в тексте, тег <address>, мусор (дата, 18-значный счёт,
# e-mail с расширением файла).
CONTACTS = (
    "<html><body>"
    "<h1>Посольство Российской Федерации в Австрии</h1>"
    "<address>1010 Wien, Prinz-Eugen-Straße 28</address>"
    '<p>Телефон: <a href="tel:+7 495 123-45-67">+7 (495) 123-45-67</a> '
    "и +43 1 514 42 88 11</p>"
    '<p>Почта: <a href="mailto:EMBASSY@austria.mid.ru">EMBASSY@austria.mid.ru</a>, '
    "новости — press@austria.mid.ru (см. логотип logo@2x.png)</p>"
    "<p>Часы работы: пн–пт 9:00–18:00. Обновлено 2026-11-20, сч. 123456789012345678</p>"
    "</body></html>"
)


@pytest.fixture
def env(tmp_path):
    db = Database(str(tmp_path / "t.db"))
    db.init()
    pages = {"https://austria.mid.ru/": CONTACTS}
    calls: list[str] = []

    def fake(url, proxy):
        calls.append(url)
        if url not in pages:
            raise ToolError(f"fetch_page: HTTP 404 для {url}")
        return pages[url]

    extract_structured.configure(db=db, fetch=fake, llm_extract=None)
    yield {"db": db, "pages": pages, "calls": calls}
    extract_structured.configure(db=None, fetch=None, llm_extract=None)


def _run(env, urls=None, fields=None):
    return ExtractStructuredTool().run(
        {
            "urls": urls or ["https://austria.mid.ru/"],
            "fields": fields or [],
        }
    )


# -- Уровень 2: эвристики -----------------------------------------------------------

def test_l2_phones_e164_and_junk(env):
    """tel: и regex; 8/7-форматы → E.164; дата/счёт/локальный без кода — мимо."""
    out = _run(env, fields=["phones"])
    phones = out["fields"]["phones"]
    assert phones["value"] == ["+431514428811", "+74951234567"]
    assert phones["level"] == "l2_heuristic"
    assert phones["confidence"] == 0.7
    assert phones["provenance"] == "сайт представительства"
    assert "2026" not in " ".join(phones["value"])  # мусор отсечён (ФТ-3.6)


def test_l2_phones_slash_format(env):
    """Живой формат austria.mid.ru: «Тел.:+43/1/712-12-29; +43/1/713-86-22»
    и «г. Вена ☎ +43/1/712 32 33» — три номера; без «/» в regex их резало."""
    env["pages"]["https://austria.mid.ru/kontakty"] = (
        "<html><body>"
        "<p>г. Вена ☎ +43/1/712 32 33 (консультации с 10:00 до 12:00)</p>"
        "<p>Тел.:+43/1/712-12-29; +43/1/713-86-22</p>"
        "</body></html>"
    )
    out = _run(env, urls=["https://austria.mid.ru/kontakty"], fields=["phones"])
    assert out["fields"]["phones"]["value"] == [
        "+4317121229", "+4317123233", "+4317138622"
    ]


def test_l2_phones_typographic_hyphens(env):
    """U+2011 (не-разрывный дефис) в номерах austria.mid.ru — то же число,
    что и с обычным «-». Поймано демо-трассировкой 2026-11-20: шапка сайта
    печатает номера через U+2011 — без поддержки таких дефисов строка
    давала 6-цифровые осколки, не E.164."""
    nh = "‑"  # не-разрывный дефис, как в шапке austria.mid.ru
    env["pages"]["https://austria.mid.ru/"] = (
        "<html><body>"
        "<p>Тел.:+43/1/712" + nh + "12" + nh + "29; "
        "+43/1/713" + nh + "86" + nh + "22</p>"
        "</body></html>"
    )
    out = _run(env, fields=["phones"])
    assert out["fields"]["phones"]["value"] == [
        "+4317121229", "+4317138622"
    ]


def test_l2_emails_syntax_and_junk(env):
    out = _run(env, fields=["email"])
    emails = out["fields"]["email"]
    assert emails["value"] == ["embassy@austria.mid.ru", "press@austria.mid.ru"]
    assert all(v != "logo@2x.png" for v in emails["value"])  # файл — не e-mail


def test_l2_address_tag(env):
    out = _run(env, fields=["address"])
    assert out["fields"]["address"]["value"] == "1010 Wien, Prinz-Eugen-Straße 28"


def test_l2_address_street_line(env):
    """Нет <address> — строка «название улицы + номер дома»;
    префикс «Адрес:» — артефакт строки, в значение не попадает."""
    env["pages"]["https://austria.mid.ru/"] = (
        "<html><body><p>Адрес: ул. Пушкина, д. 10, Москва</p></body></html>"
    )
    out = _run(env, fields=["address"])
    assert out["fields"]["address"]["value"] == "ул. Пушкина, д. 10, Москва"


def test_l2_address_strips_prefix_from_tag(env):
    """Префикс «Адрес:» в <address> тоже снимается (golden set 2026-11-20:
    дал ложный конфликт с каталогом на Сиднее/Будапеште)."""
    env["pages"]["https://austria.mid.ru/"] = (
        "<html><body><address>Адрес: 7-9 Fullerton Street, Woollahra NSW 2025"
        "</address></body></html>"
    )
    out = _run(env, fields=["address"])
    assert out["fields"]["address"]["value"] == (
        "7-9 Fullerton Street, Woollahra NSW 2025"
    )


def test_l2_website_origin(env):
    out = _run(env, fields=["website"])
    assert out["fields"]["website"]["value"] == "https://austria.mid.ru"


# -- Уровень 1: селектор-шаблоны (ФТ-4.3/4.4) ---------------------------------------

def _seed_template(db, selector, domain="austria.mid.ru", field="phones"):
    db.write(
        "INSERT INTO selector_templates (domain, field, selector, created_at) "
        "VALUES (?, ?, ?, '2026-11-20T00:00:00+00:00')",
        (domain, field, selector),
    )


def test_l1_selector_hit(env):
    """Шаблон попал: уровень l1, confidence 0.9, стратегия сохранена (hits+1)."""
    _seed_template(env["db"], "span.phone")
    env["pages"]["https://austria.mid.ru/"] = (
        '<html><body><span class="phone">+7 911 222-33-44</span></body></html>'
    )
    out = _run(env, fields=["phones"])
    phones = out["fields"]["phones"]
    assert phones["value"] == ["+79112223344"]
    assert phones["level"] == "l1_selector"
    assert phones["confidence"] == 0.9
    row = env["db"].read(
        "SELECT hits, misses FROM selector_templates WHERE field = 'phones'"
    )[0]
    assert (row["hits"], row["misses"]) == (1, 0)


def test_l1_wins_over_l2(env):
    """ФТ-3.5: L1 дал результат → L2 не запускается (без union с L2)."""
    _seed_template(env["db"], "span.phone")
    env["pages"]["https://austria.mid.ru/"] = (
        '<html><body><span class="phone">+7 911 222-33-44</span>'
        "<p>Другой: +7 495 000-11-22</p></body></html>"
    )
    out = _run(env, fields=["phones"])
    assert out["fields"]["phones"]["value"] == ["+79112223344"]
    assert out["fields"]["phones"]["level"] == "l1_selector"


def test_l1_miss_falls_to_l2_and_relearns(env):
    """Промашенный селектор — промах, поле достаётся эвристикой.
    Этап 3: результат L2 тотчас переобучает шаблон — мёртвый селектор
    заменяется верифицированным, счётчики текущей версии стартуют с нуля
    (промахи, которые L2 НЕ закрыл, копят деградацию — см.
    test_l1_degraded_after_three_misses)."""
    _seed_template(env["db"], ".no-such-class")
    out = _run(env, fields=["phones"])
    assert out["fields"]["phones"]["level"] == "l2_heuristic"
    row = env["db"].read(
        "SELECT selector, hits, misses FROM selector_templates "
        "WHERE field = 'phones'"
    )[0]
    assert row["selector"] != ".no-such-class"  # переобучен из L2
    assert (row["hits"], row["misses"]) == (0, 0)


def test_l1_degraded_after_three_misses(env):
    """ФТ-4.4: 3 промаха — домен «требует обновления шаблонов», дальше
    шаблон не применяется, дублей в failures нет."""
    _seed_template(env["db"], ".no-such-class")
    env["pages"]["https://austria.mid.ru/"] = "<html><body>пусто</body></html>"
    for _ in range(3):
        out = _run(env, fields=["phones"])
        assert out["missing"] == ["phones"]
    assert "austria.mid.ru:phones" in out["degraded_templates"]
    assert (
        env["db"].read("SELECT misses FROM selector_templates WHERE field='phones'")[0]["misses"]
        == 3
    )
    assert env["db"].read("SELECT COUNT(*) AS n FROM failures WHERE kind='l1_degraded'")[0]["n"] == 1
    # 4-й запуск: шаблон деградирован — misses не растёт, failures не дублируется.
    _run(env, fields=["phones"])
    assert (
        env["db"].read("SELECT misses FROM selector_templates WHERE field='phones'")[0]["misses"]
        == 3
    )
    assert env["db"].read("SELECT COUNT(*) AS n FROM failures WHERE kind='l1_degraded'")[0]["n"] == 1


# -- Каскад, страницы, ошибки --------------------------------------------------------

def test_l3_stub_head_is_missing(env):
    """head: эвристики нет, L3 не подключён — явный missing + заметка (ФТ-3.8)."""
    out = _run(env, fields=["head"])
    assert out["missing"] == ["head"]
    assert out["fields"] == {}
    assert "L3 (LLM) не подключен" in out["l3_note"]


def test_multi_page_union(env):
    """Множественные поля — union по страницам в порядке обхода."""
    env["pages"]["https://austria.mid.ru/contacts"] = (
        '<html><body><p>Тел: <a href="tel:+7 911 000-11-22">+7 911 000-11-22</a></p>'
        "</body></html>"
    )
    out = _run(
        env,
        urls=["https://austria.mid.ru/", "https://austria.mid.ru/contacts"],
        fields=["phones", "email"],
    )
    assert out["fields"]["phones"]["value"] == [
        "+431514428811", "+74951234567", "+79110001122",
    ]
    assert set(out["fields"]["email"]["value"]) == {
        "embassy@austria.mid.ru", "press@austria.mid.ru",
    }
    assert out["pages"]["ok"] == 2
    assert env["calls"] == ["https://austria.mid.ru/", "https://austria.mid.ru/contacts"]


def test_page_error_skipped_continue(env):
    """НД-2: 404 одной страницы — ошибка в отчёте, остальные обработаны."""
    out = _run(
        env,
        urls=["https://austria.mid.ru/nope", "https://austria.mid.ru/"],
        fields=["website"],
    )
    assert out["pages"]["ok"] == 1
    assert out["pages"]["errors"] == [
        "https://austria.mid.ru/nope: fetch_page: HTTP 404 для https://austria.mid.ru/nope"
    ]
    assert out["fields"]["website"]["value"] == "https://austria.mid.ru"


def test_invalid_args(env):
    with pytest.raises(ToolError, match="пустой список страниц"):
        ExtractStructuredTool().run({"urls": [], "fields": ["phones"]})
    with pytest.raises(ToolError, match="пустой список полей"):
        ExtractStructuredTool().run({"urls": ["https://austria.mid.ru/"], "fields": []})


# -- Чистые функции -------------------------------------------------------------------

def test_normalize_phone_formats():
    assert normalize_phone("+7 (495) 123-45-67") == "+74951234567"
    assert normalize_phone("8 495 123-45-67") == "+74951234567"
    assert normalize_phone("74951234567") == "+74951234567"
    assert normalize_phone("007 495 123-45-67") == "+74951234567"
    assert normalize_phone("+43 1 514 42 88 11") == "+431514428811"
    # формат со слешами (austria.mid.ru, живой прогон 2026-11-20)
    assert normalize_phone("+43/1/712 32 33") == "+4317123233"
    assert normalize_phone("+43/1/712-12-29") == "+4317121229"


def test_normalize_phone_rejects_junk():
    assert normalize_phone("2026-11-20") is None  # дата
    assert normalize_phone("123456789012345678") is None  # 18 цифр — счёт
    assert normalize_phone("123") is None  # коротко
    assert normalize_phone("1514428811") is None  # локальный без кода страны
    assert normalize_phone("") is None
    assert normalize_phone("абв") is None


def test_valid_email_syntax():
    assert _valid_email("EMBASSY@austria.mid.ru") == "embassy@austria.mid.ru"
    assert _valid_email("a.b+c@sub.domain-1.co") == "a.b+c@sub.domain-1.co"
    assert _valid_email("logo@2x.png") is None  # файл — не e-mail
    assert _valid_email("no-at-sign") is None
    assert _valid_email("@x.ru") is None
