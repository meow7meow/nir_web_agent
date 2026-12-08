"""Тесты ночного цикла (src/night/loop; ФТ-2.6, Этап 4).

Офлайн-часть — страницы из page_cache (без сети). Прокси — инжект
make_proxy_client/own_ip (паттерн test_check_proxy). Добор — monkeypatch
_search_sources/_fetch_source (сеть не трогаем).
"""
import json

import httpx
import pytest

from src.night import loop as night_loop
from src.store.db import Database
from src.tools.check_proxy import configure as configure_check_proxy
from src.tools.extract_structured import configure as configure_extract

# Страница, где значения совпадают с карточкой → цикл не должен менять её.
SAME_PAGE = """
<html><body>
  <h1>Посольство России в Австрии</h1>
  <address>Reisnerstrasse 45-47, 1030 Wien</address>
  <p>Тел: <a href="tel:+4312802008">+43 1280 2008</a></p>
  <p>Почта: <a href="mailto:consulate.austria@mid.ru">consulate.austria@mid.ru</a></p>
</body></html>
"""
# Адрес сменился, появился второй телефон → карточка должна обновиться.
CHANGED_PAGE = """
<html><body>
  <h1>Посольство России в Австрии</h1>
  <address>Neue Strasse 1, 1010 Wien</address>
  <p>Тел: <a href="tel:+4312802008">+43 1280 2008</a>
         <a href="tel:+4319999999">+43 1999 9999</a></p>
  <p>Почта: <a href="mailto:consulate.austria@mid.ru">consulate.austria@mid.ru</a></p>
</body></html>
"""


def _card(address="Reisnerstrasse 45-47, 1030 Wien",
          phones=None, emails=None) -> dict:
    return {
        "name": "Посольство России в Австрии",
        "type": "посольство",
        "country": "Австрия",
        "city": None,
        "address": address,
        "phones": list(phones or ["+4312802008"]),
        "fax": None,
        "email": list(emails or ["consulate.austria@mid.ru"]),
        "website": "https://austria.mid.ru/",
        "working_hours": "8:30–17:30 / понедельник–пятница",
        "head": "А.Ю. Грозова",
        "fields_provenance": {
            "address": {"source": "сайт представительства",
                        "level": "l2_heuristic", "confidence": 0.7},
            "phones": {"source": "сайт представительства",
                       "level": "l2_heuristic", "confidence": 0.7},
            "email": {"source": "сайт представительства",
                      "level": "l2_heuristic", "confidence": 0.7},
            "website": {"source": "сайт представительства",
                        "level": "l2_heuristic", "confidence": 0.7},
            "head": {"source": "сайт представительства",
                     "level": "l3_llm", "confidence": 0.5},
            "working_hours": {"source": "сайт представительства",
                              "level": "l3_llm", "confidence": 0.5},
        },
        "conflicts_with_mid": [],
        "collected_at": "2026-11-20T12:00:00+00:00",
        "run_id": "live-2026-11-20",
        "missing": [],
    }


def _save_card(db: Database, card: dict, run_id: str = "live-2026-11-20") -> None:
    db.write("INSERT INTO cards (run_id, name, card_json, collected_at) "
             "VALUES (?,?,?,?)",
             (run_id, card["name"], json.dumps(card, ensure_ascii=False),
              card["collected_at"]))


def _cache_page(db: Database, url: str, html: str) -> None:
    db.write("INSERT INTO page_cache (url, fetched_at, ttl_s, html) "
             "VALUES (?,?,?,?)",
             (url, "2026-11-20T12:00:00+00:00", 3600, html))


class FakeClient:
    """Клиент «через прокси»: ip=None → мёртв, иначе эхо-ответ."""

    def __init__(self, ip):
        self.ip = ip

    def get(self, url, timeout=None):
        if self.ip is None:
            raise httpx.ConnectError("прокси мёртв")
        return httpx.Response(200, json={"ip": self.ip})


@pytest.fixture()
def env(tmp_path):
    """БД + зависимости: чек прокси и каскад — на инжектах, сети нет."""
    db = Database(str(tmp_path / "t.db"))
    db.init()
    state = {"proxy_ip": "2.2.2.2", "per_proxy": None}

    def factory(proxy_url):
        if state["per_proxy"] is not None:
            host = proxy_url.rsplit("/", 1)[-1].split(":")[0]
            return FakeClient(state["per_proxy"].get(host, state["proxy_ip"]))
        return FakeClient(state["proxy_ip"])

    configure_check_proxy(
        db=db, own_ip="9.9.9.9", make_proxy_client=factory,
        liveness_timeout_s=10.0, latency_threshold_ms=5000)
    configure_extract(
        db=db, llm_extract=None, fetch=night_loop.make_cache_fetch(db))
    yield {"db": db, "state": state}
    configure_check_proxy(db=None, own_ip=None, make_proxy_client=None,
                          _egress_ip=None, _egress_checked=False)
    configure_extract(db=None, fetch=None, llm_extract=None)


