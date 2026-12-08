"""Тесты UI: хуки ядра (on_step/stop_check) + offscreen-смоук окна.

Моки LLM/инструментов — самодостаточные (как в test_agent.py), чтобы
тесты не зависели друг от друга. PyQt6 обязателен только для теста окна
(importorskip — без GUI-пакета ядро и CLI покрываются остальными).
"""
import subprocess
import sys
import time
from pathlib import Path
from typing import ClassVar

import pytest

PyQt6 = pytest.importorskip("PyQt6")

from PyQt6.QtWidgets import QApplication, QLabel

from src.agent.budgets import Budgets
from src.agent.core import AgentCore
from src.agent.memory import Memory
from src.agent.planner import Planner
from src.store.db import Database


# -- моки (копия паттерна test_agent.py, без кросс-импортов) ------------------
class FakeLLM:
    def __init__(self, responses):
        self.responses = list(responses)

    def complete(self, messages, tools=None):
        return self.responses.pop(0)


def tc_response(name, arguments, content=None, usage=(100, 20)):
    return {
        "content": content,
        "tool_calls": [{"id": "c", "name": name, "arguments": arguments}],
        "usage": {"prompt_tokens": usage[0], "completion_tokens": usage[1]},
        "finish_reason": "tool_calls",
    }


class EchoTool:
    name = "echo"
    description = "эхо-инструмент"
    parameters: ClassVar[dict] = {
        "type": "object", "properties": {"x": {"type": "string"}}, "required": []
    }

    def spec(self):
        return {"name": self.name, "description": self.description,
                "parameters": self.parameters}

    def validate(self, args):
        return args

    def run(self, args):
        return {"echo": args.get("x")}


def make_core(tmp_path, responses, budgets, registry):
    db = Database(str(tmp_path / "t.db"))
    db.init()
    llm = FakeLLM(responses)
    return AgentCore(
        llm=llm, planner=Planner(llm, router_prompt="тестовый роутер"),
        memory=Memory(db), budgets=budgets, registry=registry,
    ), db


# -- хуки ядра (работают и без GUI) -------------------------------------------
def test_on_step_receives_every_step_with_budgets(tmp_path):
    """Хук on_step видит 100% шагов (тот же, что трейс, ФТ-1.3) + снимок."""
    responses = [
        tc_response("echo", {"x": "hi"}),
        tc_response("finish", {"answer": {"ok": True}}),
    ]
    core, _db = make_core(tmp_path, responses, Budgets(max_steps=5),
                          {"echo": EchoTool()})
    seen = []
    out = core.run("эхо-тест", on_step=lambda s, b: seen.append((s, b)))
    assert out["status"] == "finished"
    assert [s.action for s, _ in seen] == ["echo", "finish"]
    assert seen[0][1]["steps"] == 1
    last = seen[-1][1]
    assert last["steps"] == 2
    assert last["tokens"] == 240  # 2 × (100 + 20) из мока


def test_stop_check_cancels_run_as_normal_stop(tmp_path):
    """Стоп из UI — нормальное завершение 'cancelled', не ошибка."""
    responses = [
        tc_response("echo", {"x": "1"}),
        tc_response("finish", {"answer": {"ok": True}}),
    ]
    core, _db = make_core(tmp_path, responses, Budgets(max_steps=5),
                          {"echo": EchoTool()})
    calls = {"n": 0}

    def stop_check():
        calls["n"] += 1
        return calls["n"] >= 2  # первый шаг пройти, второй — стоп

    out = core.run("стоп-тест", stop_check=stop_check)
    assert out["status"] == "cancelled"
    assert out["steps"] == 1
    assert out["answer"]["partial"] is True
    # llm_error НЕ подменяется: cancelled — «нормальное» завершение
    assert "error" not in out["answer"]


# -- окно (offscreen) ----------------------------------------------------------
@pytest.fixture(scope="module")
def qapp():
    import os

    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    app = QApplication.instance() or QApplication([])
    yield app


