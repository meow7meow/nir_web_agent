"""Проверка живого моста QThread → GUI в ЧИСТОМ процессе (offscreen).

Запускается из test_ui.py подпроцессом: в основном процессе pytest,
после других Qt-тестов (разделяемый модульный QApplication), этот
сценарий нестабилен (процесс завершается без сообщения) — в чистом
процессе путь стабилен. Скрипт самодостаточен: fake-агент вместо
LLM/сети, реальные AgentWorker + MainWindow, queued-сигналы.
"""
import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

os.environ["QT_QPA_PLATFORM"] = "offscreen"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PyQt6.QtWidgets import QApplication, QLabel

import src.main as cli
from src.store.db import Database
from src.ui.window import MainWindow
from src.ui.worker import AgentWorker


def fake_run_mode1(db, on_step=None, stop_check=None):
    for i in range(3):
        on_step(
            SimpleNamespace(index=i, thought=f"шаг {i}", action="echo",
                            action_input={"x": i},
                            observation='{"echo": "ok"}'),
            {"steps": i + 1, "tokens": 10 * (i + 1),
             "cost_usd": 0.001 * (i + 1)},
        )
        time.sleep(0.05)
    return {"status": "finished", "answer": {"ok": True}, "steps": 3}


def main() -> int:
    cli.run_mode1 = fake_run_mode1
    app = QApplication(sys.argv)
    db = Database(os.path.join(tempfile.mkdtemp(), "t.db"))
    db.init()
    win = MainWindow(db, limits={"max_steps": 25, "max_cost_usd": 0.5})
    win.show()
    worker = AgentWorker(db, "proxies")
    win._worker = worker
    worker.step_ready.connect(win._on_step)
    worker.run_done.connect(win._on_done)
    worker.run_failed.connect(win._on_failed)
    worker.finished.connect(win._set_running_ui)
    worker.start()

    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        app.processEvents()
        if win._status_lbl.text() == "Готово":
            break
        time.sleep(0.02)

    texts = [l.text() for l in win._chrono_container.findChildren(QLabel)]
    ok = (
        win._status_lbl.text() == "Готово"
        and any(t == "echo" for t in texts)
        and win._steps_lbl.text() == "3 из 25"
        and '"ok": true' in win._result_edit.toPlainText()
    )
    print("BRIDGE-CHECK:", "PASS" if ok else "FAIL")
    if not ok:
        print("status:", repr(win._status_lbl.text()))
        print("rows:", texts)
    win.close()
    worker.wait(5000)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