# ------------------------------------------------------------- карточки

def test_offline_no_changes(env):
    """Значения не изменились — карточка не трогается, версия не пишется."""
    db = env["db"]
    _save_card(db, _card())
    _cache_page(db, "https://austria.mid.ru/", SAME_PAGE)
    out = night_loop.run_night_cycle(db, offline=True, run_id="night-test")
    assert out["cards"]["checked"] == 1
    assert out["cards"]["changed"] == 0
    assert out["cards"]["skipped"] == 0
    assert len(db.read("SELECT 1 FROM cards")) == 1
    # офлайн: прокси честно пропущены (отметка в details night_runs)
    assert out["proxies"]["checked"] == 0
    row = db.read("SELECT * FROM night_runs WHERE run_id='night-test'")[0]
    assert row["offline"] == 1 and row["cards_checked"] == 1
    details = json.loads(row["details"])
    assert any("offline" in e for e in details["errors"])
    # каскад честно записал эпизоды (ФТ-4.2) по каждому запрошенному полю
    n = db.read("SELECT COUNT(*) AS n FROM episodes WHERE run_id='night-test'")
    assert n[0]["n"] == len(night_loop._FIELDS)


def test_offline_changes_applied_l3_preserved(env):
    """Сайт обновили: адрес сменён, телефон добавлен → новая версия
    карточки; L3-поля (head/working_hours) ночью не деградируют."""
    db = env["db"]
    _save_card(db, _card())
    _cache_page(db, "https://austria.mid.ru/", CHANGED_PAGE)
    out = night_loop.run_night_cycle(db, offline=True, run_id="night-test")
    assert out["cards"]["checked"] == 1
    assert out["cards"]["changed"] == 1
    assert out["cards"]["cards"] == ["Посольство России в Австрии"]
    rows = db.read("SELECT run_id, card_json FROM cards")
    assert len(rows) == 2  # старая версия + версия ночного цикла
    night_row = next(r for r in rows if r["run_id"] == "night-test")
    card = json.loads(night_row["card_json"])
    # скаляр: сайт — источник истины (ФТ-3.7) — новое значение
    assert card["address"] == "Neue Strasse 1, 1010 Wien"
    # список: union — старый номер не выкинули, новый добавили
    assert card["phones"] == ["+4312802008", "+4319999999"]
    # L3-поля — нетронуты («мозга» ночью нет)
    assert card["head"] == "А.Ю. Грозова"
    assert card["fields_provenance"]["head"]["level"] == "l3_llm"
    assert card["working_hours"] == "8:30–17:30 / понедельник–пятница"
    # provenance обновлённых полей — с уровня каскада
    assert card["fields_provenance"]["address"]["level"] == "l2_heuristic"
    # журнал изменений в самой карточке + версия привязана к циклу
    assert card["run_id"] == "night-test"
    changed_fields = {c["field"] for c in card["night_changes"]}
    assert changed_fields == {"address", "phones"}
    assert card["missing"] == []


def test_field_not_found_not_downgraded(env):
    """Поле не нашлось на странице — старое значение НЕ «теряется»
    (без L3 отсутствие на части страниц не доказательство)."""
    db = env["db"]
    _save_card(db, _card())
    _cache_page(db, "https://austria.mid.ru/",
                "<html><body>"
                "<a href='tel:+4312802008'>т</a>"
                "<a href='mailto:consulate.austria@mid.ru'>е</a>"
                "</body></html>")
    out = night_loop.run_night_cycle(db, offline=True, run_id="night-test")
    assert out["cards"]["checked"] == 1
    assert out["cards"]["changed"] == 0
    assert len(db.read("SELECT 1 FROM cards")) == 1


def test_offline_no_pages_skipped(env):
    """В кэше нет страниц домена — карточка честно пропущена, без краха."""
    db = env["db"]
    _save_card(db, _card())
    _cache_page(db, "https://other.mid.ru/", "<html>чужой домен</html>")
    out = night_loop.run_night_cycle(db, offline=True, run_id="night-test")
    assert out["cards"]["skipped"] == 1
    assert out["cards"]["checked"] == 0
    assert out["cards"]["changed"] == 0
    assert len(db.read("SELECT 1 FROM cards")) == 1