def test_window_renders_steps_and_health(qapp, tmp_path):
    from src.ui.window import MainWindow

    db = Database(str(tmp_path / "t.db"))
    db.init()
    win = MainWindow(db, limits={"max_steps": 25, "max_cost_usd": 0.5})

    win._on_step(
        {"index": 0, "thought": "думаю", "action": "echo",
         "action_input": {"x": "hi"}, "observation": '{"echo": "hi"}'},
        {"steps": 1, "tokens": 120, "cost_usd": 0.001},
    )
    win._on_step(
        {"index": 1, "thought": "", "action": "boom", "action_input": {},
         "observation": "ошибка: RuntimeError: сбой"},
        {"steps": 2, "tokens": 240, "cost_usd": 0.002},
    )
    # состояние: ошибки считаются, шаги/токены — по снимкам
    assert win._errors_lbl.text() == "1"
    assert win._steps_lbl.text() == "2 из 25"
    assert win._tokens_lbl.text() == "240"
    assert win._cost_lbl.text() == "$0.0020"
    # таймлайн: заголовки-подсказки на месте (неизвестные действия —
    # как есть; «boom» ошибочный — с пометкой)
    texts = [l.text() for l in win._chrono_container.findChildren(QLabel)]
    assert any(t == "echo" for t in texts)
    assert any(t == "boom" for t in texts)
    assert any("пробует иначе" in t for t in texts)
    # завершение: дружелюбный статус, JSON-ответ в свёрнутом блоке,
    # человекочитаемый итог
    win._on_done({"status": "finished", "answer": {"ok": True}})
    assert win._status_lbl.text() == "Готово"
    assert '"ok": true' in win._result_edit.toPlainText()
    assert "ok" in win._result_human.text()
    win.close()


def test_chronology_follows_latest_step(qapp, tmp_path):
    """Скролл следует за новым блоком (stick-to-bottom) и не «ныряет»
    в старое дно; если пользователь прокрутил вверх читать старые шаги,
    вид не дёргают вниз (регрессия: «окно вниз уходит, не видно
    комментариев каждый раз», 2026-11-24)."""
    from src.ui.window import MainWindow

    db = Database(str(tmp_path / "t.db"))
    db.init()
    win = MainWindow(db, limits={"max_steps": 25, "max_cost_usd": 0.5})
    win.show()
    sb = win._chrono_scroll.verticalScrollBar()

    def step(i):
        win._on_step(
            {"index": i, "thought": "думает", "action": "echo",
             "action_input": {"x": i}, "observation": "x" * 800},
            {"steps": i + 1, "tokens": 10 * (i + 1), "cost_usd": 0.001})

    for i in range(8):  # достаточно, чтобы контент перерос окно
        step(i)
        qapp.processEvents()
    assert sb.maximum() > 0  # контент выше вьюпорта — есть что скроллить
    assert sb.value() == sb.maximum()  # прилеплено к дну = виден новый блок

    # Пользователь ушёл читать старые шаги — не дёргаем вниз.
    sb.setValue(0)
    qapp.processEvents()
    step(8)
    qapp.processEvents()
    assert sb.value() == 0

    # Вернулся на дно — слежение возобновилось.
    sb.setValue(sb.maximum())
    qapp.processEvents()
    step(9)
    qapp.processEvents()
    assert sb.value() == sb.maximum()
    win.close()


# -- панель «Активный прокси» (2026-12-07) ------------------------------------

LIMITS = {"max_steps": 25, "max_cost_usd": 0.5}


def _seed_pool(db, rows):
    """rows: (ip, port, anonymous, latency_ms, fail_count, fail_reason)."""
    for ip, port, anon, lat, fail_count, reason in rows:
        db.write(
            "INSERT INTO proxies (ip, port, protocol, anonymous, "
            "latency_ms, fail_count, fail_reason, checked_at) "
            "VALUES (?, ?, 'http', ?, ?, ?, ?, "
            "'2026-12-07T10:20:30+00:00')",
            (ip, port, anon, lat, fail_count, reason),
        )


