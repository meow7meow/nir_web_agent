"""Тесты LLM-as-judge (src/judge) на httpx.MockTransport.

Покрыто: вердикты (supported/partial/unsupported, fence, невалидный JSON
→ error), НД-2 (LLMError → «error», а не исключение), no_source (нет
страниц офиса в кэше → LLM не вызывается), БЗ-1 (фрагмент ≤32K), upsert
в judgments (без дублей), «skipped» без LLM, website не судится,
колонка «судья» в HTML-отчёте.
"""
import json

import httpx

from src.agent.llm import LLMClient
from src.judge import _fragment, judge_card
from src.report import build_report
from src.store.db import Database

BASE = "http://llm.test/v1"


def make_db(tmp_path, website="http://x.test",
            page_text="Директор представительства Иванов Иван") -> Database:
    db = Database(str(tmp_path / "t.db"))
    db.init()
    card = {
        "name": "Тестовое представительство",
        "type": "посольство",
        "country": "Тестландия",
        "city": None,
        "address": "Тестовая ул., 1",
        "phones": ["+1555000111"],
        "fax": None,
        "email": ["a@x.test"],
        "website": website,
        "working_hours": None,
        "head": "Иванов Иван",
        "fields_provenance": {
            "address": {"source": "сайт представительства",
                        "level": "l2_heuristic", "confidence": 0.7},
            "phones": {"source": "сайт представительства",
                       "level": "l2_heuristic", "confidence": 0.7},
            "email": {"source": "сайт представительства",
                      "level": "l2_heuristic", "confidence": 0.7},
            "head": {"source": "сайт представительства",
                     "level": "l3_llm", "confidence": 0.5},
        },
        "conflicts_with_mid": [],
        "collected_at": "2026-11-23T00:00:00+00:00",
        "run_id": "jr1",
        "missing": ["city", "fax", "working_hours"],
    }
    db.write("INSERT INTO cards (run_id, name, card_json, collected_at) "
             "VALUES (?,?,?,?)",
             ("jr1", card["name"], json.dumps(card, ensure_ascii=False),
              card["collected_at"]))
    if page_text:
        db.write("INSERT INTO page_cache (url, fetched_at, ttl_s, html) "
                 "VALUES (?,?,?,?)",
                 ("http://x.test/contacts", "2026-11-23T00:00:00+00:00", 3600,
                  f"<html><body><p>{page_text}</p></body></html>"))
    return db


