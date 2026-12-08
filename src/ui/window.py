"""Окно наблюдения за агентом: что делает агент + состояние прогона.

Облик (2026-12-08, «серьёзный минимализм»): светлый монохром — белый
фон, 1px-линии, без цветных карточек и плашек; цвет — только у статуса
(точка + отметки), данные — моноширинным. Тексты и структура прежние.

Человекочитаемая обёртка (2026-11-26, «подружелюбнее»): вместо жаргона
«ReAct: думал → действие → наблюдение» и сырого JSON на виду —
- карточки-режимы с описанием, что будет делать агент;
- таймлайн шагов с человеческими заголовками («Открываю страницу…»,
  «Проверяю прокси…»), сырые аргументы/результат свёрнуты в «▸ детали»
  (для защиты: один клик — и настоящий ReAct на виду);
- «Состояние» вместо «ЗДОРОВЬЕ»: шаг из N + прогресс, время, проблемные
  шаги; токены/$/LLM спрятаны в «▸ технические детали» (ключ — никогда,
  БЗ-2);
- внизу — дружелюбный итог (карточка словами, а не JSON), сырой JSON
  ответа свёрнут.

Три зоны:
- верх: заголовок + статус-плашка, режимы-карточки, Запустить / Остановить;
- центр: таймлайн слева, справа — панели «Состояние», «Активный прокси»,
  «Модель (LLM)»;
- низ: итог прогона (человечески) + JSON + «Открыть HTML-отчёт».

Окно — наблюдатель: агент крутится в AgentWorker (QThread), шаги
приходят сигналом step_ready; к БД окно обращается только SELECT'ами
(БЗ-3 — db.read отклоняет всё, что не SELECT).

Панель «Активный прокси» (2026-12-07): живой прокси из пула (режим 1)
+ кнопки «Проверить» (check_proxy в потоке) / «Сменить» (следующий
живой: fail_count < 3 AND fail_reason = 'ok') / «Подключить (заглушка)»
(ConnectProxyTool: команды, компьютер не подключается). Автопроверка
каждые ~60 с (QTimer): мёртв → автопереключение на следующий живой
+ уведомление. Панель «Модель» (2026-12-07): LLM_BASE_URL / LLM_MODEL
/ LLM_API_KEY → .env (только строки LLM_*, БЗ-2: ключ нигде не
показывается) + «Проверить» (GET /models в потоке: сервер жив,
ключ принят — список моделей). Новые настройки — со следующего прогона.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtGui import QFont
from PyQt6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from src.tools.base import ToolError
from src.tools.connect_proxy import ConnectProxyTool
from src.ui.model_settings import save_llm_env
from src.ui.worker import AgentWorker, ModelCheckWorker, ProxyCheckWorker

# Палитра (2026-12-08, «серьёзный минимализм»): светлый монохром — белый,
# чёрный и серые. Цвет — только у статусов (точка и мелкие отметки):
# зелёный/красный. Карточек с рамками и цветных плашек нет — секции
# отделяет 1px-линия. (WHY #21 для окна снят решением 2026-12-08: окно —
# рабочий инструмент, отчёт/презентация остаются в прежнем стиле.)
BG = "#FFFFFF"
CARD = "#FFFFFF"
PRIMARY = "#1A1F24"  # основной: твёрдая кнопка, прогресс, выделение
TEXT = "#1A1F24"
MUTED = "#6E7781"
LINE = "#E4E7EB"
HOVER = "#F3F4F6"
ERR = "#B3261E"
OKC = "#1E7E46"
MONO = "Consolas"
SANS = "Segoe UI"

# Человекочитаемые статусы прогона (вместо finished/budget_exhausted/…).
STATUS_TEXT = {
    "finished": "Готово",
    "budget_exhausted": "Готово · лимит шагов",
    "llm_error": "LLM не ответил — частичный результат",
    "cancelled": "Остановлено",
}
STATUS_KIND = {
    "finished": "ok",
    "budget_exhausted": "info",
    "llm_error": "err",
    "cancelled": "info",
}
# Цвет точки статуса (вместо цветной плашки): цвет несёт состояние.
_STATUS_COLORS = {
    "wait": MUTED,
    "run": TEXT,
    "ok": OKC,
    "err": ERR,
    "info": MUTED,
}

# Русские подписи полей карточки для дружелюбного итога.
_CARD_FIELD_RU = (
    ("name", "Название"),
    ("type", "Тип"),
    ("country", "Страна"),
    ("address", "Адрес"),
    ("city", "Город"),
    ("phones", "Телефоны"),
    ("email", "E-mail"),
    ("fax", "Факс"),
    ("website", "Сайт"),
    ("head", "Руководитель"),
    ("working_hours", "Часы работы"),
)


def _friendly_action(action: str, args: dict) -> str:
    """Человеческий заголовок шага по имени действия (иначе — имя как есть)."""
    args = args if isinstance(args, dict) else {}
    if action == "web_search":
        return f"Ищу в интернете: {str(args.get('query', ''))[:80]}"
    if action == "fetch_page":
        url = str(args.get("url", ""))
        host = url.split("//")[-1].split("/")[0] if "//" in url else url
        return f"Открываю страницу: {host or url[:60]}"
    if action == "parse_proxy_list":
        return "Читаю список прокси со страницы"
    if action == "check_proxy":
        return f"Проверяю прокси {args.get('ip', '?')}:{args.get('port', '?')}"
    if action == "catalog":
        return f"Ищу в каталоге mid.ru: {args.get('name') or 'представительство'}"
    if action == "collect_pages":
        return "Собираю страницы сайта"
    if action == "extract_structured":
        return "Достаю данные со страницы (адрес, телефоны, e-mail)"
    if action == "build_card":
        return "Собираю карточку представительства"
    if action == "captcha":
        return "Нужна капча — жду, пока человек поможет"
    if action == "llm_extract":
        return "LLM разбирает текст страницы"
    if action == "db_query":
        return "Смотрю базу данных"
    if action == "finish":
        return "Готовлю итоговый ответ"
    if action == "(невалидный вызов)":
        return "Неверный формат вызова — пробую иначе"
    return action or "—"


def _human_answer(answer: object) -> str:
    """Ответ агента словами: карточка — полками, режим 1 — шагами."""
    if not isinstance(answer, dict):
        return str(answer or "")
    lines: list[str] = []
    for key, ru in _CARD_FIELD_RU:
        if key in answer:
            v = answer[key]
            if isinstance(v, list):
                v = ", ".join(map(str, v))
            lines.append(f"{ru}: {v or '—'}")
    missing = answer.get("missing")
    if missing:
        lines.append("Не удалось собрать: " + ", ".join(map(str, missing)))
    steps = answer.get("completed_steps")
    if isinstance(steps, list):
        bad = sum(1 for s in steps
                  if isinstance(s, dict)
                  and str(s.get("observation", "")).startswith("ошибка"))
        lines.append(
            f"Шагов выполнено: {len(steps)} (проблемных: {bad} — агент обошёл)")
    for key, ru in (("goal", "Задача"), ("note", "Заметка")):
        if answer.get(key):
            lines.append(f"{ru}: {answer[key]}")
    shown = {k for k, _ in _CARD_FIELD_RU} | {
        "missing", "completed_steps", "goal", "note"}
    for k, v in answer.items():
        if k in shown:
            continue
        if isinstance(v, (str, int, float, bool)) and not isinstance(v, bool) \
                and str(v).strip():
            lines.append(f"{k}: {v}")
        elif isinstance(v, bool):
            lines.append(f"{k}: {'да' if v else 'нет'}")
        elif isinstance(v, (list, dict)):
            lines.append(f"{k}: <см. JSON>")
    return "\n".join(lines) or "(пустой ответ)"


class MainWindow(QWidget):
    """Одно окно: наблюдение за живым прогоном агента (ФТ-5.3)."""

    def __init__(self, db, limits: dict) -> None:
        super().__init__()
        self._db = db
        self._limits = limits
        self._worker: AgentWorker | None = None
        self._start_ts: float | None = None
        self._errors = 0
        self._last_budgets: dict = {}
        self._thinking_lbl: QLabel | None = None
        # «Прилипание» к последнему шагу (см. _scroll_follow).
        self._stick = True
        # Панели «Активный прокси» / «Модель» (2026-12-07).
        self._active_proxy: tuple[str, int] | None = None
        self._proxy_check_worker: ProxyCheckWorker | None = None
        self._proxy_auto = False  # проверка по таймеру (автопереключение)
        self._model_check_worker: ModelCheckWorker | None = None
        self._env_path = os.path.join(
            str(Path(__file__).resolve().parents[2]), ".env")

        self.setWindowTitle("Агент для сбора данных — наблюдение")
        self.resize(1200, 780)
        self.setStyleSheet(
            f"QWidget {{ background: {BG}; color: {TEXT}; "
            f"font-family: '{SANS}'; font-size: 10pt; }} "
            # тонкие монохромные скроллбары (без стрелок)
            f"QScrollBar:vertical {{ background: transparent; width: 10px; "
            f"margin: 0; }} "
            f"QScrollBar::handle:vertical {{ background: {LINE}; "
            f"border-radius: 5px; min-height: 30px; }} "
            f"QScrollBar::add-line:vertical, "
            f"QScrollBar::sub-line:vertical {{ height: 0; }} "
            f"QScrollBar::add-page:vertical, "
            f"QScrollBar::sub-page:vertical {{ background: transparent; }} "
            # поля ввода: плоские, 1px линия, фокус — тёмная линия
            f"QLineEdit {{ border: 1px solid {LINE}; border-radius: 4px; "
            f"padding: 5px 8px; background: white; }} "
            f"QLineEdit:focus {{ border: 1px solid {TEXT}; }} "
            # блоки кода/JSON: плоские, 1px линия
            f"QPlainTextEdit {{ border: 1px solid {LINE}; border-radius: 4px; "
            f"background: white; padding: 6px 8px; }}")

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(10)
        root.addWidget(self._top_bar())
        root.addWidget(self._mode_bar())
        root.addWidget(self._center(), 1)
        root.addWidget(self._result_frame())

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(500)

        self._set_status("wait", "ожидание запуска")
        self._refresh_proxy_panel()
        # Автопроверка активного прокси: мёртв → переключение (решение
        # 2026-12-07). Проверка — в ProxyCheckWorker, GUI не блокируется.
        self._proxy_timer = QTimer(self)
        self._proxy_timer.timeout.connect(self._proxy_tick)
        self._proxy_timer.start(60_000)

    # ---------- верх: заголовок + статус-плашка ----------

    def _top_bar(self) -> QWidget:
        bar = QWidget()
        h = QHBoxLayout(bar)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(12)

        titles = QWidget()
        tv = QVBoxLayout(titles)
        tv.setContentsMargins(0, 0, 0, 0)
        tv.setSpacing(0)
        t1 = QLabel("Агент для сбора данных")
        t1.setFont(QFont(SANS, 13, QFont.Weight.Bold))
        t1.setStyleSheet(f"color: {PRIMARY}; background: transparent;")
        t2 = QLabel("наблюдение за работой агента в реальном времени")
        t2.setFont(QFont(SANS, 9))
        t2.setStyleSheet(f"color: {MUTED}; background: transparent;")
        tv.addWidget(t1)
        tv.addWidget(t2)

        # Статус = точка (цвет несёт состояние) + текст, без плашки.
        status = QWidget()
        sh = QHBoxLayout(status)
        sh.setContentsMargins(0, 0, 0, 0)
        sh.setSpacing(8)
        self._status_dot = QFrame()
        self._status_dot.setFixedSize(8, 8)
        self._status_lbl = QLabel("ожидание запуска")
        self._status_lbl.setStyleSheet("background: transparent;")
        sh.addWidget(self._status_dot)
        sh.addWidget(self._status_lbl)

        h.addWidget(titles)
        h.addStretch(1)
        h.addWidget(status)
        return bar

    # ---------- режимы-карточки + кнопки ----------

    def _mode_card(self, title: str, desc: str) -> tuple[QFrame, QRadioButton]:
        card = QFrame()
        v = QVBoxLayout(card)
        v.setContentsMargins(12, 10, 12, 10)
        v.setSpacing(4)

        rb = QRadioButton(title)
        rb.setFont(QFont(SANS, 11, QFont.Weight.Bold))
        rb.setStyleSheet("QRadioButton { background: transparent; }")
        d = QLabel(desc)
        d.setWordWrap(True)
        d.setFont(QFont(SANS, 9))
        d.setStyleSheet(f"color: {MUTED}; background: transparent;")

        v.addWidget(rb)
        v.addWidget(d)
        # Подсветка выбранной карточки рисует общий _paint_card из
        # _mode_bar (сигналы обоих радио подключаются туда).
        self._paint_card(card, rb.isChecked())
        return card, rb

    def _paint_card(self, card: QFrame, selected: bool) -> None:
        # Выбранная карточка — 1px линия цвета текста (без «тёплого»
        # акцента); невыбранная — светлая 1px линия.
        border = TEXT if selected else LINE
        card.setStyleSheet(
            f"QFrame {{ background: {CARD}; border: 1px solid {border}; "
            f"border-radius: 4px; }} "
            f"QRadioButton, QLabel {{ background: transparent; }}")

    def _mode_bar(self) -> QWidget:
        bar = QWidget()
        h = QHBoxLayout(bar)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(10)

        self._card_proxies, self._rb_proxies = self._mode_card(
            "Найти прокси",
            "Агент найдёт сайты со списками прокси и проверит, "
            "какие из них живые")
        self._rb_proxies.setChecked(True)

        self._card_card = QFrame()
        cv = QVBoxLayout(self._card_card)
        cv.setContentsMargins(12, 10, 12, 10)
        cv.setSpacing(4)
        self._rb_card = QRadioButton("Данные представительства")
        self._rb_card.setFont(QFont(SANS, 11, QFont.Weight.Bold))
        self._rb_card.setStyleSheet("QRadioButton { background: transparent; }")
        cd = QLabel("Агент соберёт карточку (адрес, телефоны, e-mail, сайт) "
                    "с сайта представительства — он источник истины")
        cd.setWordWrap(True)
        cd.setFont(QFont(SANS, 9))
        cd.setStyleSheet(f"color: {MUTED}; background: transparent;")
        self._name_edit = QLineEdit()
        self._name_edit.setPlaceholderText(
            "напр. «Посольство РФ в Австрии»")
        self._name_edit.setEnabled(False)
        cv.addWidget(self._rb_card)
        cv.addWidget(cd)
        cv.addWidget(self._name_edit)

        def paint(_c: bool) -> None:
            self._paint_card(self._card_proxies, self._rb_proxies.isChecked())
            self._paint_card(self._card_card, self._rb_card.isChecked())
            self._name_edit.setEnabled(self._rb_card.isChecked())

        self._rb_card.toggled.connect(paint)
        self._rb_proxies.toggled.connect(paint)
        self._paint_card(self._card_proxies, True)
        self._paint_card(self._card_card, False)

        self._btn_stop = QPushButton("Остановить")
        self._btn_stop.setFixedSize(110, 36)
        self._btn_stop.setFont(QFont(SANS, 10, QFont.Weight.DemiBold))
        self._btn_stop.setEnabled(False)
        self._btn_stop.setStyleSheet(
            f"QPushButton {{ border: 1px solid {LINE}; background: white; "
            f"color: {TEXT}; border-radius: 4px; }} "
            f"QPushButton:hover {{ background: {HOVER}; }} "
            f"QPushButton:disabled {{ color: {MUTED}; }}")
        self._btn_stop.clicked.connect(self._stop)

        self._btn_start = QPushButton("Запустить")
        self._btn_start.setFixedSize(140, 36)
        self._btn_start.setFont(QFont(SANS, 10, QFont.Weight.DemiBold))
        self._btn_start.setStyleSheet(
            f"QPushButton {{ background: {PRIMARY}; color: white; "
            f"border: none; border-radius: 4px; }} "
            f"QPushButton:disabled {{ background: {LINE}; }}")
        self._btn_start.clicked.connect(self.start)

        h.addWidget(self._card_proxies, 1)
        h.addWidget(self._card_card, 1)
        h.addWidget(self._btn_stop)
        h.addWidget(self._btn_start)
        return bar

    # ---------- центр: таймлайн + состояние ----------

    def _center(self) -> QSplitter:
        split = QSplitter()
        split.addWidget(self._chronology())
        # Правая колонка: «Состояние» + «Активный прокси» + «Модель».
        # В скролл-области: на низких окнах колонка не «съедает»
        # таймлайн, панели прокручиваются.
        right = QScrollArea()
        right.setWidgetResizable(True)
        right.setFrameShape(QFrame.Shape.NoFrame)
        inner = QWidget()
        iv = QVBoxLayout(inner)
        iv.setContentsMargins(0, 0, 0, 0)
        iv.setSpacing(10)
        iv.addWidget(self._state_panel())
        iv.addWidget(self._proxy_panel())
        iv.addWidget(self._model_panel())
        iv.addStretch(1)
        right.setWidget(inner)
        right.setFixedWidth(310)
        split.addWidget(right)
        split.setSizes([880, 310])
        return split

    def _chronology(self) -> QScrollArea:
        self._chrono_container = QWidget()
        self._chrono_layout = QVBoxLayout(self._chrono_container)
        self._chrono_layout.setContentsMargins(4, 4, 4, 4)
        self._chrono_layout.setSpacing(8)
        self._chrono_layout.addStretch(1)  # шаги вставляют перед ним

        title = QLabel("Что делает агент")
        title.setStyleSheet(
            f"color: {MUTED}; font-size: 9pt; font-weight: 600;")
        self._chrono_layout.insertWidget(0, title)

        area = QScrollArea()
        area.setWidget(self._chrono_container)
        area.setWidgetResizable(True)
        area.setFrameShape(QFrame.Shape.NoFrame)
        # «Прилипание» к последнему шагу: скролл доезжает до дна ровно
        # в момент, когда диапазон вырос (высота новых блоков уже
        # пересчитана). setValue(maximum()) сразу после вставки было
        # ненадёжно: геометрия пересчитывается позже, и видело «ныряло»
        # в старое дно — новый блок оказывался за краем окна.
        self._chrono_scroll = area
        area.verticalScrollBar().rangeChanged.connect(self._scroll_follow)
        area.verticalScrollBar().valueChanged.connect(self._on_scroll_value)
        return area

    def _label_row(self, text: str, *, muted: bool = False,
                   mono: bool = False) -> QLabel:
        lbl = QLabel(text)
        lbl.setWordWrap(True)
        lbl.setFont(QFont(MONO if mono else SANS, 9 if not mono else 8))
        if muted:
            lbl.setStyleSheet(f"color: {MUTED}; background: transparent;")
        else:
            lbl.setStyleSheet("background: transparent;")
        lbl.setSizePolicy(QSizePolicy.Policy.Expanding,
                          QSizePolicy.Policy.Minimum)
        return lbl

    def _make_toggle(self, text: str, target: QWidget) -> QPushButton:
        """Плоская кнопка «▸ текст»/«▾ текст», скрывающая/показывающая
        целевой виджет (детали шага, тех. детали, JSON ответа)."""
        btn = QPushButton(f"▸ {text}")
        btn.setFlat(True)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setStyleSheet(
            f"QPushButton {{ color: {MUTED}; background: transparent; "
            f"border: none; padding: 2px 4px; font-size: 9pt; }} "
            f"QPushButton:hover {{ color: {PRIMARY}; }}")

        def toggle() -> None:
            target.setVisible(not target.isVisible())
            btn.setText(f"{'▾' if target.isVisible() else '▸'} {text}")

        btn.clicked.connect(toggle)
        target.hide()
        return btn

    def _remove_thinking(self) -> None:
        if self._thinking_lbl is not None:
            self._chrono_layout.removeWidget(self._thinking_lbl)
            self._thinking_lbl.setParent(None)
            self._thinking_lbl = None

    def _add_step(self, step: dict, is_error: bool) -> None:
        self._remove_thinking()
        action = str(step.get("action", ""))
        try:
            args = step.get("action_input") or {}
        except AttributeError:
            args = {}
        title_text = _friendly_action(action, args)

        # Номер — моноширинный, серый, без цветного кружка; ошибка —
        # красная отметка «!» справа (успех — «✓», но приглушённый).
        num = QLabel(f"{step['index'] + 1:02d}")
        num.setFixedWidth(26)
        num.setFont(QFont(MONO, 9))
        num.setStyleSheet(f"color: {MUTED}; background: transparent;")
        title = QLabel(title_text)
        title.setFont(QFont(SANS, 10))
        title.setWordWrap(True)
        title.setStyleSheet("background: transparent;")
        mark = QLabel("!" if is_error else "✓")
        mark.setFont(QFont(SANS, 10, QFont.Weight.Bold))
        mark.setStyleSheet(
            f"color: {ERR if is_error else MUTED}; "
            "background: transparent;")

        head = QWidget()
        hh = QHBoxLayout(head)
        hh.setContentsMargins(0, 0, 0, 0)
        hh.setSpacing(8)
        hh.addWidget(num)
        hh.addWidget(title, 1)
        hh.addWidget(mark)

        # Шаг — плоская строка, разделённая 1px-линией (карточек нет).
        row = QFrame()
        row.setStyleSheet(
            f"QFrame {{ background: transparent; border: none; "
            f"border-bottom: 1px solid {LINE}; }} "
            "QLabel { background: transparent; }")
        v = QVBoxLayout(row)
        v.setContentsMargins(0, 10, 0, 10)
        v.setSpacing(4)
        v.addWidget(head)

        if is_error:
            hint = QLabel("не вышло — агент пробует иначе")
            hint.setFont(QFont(SANS, 9))
            hint.setStyleSheet(
                f"color: {ERR}; background: transparent;")
            v.addWidget(hint)

        thought = (step.get("thought") or "").strip()
        if thought:
            th = QLabel(f"Агент думает: «{thought}»")
            th.setFont(QFont(SANS, 9))
            th.setWordWrap(True)
            th.setStyleSheet(
                f"color: {MUTED}; background: transparent; font-style: italic;")
            v.addWidget(th)

        # Сырые аргументы/результат — свёрнуты: на виду только «детали».
        det = QWidget()
        dv = QVBoxLayout(det)
        dv.setContentsMargins(34, 0, 0, 0)  # 26 (номер) + 8 (зазор)
        dv.setSpacing(2)
        try:
            action_json = json.dumps(args, ensure_ascii=False)
        except (TypeError, ValueError):
            action_json = str(args)
        dv.addWidget(self._label_row(f"действие: {action_json[:400]}",
                                     muted=True, mono=True))
        dv.addWidget(self._label_row(
            f"результат: {str(step.get('observation', ''))[:800]}",
            muted=True, mono=True))
        v.addWidget(self._make_toggle("детали", det))

        self._chrono_layout.insertWidget(
            self._chrono_layout.count() - 1, row)
        # Скролл подтянет _scroll_follow, когда диапазон вырастет.

    def _scroll_follow(self, _min: int, maxv: int) -> None:
        """Таймлайн вырос (новый шаг / ресайз окна): если пользователь
        смотрит на дно — прилепить вид к последнему блоку (как в чате)."""
        if self._stick:
            self._chrono_scroll.verticalScrollBar().setValue(maxv)

    def _on_scroll_value(self, v: int) -> None:
        """Пользователь прокрутил вверх, читать старые шаги, — перестаём
        «дёргать» вид вниз; вернулся на дно — возобновляем слежение."""
        sb = self._chrono_scroll.verticalScrollBar()
        self._stick = v >= sb.maximum() - 2

    # ---------- панель «Состояние» ----------

    def _kv(self, key: str, value: str) -> tuple[QLabel, QLabel]:
        k = QLabel(key)
        k.setFont(QFont(SANS, 9))
        k.setStyleSheet(f"color: {MUTED}; background: transparent;")
        v = QLabel(value)
        v.setFont(QFont(MONO, 9))
        v.setStyleSheet("background: transparent;")
        v.setAlignment(Qt.AlignmentFlag.AlignRight |
                       Qt.AlignmentFlag.AlignVCenter)
        return k, v

    def _pair(self, key: QLabel, value: QLabel) -> QWidget:
        w = QWidget()
        h = QHBoxLayout(w)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(8)
        h.addWidget(key)
        h.addStretch(1)
        h.addWidget(value)
        return w

    def _bar(self) -> QProgressBar:
        b = QProgressBar()
        b.setRange(0, 100)
        b.setValue(0)
        b.setFixedHeight(3)
        b.setStyleSheet(
            f"QProgressBar {{ border: none; border-radius: 0px; "
            f"background: {LINE}; }} "
            f"QProgressBar::chunk {{ border-radius: 0px; "
            f"background: {PRIMARY}; }}")
        return b

    def _side_panel(self, title: str) -> QFrame:
        """Правая секция: заголовок 9pt серым + 1px-линия ниже, фон
        прозрачный (карточек нет)."""
        panel = QFrame()
        panel.setStyleSheet(
            "QFrame { background: transparent; } "
            "QLabel { background: transparent; }")
        v = QVBoxLayout(panel)
        v.setContentsMargins(0, 4, 0, 12)
        v.setSpacing(8)
        cap = QLabel(title)
        cap.setFont(QFont(SANS, 9, QFont.Weight.DemiBold))
        cap.setStyleSheet(f"color: {MUTED};")
        v.addWidget(cap)
        hair = QFrame()
        hair.setFrameShape(QFrame.Shape.HLine)
        hair.setFixedHeight(1)
        hair.setStyleSheet(f"color: {LINE}; background: {LINE};")
        v.addWidget(hair)
        return panel

    def _state_panel(self) -> QFrame:
        panel = self._side_panel("Состояние")
        v = panel.layout()

        k, self._steps_lbl = self._kv("шаг", "0 из 25")
        v.addWidget(self._pair(k, self._steps_lbl))
        self._steps_bar = self._bar()
        v.addWidget(self._steps_bar)

        k, self._time_lbl = self._kv("время", "0:00")
        v.addWidget(self._pair(k, self._time_lbl))
        k, self._errors_lbl = self._kv("проблемные шаги", "нет")
        v.addWidget(self._pair(k, self._errors_lbl))
        hint = QLabel("ошибки шагов не останавливают прогон — агент "
                      "пробует иначе")
        hint.setWordWrap(True)
        hint.setFont(QFont(SANS, 8))
        hint.setStyleSheet(f"color: {MUTED}; background: transparent;")
        v.addWidget(hint)

        hair = QFrame()
        hair.setFrameShape(QFrame.Shape.HLine)
        hair.setStyleSheet(f"color: {LINE};")
        v.addWidget(hair)

        # Технические детали (токены/$/LLM) — для защиты, по умолчанию
        # скрыты; ключ LLM никогда не показывается (БЗ-2).
        self._tech_box = QWidget()
        tv = QVBoxLayout(self._tech_box)
        tv.setContentsMargins(0, 0, 0, 0)
        tv.setSpacing(6)
        k, self._tokens_lbl = self._kv("токены", "0")
        tv.addWidget(self._pair(k, self._tokens_lbl))
        k, self._cost_lbl = self._kv("стоимость", "$0.0000")
        tv.addWidget(self._pair(k, self._cost_lbl))
        self._cost_bar = self._bar()
        tv.addWidget(self._cost_bar)
        llm = os.environ.get("LLM_MODEL", "")
        base = os.environ.get("LLM_BASE_URL", "")
        host = base.split("/v1")[0] if base else "не задан"
        self._llm_lbl = QLabel(f"LLM: {host}\nмодель: {llm or 'не задана'}")
        self._llm_lbl.setFont(QFont(MONO, 9))
        self._llm_lbl.setStyleSheet(
            f"color: {MUTED}; background: transparent;")
        tv.addWidget(self._llm_lbl)
        v.addWidget(self._make_toggle("технические детали", self._tech_box))
        v.addStretch(1)
        return panel

    # ---------- панель «Активный прокси» (2026-12-07) ----------

    #: Живые прокси пула (критерий «Сменить»/автопереключения):
    #: не исчерпан (fail_count < 3) и последняя проверка успешна.
    _LIVE_PROXY_SQL = (
        "SELECT ip, port, anonymous, latency_ms, fail_count, fail_reason, "
        "checked_at FROM proxies WHERE fail_count < 3 AND fail_reason = 'ok' "
        "ORDER BY latency_ms ASC, port ASC"
    )

    def _live_proxies(self) -> list[dict]:
        """Живые прокси из пула (SELECT-only, БЗ-3; НД-2 — окно не падает)."""
        try:
            return self._db.read(self._LIVE_PROXY_SQL)
        except Exception:  # noqa: BLE001 — нет БД/таблиц/сбоя — пусто
            return []

    def _proxy_row(self, ip: str, port: int) -> dict | None:
        try:
            rows = self._db.read(
                "SELECT ip, port, anonymous, latency_ms, fail_count, "
                "fail_reason, checked_at FROM proxies "
                "WHERE ip = ? AND port = ?", (ip, port))
        except Exception:  # noqa: BLE001
            return None
        return rows[0] if rows else None

    @staticmethod
    def _proxy_status_text(row: dict | None) -> str:
        """Статус прокси словами — по строке пула (последняя проверка)."""
        if row is None:
            return "нет в пуле"
        reason = row.get("fail_reason")
        if reason == "ok":
            return "жив · анонимный"
        if reason == "transparent":
            return "жив · прозрачный"
        if reason == "slow":
            return "жив · медленный"
        if reason:
            return f"мёртв ({reason})"
        return "не проверялся"

    def _proxy_panel(self) -> QFrame:
        panel = self._side_panel("Активный прокси")
        v = panel.layout()
        hint = QLabel("Нашёл агент (режим 1). Автопроверка раз в минуту: "
                      "мёртв → смена. Подключение — заглушка: компьютер "
                      "не подключается")
        hint.setWordWrap(True)
        hint.setFont(QFont(SANS, 8))
        hint.setStyleSheet(f"color: {MUTED}; background: transparent;")
        v.addWidget(hint)

        k, self._proxy_addr_lbl = self._kv("прокси", "—")
        v.addWidget(self._pair(k, self._proxy_addr_lbl))
        k, self._proxy_status_lbl = self._kv("статус", "—")
        v.addWidget(self._pair(k, self._proxy_status_lbl))
        k, self._proxy_latency_lbl = self._kv("задержка", "—")
        v.addWidget(self._pair(k, self._proxy_latency_lbl))
        k, self._proxy_anon_lbl = self._kv("анонимность", "—")
        v.addWidget(self._pair(k, self._proxy_anon_lbl))
        k, self._proxy_checked_lbl = self._kv("проверен", "—")
        v.addWidget(self._pair(k, self._proxy_checked_lbl))

        btns = QWidget()
        bh = QHBoxLayout(btns)
        bh.setContentsMargins(0, 0, 0, 0)
        bh.setSpacing(6)
        self._btn_proxy_check = QPushButton("Проверить")
        self._btn_proxy_switch = QPushButton("Сменить")
        self._btn_proxy_connect = QPushButton("Подключить (заглушка)")
        for b in (self._btn_proxy_check, self._btn_proxy_switch,
                  self._btn_proxy_connect):
            b.setStyleSheet(
                f"QPushButton {{ border: 1px solid {LINE}; background: white; "
                f"border-radius: 4px; padding: 5px 0; color: {TEXT}; "
                f"font-size: 9pt; }} "
                f"QPushButton:hover {{ background: {HOVER}; }}")
        self._btn_proxy_check.clicked.connect(self._on_proxy_check)
        self._btn_proxy_switch.clicked.connect(self._on_proxy_switch)
        self._btn_proxy_connect.clicked.connect(self._on_proxy_connect)
        bh.addWidget(self._btn_proxy_check)
        bh.addWidget(self._btn_proxy_switch)
        bh.addWidget(self._btn_proxy_connect)
        v.addWidget(btns)

        # Команды «подключения» (заглушка) — свёрнутый блок.
        self._proxy_cmd_btn = QPushButton("▸ команды подключения (заглушка)")
        self._proxy_cmd_btn.setFlat(True)
        self._proxy_cmd_btn.setStyleSheet(
            f"QPushButton {{ color: {MUTED}; background: transparent; "
            f"border: none; padding: 2px 4px; font-size: 9pt; }} "
            f"QPushButton:hover {{ color: {PRIMARY}; }}")

        def toggle_cmds() -> None:
            self._proxy_cmd_box.setVisible(not self._proxy_cmd_box.isVisible())
            self._proxy_cmd_btn.setText(
                f"{'▾' if self._proxy_cmd_box.isVisible() else '▸'} "
                "команды подключения (заглушка)")

        self._proxy_cmd_btn.clicked.connect(toggle_cmds)
        self._proxy_cmd_box = QPlainTextEdit()
        self._proxy_cmd_box.setReadOnly(True)
        self._proxy_cmd_box.setFixedHeight(110)
        self._proxy_cmd_box.setFont(QFont(MONO, 8))
        self._proxy_cmd_box.setPlaceholderText(
            "Нажмите «Подключить (заглушка)» — команды появятся здесь; "
            "система компьютера не меняется")
        self._proxy_cmd_box.hide()
        v.addWidget(self._proxy_cmd_btn)
        v.addWidget(self._proxy_cmd_box)

        self._proxy_msg_lbl = QLabel("")
        self._proxy_msg_lbl.setWordWrap(True)
        self._proxy_msg_lbl.setFont(QFont(SANS, 9))
        self._proxy_msg_lbl.setStyleSheet(
            f"color: {MUTED}; background: transparent;")
        v.addWidget(self._proxy_msg_lbl)
        return panel

    def _refresh_proxy_panel(self) -> None:
        """Обновить панель из пула (только SELECT). Если активного нет —
        выбрать самого быстрого живого (самый маленький latency_ms)."""
        if self._active_proxy is None:
            live = self._live_proxies()
            if live:
                self._active_proxy = (str(live[0]["ip"]), int(live[0]["port"]))
        if self._active_proxy is None:
            self._proxy_addr_lbl.setText("—")
            self._proxy_status_lbl.setText("живых прокси в пуле нет")
            self._proxy_latency_lbl.setText("—")
            self._proxy_anon_lbl.setText("—")
            self._proxy_checked_lbl.setText("—")
            return
        ip, port = self._active_proxy
        row = self._proxy_row(ip, port)
        self._proxy_addr_lbl.setText(f"{ip}:{port}")
        self._proxy_status_lbl.setText(self._proxy_status_text(row))
        if row is None:
            self._proxy_latency_lbl.setText("—")
            self._proxy_anon_lbl.setText("—")
            self._proxy_checked_lbl.setText("—")
            return
        lat = row.get("latency_ms")
        self._proxy_latency_lbl.setText(f"{lat} мс" if lat is not None else "—")
        anon = row.get("anonymous")
        self._proxy_anon_lbl.setText(
            "анонимный" if anon == 1 else "прозрачный" if anon == 0 else "—")
        checked = str(row.get("checked_at") or "")
        # ISO-UTC …T12:34:56.789012+00:00 → видимое «12:34:56»
        self._proxy_checked_lbl.setText(
            checked[11:19] if len(checked) >= 19 else (checked or "—"))

    def _on_proxy_check(self) -> None:
        """Кнопка «Проверить»: check_proxy в ProxyCheckWorker (сеть —
        не в GUI-потоке); результат пишет в пул сам инструмент (БЗ-3)."""
        if self._active_proxy is None:
            self._proxy_msg_lbl.setText(
                "Нет активного прокси — сначала «Найти прокси»")
            return
        if self._proxy_check_worker is not None and \
                self._proxy_check_worker.isRunning():
            return
        ip, port = self._active_proxy
        self._proxy_msg_lbl.setText(f"Проверяю {ip}:{port}…")
        self._btn_proxy_check.setEnabled(False)
        self._proxy_check_worker = ProxyCheckWorker(ip, port)
        self._proxy_check_worker.check_done.connect(self._on_proxy_checked)
        self._proxy_check_worker.check_failed.connect(self._on_proxy_failed)
        self._proxy_check_worker.start()

    def _on_proxy_checked(self, res: dict) -> None:
        self._btn_proxy_check.setEnabled(True)
        self._proxy_check_worker = None
        self._refresh_proxy_panel()
        ip, port = self._active_proxy or ("?", 0)
        if res.get("live") is None:
            # egress_dead: проблема в нашей сети, не в прокси (WHY #20) —
            # вердикта нет, переключаться не на чем.
            self._proxy_msg_lbl.setText(
                f"{ip}:{port}: не проверено (egress_dead — проблема в "
                "нашей сети, не в прокси)")
        elif res.get("ok"):
            self._proxy_msg_lbl.setText(
                f"{ip}:{port}: жив, {res.get('latency_ms')} мс, анонимный")
        else:
            self._proxy_msg_lbl.setText(
                f"{ip}:{port}: мёртв ({res.get('fail_reason', '?')})")
        if self._proxy_auto:
            self._proxy_auto = False
            self._proxy_maybe_switch(res)

    def _on_proxy_failed(self, msg: str) -> None:
        self._btn_proxy_check.setEnabled(True)
        self._proxy_check_worker = None
        self._proxy_msg_lbl.setText(f"Проверка не удалась: {msg}")

    def _on_proxy_switch(self) -> None:
        """Кнопка «Сменить»: следующий живой из пула (по задержке),
        минуя текущего."""
        live = self._live_proxies()
        if not live:
            self._proxy_msg_lbl.setText("Живых прокси в пуле нет")
            return
        if self._active_proxy is not None:
            live = [p for p in live
                    if (str(p["ip"]), int(p["port"])) != self._active_proxy]
            if not live:
                self._proxy_msg_lbl.setText(
                    "Других живых прокси в пуле нет")
                return
        ip, port = str(live[0]["ip"]), int(live[0]["port"])
        self._active_proxy = (ip, port)
        self._refresh_proxy_panel()
        self._proxy_msg_lbl.setText(f"Переключено на {ip}:{port}")

    def _on_proxy_connect(self) -> None:
        """Кнопка «Подключить (заглушка)»: ConnectProxyTool — команды для
        ручного выполнения; системные настройки НЕ изменяются."""
        if self._active_proxy is None:
            self._proxy_msg_lbl.setText("Нет активного прокси")
            return
        ip, port = self._active_proxy
        try:
            out = ConnectProxyTool().run({"ip": ip, "port": port})
        except ToolError as e:
            self._proxy_msg_lbl.setText(str(e))
            return
        c = out["commands"]
        self._proxy_cmd_box.setPlainText(
            "Браузер (WinINET):\n" + c["browser_wininet"] + "\n\n"
            "Консоль (winhttp):\n" + c["console_winhttp"] + "\n\n"
            "Отключить браузер:\n" + c["reset_browser"] + "\n\n"
            "Отключить консоль:\n" + c["reset_console"])
        self._proxy_cmd_box.setVisible(True)
        self._proxy_cmd_btn.setText("▾ команды подключения (заглушка)")
        self._proxy_msg_lbl.setText(
            "Заглушка: компьютер не подключался — выполните команду вручную")

    def _proxy_tick(self) -> None:
        """QTimer ~60 с: автопроверка активного прокси; мёртв →
        автопереключение на следующий живой + уведомление."""
        if self._active_proxy is None:
            self._refresh_proxy_panel()  # пул мог наполниться (режим 1)
            return
        if self._proxy_check_worker is not None and \
                self._proxy_check_worker.isRunning():
            return  # предыдущая проверка ещё идёт
        self._proxy_auto = True
        self._on_proxy_check()

    def _proxy_maybe_switch(self, res: dict) -> None:
        """Автопереключение (после проверки по таймеру): мёртв и это НЕ
        egress_dead → следующий живой из пула."""
        ip, port = self._active_proxy or ("?", 0)
        if res.get("live") is None or res.get("ok"):
            return  # egress (не вердикт) / жив — не переключаемся
        live = [p for p in self._live_proxies()
                if (str(p["ip"]), int(p["port"])) != (ip, port)]
        reason = res.get("fail_reason", "?")
        if not live:
            self._proxy_msg_lbl.setText(
                f"⚠ {ip}:{port} мёртв ({reason}) — других живых прокси "
                "в пуле нет")
            return
        nip, nport = str(live[0]["ip"]), int(live[0]["port"])
        self._active_proxy = (nip, nport)
        self._refresh_proxy_panel()
        self._proxy_msg_lbl.setText(
            f"⚠ {ip}:{port} мёртв ({reason}) → переключено на "
            f"{nip}:{nport} (подключение — заглушка)")

    # ---------- панель «Модель» (2026-12-07) ----------

    def _model_panel(self) -> QFrame:
        panel = self._side_panel("Модель (LLM)")
        v = panel.layout()
        hint = QLabel("Любой OpenAI-совместимый сервер: локальный vLLM, "
                      "OpenAI, DeepSeek, Ollama, OpenRouter. Новые "
                      "настройки — со следующего прогона")
        hint.setWordWrap(True)
        hint.setFont(QFont(SANS, 8))
        hint.setStyleSheet(f"color: {MUTED}; background: transparent;")
        v.addWidget(hint)

        def field(label_text: str, edit: QLineEdit) -> None:
            l = QLabel(label_text)
            l.setStyleSheet(f"color: {MUTED}; background: transparent;")
            v.addWidget(l)
            v.addWidget(edit)

        self._model_url_edit = QLineEdit(os.environ.get("LLM_BASE_URL", ""))
        self._model_url_edit.setPlaceholderText(
            "напр. http://192.168.30.239:8010/v1")
        field("Base URL", self._model_url_edit)
        self._model_name_edit = QLineEdit(os.environ.get("LLM_MODEL", ""))
        self._model_name_edit.setPlaceholderText(
            "напр. Qwen/Qwen3.8-27B-FP8")
        field("Модель", self._model_name_edit)
        self._model_key_edit = QLineEdit()
        self._model_key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self._model_key_edit.setPlaceholderText(
            "API-ключ (скрывается; пусто — оставить текущий)")
        field("API-ключ", self._model_key_edit)

        btns = QWidget()
        bh = QHBoxLayout(btns)
        bh.setContentsMargins(0, 0, 0, 0)
        bh.setSpacing(6)
        self._btn_model_check = QPushButton("Проверить")
        self._btn_model_save = QPushButton("Сохранить")
        for b in (self._btn_model_check, self._btn_model_save):
            b.setStyleSheet(
                f"QPushButton {{ border: 1px solid {LINE}; background: white; "
                f"border-radius: 4px; padding: 5px 0; color: {TEXT}; "
                f"font-size: 9pt; }} "
                f"QPushButton:hover {{ background: {HOVER}; }}")
        self._btn_model_check.clicked.connect(self._on_model_check)
        self._btn_model_save.clicked.connect(self._on_model_save)
        bh.addWidget(self._btn_model_check)
        bh.addWidget(self._btn_model_save)
        v.addWidget(btns)

        self._model_msg_lbl = QLabel("")
        self._model_msg_lbl.setWordWrap(True)
        self._model_msg_lbl.setFont(QFont(SANS, 9))
        self._model_msg_lbl.setStyleSheet(
            f"color: {MUTED}; background: transparent;")
        v.addWidget(self._model_msg_lbl)
        return panel

    def _on_model_check(self) -> None:
        """Кнопка «Проверить»: GET /models в потоке (ModelCheckWorker) —
        «сервер жив, ключ принят, вот список моделей». Пустое поле
        ключа = текущий LLM_API_KEY из окружения."""
        base = self._model_url_edit.text().strip()
        key = self._model_key_edit.text().strip() \
            or os.environ.get("LLM_API_KEY", "")
        if not base:
            self._model_msg_lbl.setText("Укажите Base URL")
            self._model_msg_lbl.setStyleSheet(
                f"color: {ERR}; background: transparent;")
            return
        if self._model_check_worker is not None and \
                self._model_check_worker.isRunning():
            return
        self._model_msg_lbl.setText("Проверяю сервер…")
        self._model_msg_lbl.setStyleSheet(
            f"color: {MUTED}; background: transparent;")
        self._btn_model_check.setEnabled(False)
        self._model_check_worker = ModelCheckWorker(base, key)
        self._model_check_worker.check_done.connect(self._on_model_checked)
        self._model_check_worker.check_failed.connect(self._on_model_failed)
        self._model_check_worker.start()

    def _on_model_checked(self, res: dict) -> None:
        self._btn_model_check.setEnabled(True)
        self._model_check_worker = None
        # БЗ-2: message из check_llm_server сам не несёт ключ
        self._model_msg_lbl.setText(res.get("message", ""))
        self._model_msg_lbl.setStyleSheet(
            f"color: {OKC if res.get('ok') else ERR}; "
            "background: transparent;")

    def _on_model_failed(self, msg: str) -> None:
        self._btn_model_check.setEnabled(True)
        self._model_check_worker = None
        self._model_msg_lbl.setText(f"Проверка не удалась: {msg}")
        self._model_msg_lbl.setStyleSheet(
            f"color: {ERR}; background: transparent;")

    def _on_model_save(self) -> None:
        """Кнопка «Сохранить»: ТОЛЬКО строки LLM_* в .env (save_llm_env).
        БЗ-2: после сохранения поле ключа очищается — секрет не
        остаётся в виджете; в результатах и сообщениях ключа нет."""
        base = self._model_url_edit.text().strip()
        model = self._model_name_edit.text().strip()
        key = self._model_key_edit.text().strip()
        if not base or not model:
            self._model_msg_lbl.setText("Заполните Base URL и модель")
            self._model_msg_lbl.setStyleSheet(
                f"color: {ERR}; background: transparent;")
            return
        res = save_llm_env(self._env_path, base, model, key)
        self._model_key_edit.clear()
        self._model_msg_lbl.setText(res["note"])
        self._model_msg_lbl.setStyleSheet(
            f"color: {OKC if res['saved'] else ERR}; background: transparent;")
        # Тех-детали: новые настройки применятся со следующего прогона.
        self._llm_lbl.setText(
            f"LLM: {base.split('/v1')[0]}\nмодель: {model}")

    # ---------- нижняя зона: результат ----------

    def _result_frame(self) -> QFrame:
        # Нижняя зона — плоская: отделяет её от таймлайна 1px-линия.
        frame = QFrame()
        frame.setStyleSheet(
            f"QFrame {{ background: transparent; border: none; "
            f"border-top: 1px solid {LINE}; }} "
            "QLabel { background: transparent; }")
        v = QVBoxLayout(frame)
        v.setContentsMargins(0, 12, 0, 0)
        v.setSpacing(6)

        top = QWidget()
        h = QHBoxLayout(top)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(8)
        self._result_status = QLabel("Результат: —")
        self._result_status.setStyleSheet(
            "font-weight: 600; background: transparent;")
        self._json_btn = QPushButton("▸ показать ответ агента (JSON)")
        self._json_btn.setFlat(True)
        self._json_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._json_btn.setStyleSheet(
            f"QPushButton {{ color: {MUTED}; background: transparent; "
            f"border: none; font-size: 9pt; }} "
            f"QPushButton:hover {{ color: {PRIMARY}; }}")
        self._btn_report = QPushButton("Открыть HTML-отчёт")
        self._btn_report.setFixedWidth(170)
        self._btn_report.setStyleSheet(
            f"QPushButton {{ border: 1px solid {LINE}; background: white; "
            f"border-radius: 4px; padding: 6px 0; color: {TEXT}; }}"
            f"QPushButton:hover {{ background: {HOVER}; }}")
        self._btn_report.clicked.connect(self.open_report)
        h.addWidget(self._result_status)
        h.addStretch(1)
        h.addWidget(self._json_btn)
        h.addWidget(self._btn_report)

        self._result_human = QLabel(
            "Ответ агента появится здесь после завершения прогона")
        self._result_human.setWordWrap(True)
        self._result_human.setFont(QFont(SANS, 10))
        self._result_human.setStyleSheet(
            f"color: {MUTED}; background: transparent;")
        self._result_human.setMinimumHeight(36)

        self._result_edit = QPlainTextEdit()
        self._result_edit.setReadOnly(True)
        self._result_edit.setFixedHeight(120)
        self._result_edit.setFont(QFont(MONO, 9))
        self._result_edit.setPlaceholderText(
            "Сырой JSON ответа агента")

        def toggle_json() -> None:
            self._result_edit.setVisible(not self._result_edit.isVisible())
            self._json_btn.setText(
                "▾ скрыть ответ агента (JSON)"
                if self._result_edit.isVisible()
                else "▸ показать ответ агента (JSON)")

        self._json_btn.clicked.connect(toggle_json)
        self._result_edit.hide()

        v.addWidget(top)
        v.addWidget(self._result_human)
        v.addWidget(self._result_edit)
        return frame

    # ---------- управление прогоном ----------

    def start(self) -> None:
        if self._worker is not None and self._worker.isRunning():
            return
        name = self._name_edit.text().strip()
        mode = "proxies" if self._rb_proxies.isChecked() else "card"
        if mode == "card" and not name:
            self._set_status("err", "введите название представительства")
            return
        self._reset_run()
        self._worker = AgentWorker(self._db, mode, office_name=name)
        self._worker.step_ready.connect(self._on_step)
        self._worker.run_done.connect(self._on_done)
        self._worker.run_failed.connect(self._on_failed)
        self._worker.finished.connect(self._set_running_ui)
        self._worker.start()

    def _reset_run(self) -> None:
        self._errors = 0
        self._start_ts = time.monotonic()
        self._last_budgets = {}
        # Очистка таймлайна: вытаскиваем всё (кроме заголовка),
        # затем возвращаем заголовок и растяжку-«якорь» в конец.
        title = self._chrono_title()
        for _ in range(self._chrono_layout.count()):
            item = self._chrono_layout.takeAt(0)
            w = item.widget()
            if w is not None and w is not title:
                w.setParent(None)
        self._chrono_layout.addWidget(title)
        # Плейсхолдер: пока первый шаг не пришёл, пустой таймлайн
        # не должен выглядеть как «ничего не работает» (LLM думает).
        self._thinking_lbl = self._label_row(
            "Агент работает — первый шаг может занять 10–60 секунд "
            "(локальная LLM)…", muted=True)
        self._chrono_layout.addWidget(self._thinking_lbl)
        self._chrono_layout.addStretch(1)
        self._stick = True
        self._chrono_scroll.verticalScrollBar().setValue(0)
        self._errors_lbl.setText("нет")
        self._tokens_lbl.setText("0")
        self._cost_lbl.setText("$0.0000")
        self._steps_lbl.setText(
            f"0 из {self._limits.get('max_steps', 25)}")
        self._steps_bar.setValue(0)
        self._cost_bar.setValue(0)
        self._time_lbl.setText("0:00")
        self._result_edit.setPlainText("")
        self._result_edit.hide()
        self._json_btn.setText("▸ показать ответ агента (JSON)")
        self._result_human.setText(
            "Ответ агента появится здесь после завершения прогона")
        self._result_human.setStyleSheet(
            f"color: {MUTED}; background: transparent; font-size: 10pt;")
        self._set_status("run", "Работает…")
        self._btn_start.setEnabled(False)
        self._btn_stop.setEnabled(True)

    def _chrono_title(self) -> QLabel:
        return self._chrono_layout.itemAt(0).widget()

    def _set_running_ui(self) -> None:
        self._btn_start.setEnabled(True)
        self._btn_stop.setEnabled(False)

    def _stop(self) -> None:
        if self._worker is not None and self._worker.isRunning():
            self._worker.request_stop()
            self._set_status("run", "Останавливаю…")

    # ---------- входящие события от агента ----------

    def _on_step(self, step: dict, budgets: dict) -> None:
        is_error = (str(step.get("observation", "")).startswith("ошибка:")
                    or step.get("action") == "(невалидный вызов)")
        if is_error:
            self._errors += 1
            self._errors_lbl.setText(str(self._errors))
        self._add_step(step, is_error)
        self._last_budgets = budgets
        self._update_health(budgets)
        # Статус-строка (2026-12-07): текущий шаг человеческими словами —
        # «Выполняю: шаг 7/25 — открываю страницу …».
        try:
            args = step.get("action_input") or {}
        except AttributeError:
            args = {}
        action_text = _friendly_action(str(step.get("action", "")), args)
        if len(action_text) > 60:
            action_text = action_text[:57] + "…"
        self._set_status(
            "run",
            f"Выполняю: шаг {int(step.get('index', 0)) + 1}/"
            f"{self._limits.get('max_steps', 25)} — {action_text}")

    def _update_health(self, b: dict) -> None:
        max_steps = self._limits.get("max_steps", 25)
        steps = int(b.get("steps", 0))
        self._steps_lbl.setText(f"{steps} из {max_steps}")
        self._steps_bar.setValue(int(steps * 100 / max_steps))
        self._tokens_lbl.setText(str(int(b.get("tokens", 0))))
        cost = float(b.get("cost_usd", 0.0))
        max_cost = self._limits.get("max_cost_usd", 0.0)
        self._cost_lbl.setText(f"${cost:.4f}")
        if max_cost > 0:
            self._cost_bar.setValue(int(cost * 100 / max_cost))

    def _tick(self) -> None:
        if self._start_ts is None:
            return
        s = int(time.monotonic() - self._start_ts)
        self._time_lbl.setText(f"{s // 60}:{s % 60:02d}")

    def _set_status(self, kind: str, text: str) -> None:
        self._status_lbl.setText(text)
        self._status_dot.setStyleSheet(
            f"background: {_STATUS_COLORS[kind]}; border-radius: 4px;")

    def _on_done(self, result: dict) -> None:
        self._start_ts = None
        self._remove_thinking()
        status = result.get("status", "")
        friendly = STATUS_TEXT.get(status, status)
        self._set_status(STATUS_KIND.get(status, "err"), friendly)
        self._result_status.setText(f"Результат: {friendly}")
        try:
            raw = json.dumps(result.get("answer", {}),
                             ensure_ascii=False, indent=2)
        except (TypeError, ValueError):
            raw = str(result.get("answer", ""))
        self._result_edit.setPlainText(raw)
        self._result_human.setText(_human_answer(result.get("answer")))
        self._result_human.setStyleSheet(
            "background: transparent; font-size: 10pt;")

    def _on_failed(self, msg: str) -> None:
        self._start_ts = None
        self._remove_thinking()
        self._set_status("err", "Не получилось")
        self._result_status.setText("Результат: авария")
        self._result_human.setText(msg)
        self._result_edit.setPlainText(msg)

    # ---------- отчёт ----------

    def open_report(self) -> None:
        """Пересобрать data/report.html и открыть в браузере (только
        SELECT, БЗ-3 — report.py уже читает через Database.read)."""
        project_root = Path(__file__).resolve().parents[2]
        try:
            subprocess.run(
                [sys.executable, "-m", "src.main", "report"],
                cwd=project_root, check=True, timeout=60,
                capture_output=True, text=True,
            )
            os.startfile(project_root / "data" / "report.html")  # type: ignore[attr-defined]
        except Exception as e:  # noqa: BLE001 — окно не падает из-за отчёта
            self._result_status.setText(f"Отчёт: {type(e).__name__}")