def _make_win(qapp, tmp_path, rows=()):
    from src.ui.window import MainWindow

    db = Database(str(tmp_path / "t.db"))
    db.init()
    _seed_pool(db, rows)
    return MainWindow(db, limits=LIMITS)


def test_proxy_panel_picks_fastest_live_proxy(qapp, tmp_path):
    """Стартовый выбор: самый быстрый живой (fail_count<3, fail_reason='ok');
    прозрачный и исчерпанный — не кандидаты."""
    win = _make_win(qapp, tmp_path, rows=[
        ("1.1.1.1", 8080, 1, 500, 0, "ok"),
        ("2.2.2.2", 8080, 1, 100, 0, "ok"),          # самый быстрый
        ("3.3.3.3", 9090, 0, 50, 0, "transparent"),  # не анонимный
        ("4.4.4.4", 9090, 1, 10, 3, "host_dead_or_blocked"),  # fail_count≥3
    ])
    assert win._active_proxy == ("2.2.2.2", 8080)
    assert win._proxy_addr_lbl.text() == "2.2.2.2:8080"
    assert win._proxy_status_lbl.text() == "жив · анонимный"
    assert win._proxy_latency_lbl.text() == "100 мс"
    assert win._proxy_anon_lbl.text() == "анонимный"
    assert win._proxy_checked_lbl.text() == "10:20:30"
    win._proxy_timer.stop()
    win.close()


def test_proxy_panel_empty_pool(qapp, tmp_path):
    win = _make_win(qapp, tmp_path)
    assert win._active_proxy is None
    assert win._proxy_addr_lbl.text() == "—"
    assert win._proxy_status_lbl.text() == "живых прокси в пуле нет"
    # «Сменить» и «Подключить» — дружелюбно, без падения (НД-2)
    win._on_proxy_switch()
    assert "нет" in win._proxy_msg_lbl.text().lower()
    win._on_proxy_connect()
    assert "нет активного" in win._proxy_msg_lbl.text().lower()
    win._proxy_timer.stop()
    win.close()


def test_proxy_switch_skips_current_and_dead(qapp, tmp_path):
    win = _make_win(qapp, tmp_path, rows=[
        ("1.1.1.1", 8080, 1, 100, 0, "ok"),
        ("2.2.2.2", 8080, 1, 200, 0, "ok"),
        ("3.3.3.3", 9090, 1, 50, 4, "port_closed"),   # исчерпан
    ])
    assert win._active_proxy == ("1.1.1.1", 8080)
    win._on_proxy_switch()  # следующий живой (по задержке), минуя текущего
    assert win._active_proxy == ("2.2.2.2", 8080)
    assert "2.2.2.2:8080" in win._proxy_msg_lbl.text()
    win._on_proxy_switch()  # живой другой — возвращаемся к нему
    assert win._active_proxy == ("1.1.1.1", 8080)
    assert win._active_proxy != ("3.3.3.3", 9090)  # исчерпанный — никогда

    # Один живой в пуле — «Сменить» не меняет выбор (отдельная БД,
    # не общий с первым окном пул).
    solo = tmp_path / "solo"
    solo.mkdir()
    win2 = _make_win(qapp, solo, rows=[("5.5.5.5", 7070, 1, 50, 0, "ok")])
    assert win2._active_proxy == ("5.5.5.5", 7070)
    win2._on_proxy_switch()
    assert win2._active_proxy == ("5.5.5.5", 7070)
    assert "других живых" in win2._proxy_msg_lbl.text().lower()
    win2._proxy_timer.stop()
    win2.close()
    win._proxy_timer.stop()
    win.close()