def client_with(contents, monkeypatch, status=200):
    """LLMClient с MockTransport. :param contents: str или список ответов
    (список — по порядку вызовов); возвращает (client, calls)."""
    monkeypatch.setenv("LLM_API_KEY", "sk-test-key")
    if isinstance(contents, str):
        contents = [contents]
    calls: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        content = contents[min(len(calls) - 1, len(contents) - 1)]
        return httpx.Response(status, json={
            "choices": [{"message": {"role": "assistant", "content": content},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        })

    client = LLMClient(model="test-model", base_url=BASE,
                       client=httpx.Client(transport=httpx.MockTransport(handler)))
    return client, calls


# ------------------------------------------------------------- вердикты

def test_supported_verdict(tmp_path, monkeypatch):
    db = make_db(tmp_path)
    client, _ = client_with(
        '{"verdict": "supported", "evidence": "Иванов Иван", "confidence": 0.9}',
        monkeypatch)
    res = judge_card(db, client=client)
    assert res["status"] == "ok"
    assert res["office_domain"] == "x.test"
    assert res["pages_used"] == 1
    assert res["results"]["head"]["verdict"] == "supported"
    assert res["results"]["head"]["evidence"] == "Иванов Иван"
    # 4 поля: address, phones, email, head (missing — не судятся)
    assert res["summary"]["supported"] == 4
    assert res["by_level"]["l3_llm"]["supported"] == 1
    row = db.read("SELECT * FROM judgments WHERE field='head'")[0]
    assert row["run_id"] == "jr1" and row["verdict"] == "supported"
    assert row["model"] == "test-model" and row["judged_at"]


def test_partial_and_unsupported(tmp_path, monkeypatch):
    db = make_db(tmp_path, page_text="телефон: 555")
    client, _ = client_with([
        '{"verdict": "partial", "evidence": "Тестовая ул.", "confidence": 0.6}',
        '{"verdict": "partial", "evidence": "+1555000", "confidence": 0.7}',
        '{"verdict": "unsupported", "evidence": "", "confidence": 0.8}',
        '{"verdict": "supported", "evidence": "Иванов", "confidence": 0.9}',
    ], monkeypatch)
    res = judge_card(db, client=client)
    assert res["summary"]["partial"] == 2
    assert res["summary"]["unsupported"] == 1
    assert res["summary"]["supported"] == 1
    # порядок вызовов — порядок _JUDGE_FIELDS
    assert res["results"]["address"]["verdict"] == "partial"
    assert res["results"]["phones"]["verdict"] == "partial"
    assert res["results"]["email"]["verdict"] == "unsupported"
    assert res["results"]["head"]["verdict"] == "supported"


def test_markdown_fence_stripped(tmp_path, monkeypatch):
    db = make_db(tmp_path)
    client, _ = client_with(
        '```json\n{"verdict": "supported", "evidence": "x", "confidence": 0.5}\n```',
        monkeypatch)
    res = judge_card(db, client=client)
    assert res["results"]["head"]["verdict"] == "supported"


def test_invalid_json_is_error(tmp_path, monkeypatch):
    db = make_db(tmp_path)
    client, _ = client_with("вообще без JSON", monkeypatch)
    res = judge_card(db, client=client)
    assert all(j["verdict"] == "error" for j in res["results"].values())
    assert res["summary"]["error"] == 4


def test_unknown_verdict_is_error(tmp_path, monkeypatch):
    db = make_db(tmp_path)
    client, _ = client_with('{"verdict": "great", "evidence": ""}', monkeypatch)
    res = judge_card(db, client=client)
    assert res["summary"]["error"] == 4


def test_llm_error_is_error_verdict(tmp_path, monkeypatch):
    """НД-2: 4xx от LLM → честный «error» по полям, а не исключение."""
    db = make_db(tmp_path)
    client, _ = client_with("", monkeypatch, status=401)
    res = judge_card(db, client=client)
    assert res["status"] == "ok"
    assert res["summary"]["error"] == 4


# ------------------------------------------------------------ источники

def test_no_source_when_no_pages(tmp_path, monkeypatch):
    db = make_db(tmp_path, website=None, page_text=None)
    client, calls = client_with("{}", monkeypatch)
    res = judge_card(db, client=client)
    assert all(j["verdict"] == "no_source" for j in res["results"].values())
    assert res["summary"]["no_source"] == 4
    assert calls == []  # LLM не вызывается
    rows = db.read("SELECT verdict FROM judgments")
    assert len(rows) == 4 and all(r["verdict"] == "no_source" for r in rows)


def test_no_card(tmp_path, monkeypatch):
    db = Database(str(tmp_path / "empty.db"))
    db.init()
    res = judge_card(db)
    assert res["status"] == "no_card"


def test_skipped_without_llm(tmp_path, monkeypatch):
    db = make_db(tmp_path)
    monkeypatch.delenv("LLM_MODEL", raising=False)
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    res = judge_card(db)
    assert res["status"] == "skipped"
    assert db.read("SELECT 1 FROM judgments") == []


def test_run_id_selects_card(tmp_path, monkeypatch):
    db = make_db(tmp_path)
    res = judge_card(db, run_id="нет-такого", client=_client_no_calls(monkeypatch))
    assert res["status"] == "no_card"


def _client_no_calls(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "sk-test-key")
    return LLMClient(model="test-model", base_url=BASE,
                     client=httpx.Client(transport=httpx.MockTransport(
                         lambda r: httpx.Response(200, json={
                             "choices": [{"message": {"role": "assistant",
                                                      "content": "{}"},
                                          "finish_reason": "stop"}],
                             "usage": {}}))))


# ------------------------------------------------------------ БЗ-1 / БЗ-3

def test_fragment_respects_bz1():
    texts = [("http://x.test/0", "A" * 60_000),
             ("http://x.test/1", "B" * 60_000)]
    frag = _fragment(texts)
    assert len(frag) <= 32_000 + 2
    assert "http://x.test/1" not in frag  # вторая страница не влезла
    assert frag.startswith("--- http://x.test/0 ---\n")


def test_upsert_no_duplicates(tmp_path, monkeypatch):
    db = make_db(tmp_path)
    client, _ = client_with(
        '{"verdict": "supported", "evidence": "x", "confidence": 0.9}',
        monkeypatch)
    judge_card(db, client=client)
    judge_card(db, client=client)
    rows = db.read("SELECT 1 FROM judgments WHERE run_id='jr1'")
    assert len(rows) == 4  # полей 4, дублей нет


def test_website_not_judged(tmp_path, monkeypatch):
    db = make_db(tmp_path)
    client, calls = client_with(
        '{"verdict": "supported", "evidence": "x", "confidence": 0.9}',
        monkeypatch)
    res = judge_card(db, client=client)
    assert "website" not in res["results"]
    assert len(calls) == 4


# --------------------------------------------------------------- отчёт

def test_report_shows_judge(tmp_path, monkeypatch):
    db = make_db(tmp_path)
    client, _ = client_with(
        '{"verdict": "supported", "evidence": "точная цитата", "confidence": 0.9}',
        monkeypatch)
    judge_card(db, client=client)
    doc = build_report(db.path)
    assert "<th style=\"width:160px\">судья</th>" in doc
    assert "✓ обосновано" in doc
    assert "точная цитата" in doc
    assert '<span class="badge ok">✓ обосновано</span>' in doc


def test_report_without_judgments_table(tmp_path):
    """Старая БД (до LLM-as-judge): отчёт строится без ошибки."""
    import sqlite3

    dbp = str(tmp_path / "old.db")
    Database(dbp).init()
    with sqlite3.connect(dbp) as conn:
        conn.execute("DROP TABLE judgments")  # эмулируем старую схему
    doc = build_report(dbp)
    assert "Карточек нет" in doc