def test_run_night_cycle_live_writes_night_runs(env, monkeypatch):
    """live-цикл: ре-чек пула + сбор страниц → запись в night_runs."""
    db = env["db"]
    _save_card(db, _card())
    _cache_page(db, "https://austria.mid.ru/", SAME_PAGE)
    db.write("INSERT INTO proxies (ip, port, protocol) VALUES (?,?,?)",
             ("10.0.0.2", 81, "http"))
    env["state"]["per_proxy"] = {"10.0.0.2": "2.2.2.2"}
    monkeypatch.setattr(night_loop, "_search_sources", list)
    monkeypatch.setattr(night_loop, "_fetch_source", lambda u: "")
    monkeypatch.setattr(
        night_loop, "_collected_urls", lambda u: ["https://austria.mid.ru/"])
    out = night_loop.run_night_cycle(db, run_id="night-live-test")
    assert out["offline"] is False
    row = db.read("SELECT * FROM night_runs WHERE run_id='night-live-test'")[0]
    assert row["offline"] == 0
    assert row["proxies_checked"] == 1 and row["proxies_alive"] == 1
    assert row["cards_checked"] == 1 and row["cards_changed"] == 0


# ------------------------------------------------------------------ прокси

def test_night_proxies_recheck_remove_add(env, monkeypatch):
    """ФТ-2.6: мёртвый (fail_count >= 3) вычищен, живой пережил ре-чек,
    новые кандидаты из источника добавлены в пул."""
    db = env["db"]
    db.write("INSERT INTO proxies (ip, port, protocol, fail_count, rating) "
             "VALUES (?,?,?,?,?)", ("10.0.0.1", 80, "http", 2, 0.0))
    db.write("INSERT INTO proxies (ip, port, protocol, fail_count, rating) "
             "VALUES (?,?,?,?,?)", ("10.0.0.2", 81, "http", 0, 1.0))
    env["state"]["per_proxy"] = {
        "10.0.0.1": None,          # мёртв: 2+1 неудача → вычищен
        "10.0.0.2": "2.2.2.2",     # живой и анонимный
        "20.0.0.5": "2.2.2.2",     # новый: живой
        "20.0.0.6": None,          # новый: мёртв (fail_count=1, остаётся)
    }
    source_text = "20.0.0.5:3128\n20.0.0.6:8080\n10.0.0.2:81\n"
    monkeypatch.setattr(night_loop, "_search_sources",
                        lambda: ["https://prox.example/list"])
    monkeypatch.setattr(night_loop, "_fetch_source", lambda u: source_text)
    out = night_loop._night_proxies(db)
    assert out["checked"] == 2
    assert out["alive"] == 1
    assert out["removed"] == 1
    assert out["added"] == 2  # 10.0.0.2:81 уже в пуле — не добирался
    rows = {(r["ip"], r["port"]) for r in db.read("SELECT ip, port FROM proxies")}
    assert rows == {("10.0.0.2", 81), ("20.0.0.5", 3128), ("20.0.0.6", 8080)}
    dead = db.read("SELECT fail_count FROM proxies WHERE ip='20.0.0.6'")
    assert dead[0]["fail_count"] == 1  # мёртвый, но ниже порога удаления


def test_top_up_source_cap(env, monkeypatch):
    """Лимит источников (БЗ-4): не более _MAX_SOURCES запросов на доборы."""
    db = env["db"]
    counter = {"n": 0}

    def fake_fetch(url):
        n = counter["n"]
        counter["n"] += 1
        return f"3{n}.0.0.1:80"  # по одному уникальному кандидату

    monkeypatch.setattr(
        night_loop, "_search_sources",
        lambda: [f"https://s{i}.example/" for i in range(5)])
    monkeypatch.setattr(night_loop, "_fetch_source", fake_fetch)
    env["state"]["proxy_ip"] = "2.2.2.2"
    out = night_loop._night_proxies(db)
    assert counter["n"] == night_loop._MAX_SOURCES
    assert out["added"] == night_loop._MAX_SOURCES
    assert len(db.read("SELECT 1 FROM proxies")) == night_loop._MAX_SOURCES


def test_top_up_candidate_cap(env, monkeypatch):
    """Лимит кандидатов (БЗ-4): не более _MAX_CANDIDATES проверок."""
    db = env["db"]
    text = "\n".join(f"40.0.0.{i}:80" for i in range(15))
    monkeypatch.setattr(night_loop, "_search_sources",
                        lambda: ["https://s0.example/"])
    monkeypatch.setattr(night_loop, "_fetch_source", lambda u: text)
    env["state"]["proxy_ip"] = "2.2.2.2"
    out = night_loop._night_proxies(db)
    assert out["added"] == night_loop._MAX_CANDIDATES
    assert len(db.read("SELECT 1 FROM proxies")) == night_loop._MAX_CANDIDATES
