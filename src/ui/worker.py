"""Фоновый поток агента: тот же прогон, что у CLI, но с UI-хуками.

Агент живёт в QThread (GUI-поток не блокируется); каждый шаг
доставляется сигналом step_ready (мост поток → GUI), результат —
run_done/run_failed. Останов пользователя — threading.Event через
stop_check (ядро завершает прогон со статусом "cancelled").
"""
from __future__ import annotations

import threading

from PyQt6.QtCore import QThread, pyqtSignal


class AgentWorker(QThread):
    """Прогон режима 1 или 2 в фоне с доставкой шагов в GUI."""

    step_ready = pyqtSignal(dict, dict)  # (шаг, снимок бюджетов)
    run_done = pyqtSignal(dict)          # итог run()
    run_failed = pyqtSignal(str)         # не должно быть (ядро гасит
                                         # ошибки в наблюдения, НД-2),
                                         # но аварийный обрыв — сюда

    def __init__(self, db, mode: str, office_name: str = "") -> None:
        super().__init__()
        self._db = db
        self._mode = mode  # "proxies" | "card"
        self._office_name = office_name
        self._stop = threading.Event()

    def request_stop(self) -> None:
        """Кнопка «Стоп»: ядро завершит прогон после текущего шага."""
        self._stop.set()

    def _on_step(self, step, budgets: dict) -> None:
        self.step_ready.emit(
            {
                "index": step.index,
                "thought": step.thought,
                "action": step.action,
                "action_input": step.action_input,
                "observation": step.observation,
            },
            budgets,
        )

    def run(self) -> None:
        from src import main as cli

        try:
            if self._mode == "proxies":
                result = cli.run_mode1(
                    self._db, on_step=self._on_step, stop_check=self._stop.is_set
                )
            else:
                result = cli.run_mode2(
                    self._db, self._office_name,
                    on_step=self._on_step, stop_check=self._stop.is_set,
                )
        except Exception as e:  # noqa: BLE001 — авария вне ядра (не NД-2)
            self.run_failed.emit(f"{type(e).__name__}: {e}")
            return
        self.run_done.emit(result)


class ProxyCheckWorker(QThread):
    """check_proxy для панели «Активный прокси» (2026-12-07): сетевая
    проверка не должна блокировать GUI-поток. Результат в пул (proxies)
    пишет сам инструмент — кодом модуля (БЗ-3). Панель вызывает; агент
    (LLM) — нет: это UI-цепочка «проверить → подключить (заглушка)»."""

    check_done = pyqtSignal(object)  # dict от check_proxy
    check_failed = pyqtSignal(str)   # авария вне инструмента (НД-2 — редкость)

    def __init__(self, ip: str, port: int) -> None:
        super().__init__()
        self._ip = ip
        self._port = port

    def run(self) -> None:
        from src.tools import REGISTRY

        try:
            res = REGISTRY["check_proxy"].run(
                {"ip": self._ip, "port": self._port})
        except Exception as e:  # noqa: BLE001
            self.check_failed.emit(f"{type(e).__name__}: {e}")
            return
        self.check_done.emit(res)


class ModelCheckWorker(QThread):
    """GET /models для панели «Модель» (2026-12-07): проверка «сервер
    жив, ключ принят» не должна блокировать GUI-поток. check_llm_server
    сам деградирует в результат (НД-2); сюда — только аварийный обрыв.
    БЗ-2: ключ уходит только в Authorization, ни в сообщениях, ни в UI
    он не показывается (обеспечивает check_llm_server)."""

    check_done = pyqtSignal(object)  # dict от check_llm_server
    check_failed = pyqtSignal(str)

    def __init__(self, base_url: str, key: str) -> None:
        super().__init__()
        self._base_url = base_url
        self._key = key

    def run(self) -> None:
        from src.ui.model_settings import check_llm_server

        try:
            res = check_llm_server(self._base_url, self._key)
        except Exception as e:  # noqa: BLE001
            self.check_failed.emit(f"{type(e).__name__}: {e}")
            return
        self.check_done.emit(res)