def test_proxy_connect_button_shows_stub_commands(qapp, tmp_path):
    """«Подключить (заглушка)»: команды на виду, компьютер НЕ подключается."""
    win = _make_win(qapp, tmp_path, rows=[("1.1.1.1", 8080, 1, 100, 0, "ok")])
    win._on_proxy_connect()
    text = win._proxy_cmd_box.toPlainText()
    assert "Set-NetProxy -ProxyServer '1.1.1.1:8080'" in text
    assert 'netsh winhttp set proxy "proxy-server=1.1.1.1:8080"' in text
    assert "Set-NetProxy -Reset" in text
    assert "netsh winhttp reset proxy" in text
    # offscreen-окно не показано: проверяем флаг видимости, а не экран
    assert not win._proxy_cmd_box.isHidden()
    assert "заглушка" in win._proxy_msg_lbl.text().lower()
    win._proxy_timer.stop()
    win.close()


def _wait_worker(qapp, win, timeout_s=15.0):
    """Дождаться, пока worker-панели доставит сигнал (queued) в GUI-поток."""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        qapp.processEvents()
        if win._proxy_check_worker is None and \
                win._model_check_worker is None:
            return
        time.sleep(0.01)
    raise AssertionError("worker не завершился за отведённое время")


def test_proxy_tick_auto_switches_dead_proxy(qapp, tmp_path, monkeypatch):
    """QTimer ~60 с: активный мёртв → автопереключение + уведомление
    (проверка — в потоке; check_proxy замочен: без сети)."""
    import src.tools.check_proxy as cp

    win = _make_win(qapp, tmp_path, rows=[
        ("1.1.1.1", 8080, 1, 100, 0, "ok"),
        ("2.2.2.2", 8080, 1, 200, 0, "ok"),
    ])
    assert win._active_proxy == ("1.1.1.1", 8080)

    def fake_run(self, args):
        return {"proxy": f"{args['ip']}:{args['port']}", "live": False,
                "latency_ms": None, "anonymous": None, "ok": False,
                "fail_reason": "port_closed"}

    monkeypatch.setattr(cp.CheckProxyTool, "run", fake_run)
    win._proxy_tick()  # то, что делает QTimer раз в минуту
    _wait_worker(qapp, win)
    assert win._active_proxy == ("2.2.2.2", 8080)
    msg = win._proxy_msg_lbl.text()
    assert "⚠ 1.1.1.1:8080 мёртв (port_closed)" in msg
    assert "переключено на 2.2.2.2:8080" in msg
    assert "заглушка" in msg
    win._proxy_timer.stop()
    win.close()


def test_proxy_tick_keeps_alive_proxy(qapp, tmp_path, monkeypatch):
    """Активен жив — переключения нет (в т.ч. egress_dead: не вердикт)."""
    import src.tools.check_proxy as cp

    win = _make_win(qapp, tmp_path, rows=[("1.1.1.1", 8080, 1, 100, 0, "ok")])
    monkeypatch.setattr(
        cp.CheckProxyTool, "run",
        lambda self, args: {"proxy": "1.1.1.1:8080", "live": True,
                            "latency_ms": 120, "anonymous": 1, "ok": True,
                            "fail_reason": "ok"})
    win._proxy_tick()
    _wait_worker(qapp, win)
    assert win._active_proxy == ("1.1.1.1", 8080)
    assert "переключено" not in win._proxy_msg_lbl.text()
    assert "жив" in win._proxy_msg_lbl.text()

    monkeypatch.setattr(
        cp.CheckProxyTool, "run",
        lambda self, args: {"proxy": "1.1.1.1:8080", "live": None,
                            "latency_ms": None, "anonymous": None,
                            "ok": False, "fail_reason": "egress_dead"})
    win._proxy_tick()  # egress_dead — НЕ переключение (WHY #20)
    _wait_worker(qapp, win)
    assert win._active_proxy == ("1.1.1.1", 8080)
    assert "egress" in win._proxy_msg_lbl.text().lower()
    win._proxy_timer.stop()
    win.close()


# -- строка статуса (2026-12-07) ---------------------------------------------

