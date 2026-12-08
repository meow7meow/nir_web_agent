"""Эксперимент-приёмка Этапа 3 (главный эксперимент НИР): инжектированная
смена вёрстки → поля сохраняются БЕЗ правки кода (порог ≥70%).

Сценарий (полностью детерминированный, без LLM):
1. запуск 1 — вёрстка v1 (class-разметка, значения в тексте): уровень 2
   находит значения, из них ОБУЧАЮТСЯ L1-шаблоны (ФТ-4.3);
2. смена вёрстки: class-имена переименованы, элементы переупакованы,
   телефоны/e-mail — в tel:/mailto:-ссылки (как сайт делает при ребренде;
   текстовые данные сохранены — как на реальных сайтах);
3. запуск 2 — старые шаблоны промахнулись, уровень 2 нашёл ТЕ ЖЕ значения
   (retention %), из них переобучены новые шаблоны;
4. запуск 3 — уровень 1 попадает по новым шаблонам: домен «исцелился».

Плюс дорожка систематической неудачи (ФТ-4.4): поле исчезло со страниц →
3 прогона подряд — домен помечен «требует обновления шаблонов», сбор
продолжается уровнями 2–3; поле вернулось — самоисцеление, отметка снята.
"""
import pytest

from src.agent.memory import Memory
from src.store.db import Database
from src.tools import extract_structured
from src.tools.base import ToolError
from src.tools.extract_structured import ExtractStructuredTool

FIELDS = ["website", "phones", "email", "address", "head", "working_hours"]

# Вёрстка v1: class-разметка, значения в «текстовых строках»,
# семантических элементов нет — шаблоны будут позиционными.
LAYOUT_V1 = (
    "<html><body>"
    "<h1>Посольство России в Примерии</h1>"
    '<div class="contacts-block">'
    '<p class="contact-line">Тел.: +371 6722 1234</p>'
    '<p class="contact-line">E-mail: info@demo.mid.ru</p>'
    '<p class="contact-line">Адрес: Brivibas Street 10, Riga LV-1010</p>'
    "</div>"
    "</body></html>"
)

# Вёрстка v2 (смена при «ребренде»): class переименованы, блок
# переупакован в <aside>, телефоны/e-mail стали tel:/mailto:-ссылками.
LAYOUT_V2 = (
    "<html><body>"
    '<div class="header-v2"><h1>Посольство России в Примерии</h1></div>'
    '<aside class="side-panel">'
    '<span class="ph-label">Тел.:</span> '
    '<a class="ph-link" href="tel:+371 6722 1234">+371 6722 1234</a> '
    '<a class="em-link" href="mailto:info@demo.mid.ru">info@demo.mid.ru</a>'
    '<div class="addr-box"><p>Brivibas Street 10, Riga LV-1010</p></div>'
    "</aside>"
    "</body></html>"
)


@pytest.fixture
def env(tmp_path):
    db = Database(str(tmp_path / "t.db"))
    db.init()
    env: dict = {
        "db": db,
        # страницы смотрим ЧЕРЕЗ env: тесты могут заменить env["pages"]
        # целиком (смена домена/вёрстки), и fetch должен видеть новое
        "pages": {"https://demo.mid.ru/": LAYOUT_V1},
        "calls": [],
    }

    def fake(url, proxy):
        env["calls"].append(url)
        if url not in env["pages"]:
            raise ToolError(f"fetch_page: HTTP 404 для {url}")
        return env["pages"][url]

    extract_structured.configure(db=db, fetch=fake, llm_extract=None)
    yield env
    extract_structured.configure(db=None, fetch=None, llm_extract=None)


def _run(env, fields, run_id):
    return ExtractStructuredTool().run(
        {"urls": list(env["pages"]), "fields": fields, "run_id": run_id}
    )


