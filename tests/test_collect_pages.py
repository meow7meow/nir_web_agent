"""Тесты collect_pages: BFS (глубина ≤2, свой домен), лимит ≤20 страниц
(ФТ-3.2), дедупликация, сбой страницы — наблюдение (НД-2)."""
import pytest

from src.tools import collect_pages
from src.tools.base import ToolError
from src.tools.collect_pages import CollectPagesTool, extract_links

# Фейковый сайт: главная → /about/, /contacts/ (+чужой домен, mailto, css,
# якорь); /about/ → /press/, /about/team/; /press/ (глубина 2) → /deep3/.
SITE = {
    "https://a.mid.ru/": (
        '<a href="/about/">О нас</a><a href="/contacts/">Контакты</a>'
        '<a href="https://other.example/x">Внешний</a>'
        '<a href="mailto:x@y.z">Почта</a><a href="/style.css">Стиль</a>'
        '<a href="#top">Якорь</a>'
    ),
    "https://a.mid.ru/about": (
        '<a href="/press/">Пресса</a><a href="/about/team/">Команда</a>'
    ),
    "https://a.mid.ru/contacts": '<a href="/about/">Дедуп</a>',
    "https://a.mid.ru/press": '<a href="/deep3/">Глубже</a>',
    "https://a.mid.ru/about/team": "лист",
}


@pytest.fixture(autouse=True)
def reset_deps(tmp_path):
    calls: list[str] = []

    def fake(url, proxy):
        calls.append(url)
        if url not in SITE:
            raise ToolError(f"fetch_page: HTTP 404 для {url}")
        return SITE[url]

    collect_pages.configure(max_depth=2, max_pages=20, fetch=fake)
    yield calls
    collect_pages.configure(max_depth=2, max_pages=20, fetch=None)


def test_bfs_depth_and_order(reset_deps):
    """BFS: главная (0) → /about/, /contacts/ (1) → /press/, /about/team/ (2);
    глубже двух не идём, чужой домен/mailto/css/якорь не трогаем."""
    out = CollectPagesTool().run({"start_url": "https://a.mid.ru/"})
    # BFS + алфавитный порядок из extract_links: about/team раньше press
    assert out["collected"] == [
        "https://a.mid.ru/",
        "https://a.mid.ru/about",
        "https://a.mid.ru/contacts",
        "https://a.mid.ru/about/team",
        "https://a.mid.ru/press",
    ]
    assert out["count"] == 5
    assert out["limit_reached"] is False
    assert out["errors"] == []
    assert "https://a.mid.ru/deep3" not in reset_deps  # глубина 3 — не обходим
    assert "https://other.example" not in " ".join(reset_deps)


def test_max_pages_limit(reset_deps):
    """ФТ-3.2: не более 20 страниц, дальше — стоп и пометка."""
    many = " ".join(f'<a href="/p{i}/">С{i}</a>' for i in range(1, 26))
    collect_pages.configure(
        max_depth=2, max_pages=20,
        fetch=lambda url, proxy: many if url == "https://a.mid.ru/" else "лист",
    )
    out = CollectPagesTool().run({"start_url": "https://a.mid.ru/"})
    assert out["count"] == 20
    assert out["limit_reached"] is True
    assert out["collected"][0] == "https://a.mid.ru/"


def test_depth_zero_only_start(reset_deps):
    """max_depth=0: только главная страница."""
    collect_pages.configure(max_depth=0, max_pages=20, fetch=lambda u, p: SITE.get(u, ""))
    out = CollectPagesTool().run({"start_url": "https://a.mid.ru/"})
    assert out["collected"] == ["https://a.mid.ru/"]


def test_error_page_skipped_and_continue(reset_deps):
    """НД-2: 404 на одной странице — ошибка в отчёте, обход продолжается."""
    collect_pages.configure(
        max_depth=2, max_pages=20,
        fetch=lambda u, p: SITE[u] if u != "https://a.mid.ru/contacts" else (_ for _ in ()).throw(
            ToolError("fetch_page: HTTP 404 для contacts")
        ),
    )
    out = CollectPagesTool().run({"start_url": "https://a.mid.ru/"})
    assert out["errors"] == ["https://a.mid.ru/contacts: fetch_page: HTTP 404 для contacts"]
    assert "https://a.mid.ru/about" in out["collected"]  # обход жив


def test_robots_error_is_observation(reset_deps):
    """robots-запрет страницы — тоже наблюдение, не краш."""
    collect_pages.configure(
        max_depth=2, max_pages=20,
        fetch=lambda u, p: (_ for _ in ()).throw(
            ToolError("fetch_page: robots.txt запрещает путь: x (БЗ-4)")
        ),
    )
    out = CollectPagesTool().run({"start_url": "https://a.mid.ru/"})
    assert out["count"] == 0
    assert "robots.txt" in out["errors"][0]


def test_invalid_start_url(reset_deps):
    with pytest.raises(Exception, match="некорректный URL"):
        CollectPagesTool().run({"start_url": "ftp://a.mid.ru/"})


def test_trailing_slash_dedup(reset_deps):
    """/about и /about/ — одна страница (не дважды грузим)."""
    html = '<a href="/about">а</a><a href="/about/">а2</a>'
    collect_pages.configure(max_depth=2, max_pages=20,
                            fetch=lambda u, p: html if u == "https://a.mid.ru/" else "лист")
    out = CollectPagesTool().run({"start_url": "https://a.mid.ru/"})
    assert out["collected"] == ["https://a.mid.ru/", "https://a.mid.ru/about"]


# -- extract_links (чистая функция) ---------------------------------------------
def test_extract_links_filters():
    html = (
        '<a href="/x/">x</a><a href="https://a.mid.ru/y">y</a>'
        '<a href="https://B.MID.RU/x/">регистр</a><a href="/x/">дубль</a>'
        '<a href="/img/pic.png">картинка</a><a href="tel:+79990001122">тел</a>'
        '<a href="javascript:void(0)">js</a><a href="/x#frag">фрагмент</a>'
    )
    links = extract_links(html, "https://a.mid.ru/", "a.mid.ru")
    assert links == ["https://a.mid.ru/x", "https://a.mid.ru/y"]


def test_extract_links_protocol_relative():
    """//cdn.example/x — чужой домен, даже с общим суффиксом."""
    html = '<a href="//cdn.mid.ru/static/js/app.js">j</a><a href="/ok/">ok</a>'
    links = extract_links(html, "https://a.mid.ru/", "a.mid.ru")
    assert links == ["https://a.mid.ru/ok"]