def test_status_line_shows_human_step(qapp, tmp_path):
    win = _make_win(qapp, tmp_path)
    win._on_step(
        {"index": 6, "thought": "", "action": "fetch_page",
         "action_input": {"url": "https://example.com/contacts"},
         "observation": "ok"},
        {"steps": 7, "tokens": 100, "cost_usd": 0.001},
    )
    assert win._status_lbl.text() == (
        "Выполняю: шаг 7/25 — Открываю страницу: example.com")
    win._on_done({"status": "finished", "answer": {"ok": True}})
    assert win._status_lbl.text() == "Готово"  # финал заменяет строку шага
    win._proxy_timer.stop()
    win.close()


# -- панель «Модель» (2026-12-07) --------------------------------------------

def test_model_panel_save_and_check(qapp, tmp_path, monkeypatch):
    """«Сохранить» — только LLM_* в .env (чужие строки целы), поле ключа
    очищается (БЗ-2); «Проверить» — в потоке, список моделей в сообщении."""
    import src.ui.model_settings as ms

    win = _make_win(qapp, tmp_path)
    env = str(tmp_path / ".env")
    with open(env, "w", encoding="utf-8") as f:
        f.write("# настройки\nOTHER_VAR=stay\n")
    win._env_path = env  # тест не трогает настоящий .env проекта
    win._model_url_edit.setText("http://srv:8010/v1")
    win._model_name_edit.setText("m1")
    win._model_key_edit.setText("sk-123")
    win._on_model_save()

    with open(env, encoding="utf-8") as f:
        lines = f.read().splitlines()
    assert "OTHER_VAR=stay" in lines            # чужие строки не тронуты
    assert "LLM_BASE_URL=http://srv:8010/v1" in lines
    assert "LLM_MODEL=m1" in lines
    assert "LLM_API_KEY=sk-123" in lines
    assert win._model_key_edit.text() == ""     # БЗ-2: ключ не остаётся
    assert "sk-123" not in win._model_msg_lbl.text()
    assert "m1" in win._llm_lbl.text()          # тех-детали обновлены

    # «Проверить»: ключ пуст в поле → текущий из окружения; сеть замочена.
    monkeypatch.setenv("LLM_API_KEY", "sk-env")

    def fake_check(base_url, key, timeout_s=10.0, client=None):
        assert base_url == "http://srv:8010/v1"
        assert key == "sk-env"
        return {"ok": True, "models": ["m1", "m2"],
                "message": "OK: сервер жив, ключ принят — моделей: 2"}

    monkeypatch.setattr(ms, "check_llm_server", fake_check)
    win._on_model_check()
    _wait_worker(qapp, win)
    assert "моделей: 2" in win._model_msg_lbl.text()
    win._proxy_timer.stop()
    win.close()


def test_model_panel_save_requires_fields(qapp, tmp_path):
    win = _make_win(qapp, tmp_path)
    win._model_url_edit.setText("")
    win._model_name_edit.setText("m1")
    win._on_model_save()
    assert "заполните" in win._model_msg_lbl.text().lower()
    win._proxy_timer.stop()
    win.close()


def test_worker_thread_signals_reach_window(qapp):
    """Живой мост: QThread → pyqtSignal (queued) → окно.

    Единственный путь, который прямые вызовы _on_step не покрывают
    (реальная схема «Запустить» → окно). Запускается подпроцессом
    (tests/ui_bridge_check.py): в основном процессе pytest, после
    других Qt-тестов (разделяемый модульный QApplication), сценарий
    нестабилен — процесс завершается без сообщения; в чистом
    процессе путь стабилен.
    """
    r = subprocess.run(
        [sys.executable, str(Path(__file__).parent / "ui_bridge_check.py")],
        capture_output=True, text=True, timeout=120, check=False,
    )
    assert "BRIDGE-CHECK: PASS" in r.stdout, (
        f"stdout:\n{r.stdout}\nstderr:\n{r.stderr}")