def test_layout_change_retention_and_healing(env):
    # -- запуск 1: вёрстка v1, холодная БД — всё уровнем 2, шаблоны обучены
    out1 = _run(env, FIELDS, "stage3-1")
    found1 = set(out1["fields"])
    assert found1 == {"website", "phones", "email", "address"}
    assert out1["missing"] == ["head", "working_hours"]  # уровень 3 — честно
    assert all(
        out1["fields"][f]["level"] == "l2_heuristic" for f in found1
    )
    rows = env["db"].read(
        "SELECT field, selector FROM selector_templates ORDER BY field"
    )
    assert {r["field"] for r in rows} == {"phones", "email", "address"}
    # website — origin: шаблон бессмысленен, не обучается
    assert env["db"].read(
        "SELECT COUNT(*) AS n FROM episodes WHERE run_id = 'stage3-1'"
    )[0]["n"] == 6  # журнал запусков: все 6 полей (ФТ-4.2)

    # -- смена вёрстки (инжект)
    env["pages"]["https://demo.mid.ru/"] = LAYOUT_V2

    # -- запуск 2: старые шаблоны мертвы, уровень 2 нашёл ТЕ ЖЕ значения
    out2 = _run(env, FIELDS, "stage3-2")
    found2 = set(out2["fields"])
    retention = len(found1 & found2) / len(found1)
    assert retention >= 0.7  # КРИТЕРИЙ ПРИЁМКИ НИР
    assert found2 == found1
    for f in found1:
        assert out2["fields"][f]["value"] == out1["fields"][f]["value"], f

    # -- запуск 3: уровень 1 попадает по НОВЫМ шаблонам — домен исцелён
    out3 = _run(env, FIELDS, "stage3-3")
    assert out3["fields"]["phones"]["level"] == "l1_selector"
    assert out3["fields"]["email"]["level"] == "l1_selector"
    assert out3["fields"]["address"]["level"] == "l1_selector"
    assert out3["fields"]["phones"]["confidence"] == 0.9
    for f in found1:
        assert out3["fields"][f]["value"] == out1["fields"][f]["value"], f
    # переобучение дало СЕМАНТИЧЕСКИЕ шаблоны (прочее позиционных путей)
    sel = {
        r["field"]: r["selector"]
        for r in env["db"].read("SELECT field, selector FROM selector_templates")
    }
    assert sel["phones"] == 'a[href^="tel:"]'
    assert sel["email"] == 'a[href^="mailto:"]'
    assert sel["address"] == "aside > div > p"
    # ни одного промаха не осталось: отметок о деградации нет (ФТ-4.4)
    assert Memory(env["db"]).is_flagged("demo.mid.ru") is False


def test_systematic_failure_flags_domain_and_heals(env):
    """ФТ-4.4: ≥3 прогона подряд неудач L1 — домен помечен, сбор уровнями
    2–3; поле вернулось — самоисцеление, отметка снята."""
    env["pages"] = {
        "https://broken.mid.ru/": (
            "<html><body><h1>Консульский отдел</h1>"
            "<p>Тел.: +1 202 555 0147</p></body></html>"
        )
    }
    mem = Memory(env["db"])
    _run(env, ["phones"], "b-1")  # L2 нашёл, шаблон «p» обучен

    # поле исчезло со страниц (контакты перенесли в PDF)
    env["pages"]["https://broken.mid.ru/"] = (
        "<html><body><h1>Консульский отдел</h1>"
        "<p>Телефоны — в приложении (PDF)</p></body></html>"
    )
    for i in (2, 3, 4):
        out = _run(env, ["phones"], f"b-{i}")
        assert "phones" in out["missing"]  # сбор продолжился, краша нет
    assert "broken.mid.ru:phones" in out["degraded_templates"]
    assert mem.is_flagged("broken.mid.ru") is True  # ФТ-4.4: 3 подряд
    # дублей в failures нет (3 прогона — одна запись)
    assert env["db"].read("SELECT COUNT(*) AS n FROM failures")[0]["n"] == 1

    # поле вернулось (теперь tel:-ссылкой) — самоисцеление
    env["pages"]["https://broken.mid.ru/"] = (
        '<html><body><p>'
        '<a href="tel:+1 202 555 0147">+1 202 555 0147</a></p></body></html>'
    )
    out5 = _run(env, ["phones"], "b-5")
    assert out5["fields"]["phones"]["value"] == ["+12025550147"]
    assert out5["fields"]["phones"]["level"] == "l2_heuristic"
    out6 = _run(env, ["phones"], "b-6")
    assert out6["fields"]["phones"]["level"] == "l1_selector"
    assert out6["fields"]["phones"]["value"] == ["+12025550147"]
    assert mem.is_flagged("broken.mid.ru") is False  # отметка снята
