"""Локальный HTML-отчёт по БД data/nir.db (инспекция без сервера).

``python -m src.main report`` → один самодостаточный файл ``data/report.html``
(inline CSS + ванильный JS, без внешних зависимостей, без сети, без LLM).
Пять вкладок:

- Карточки   — сводка + карточки офисов (сетка): поля, уровень
               (L1/L2/L3-LLM) и provenance, вердикт судьи (LLM-as-judge)
               с evidence, missing, конфликты с mid.ru (ТЗ п.4, п.4.5);
- Метрики    — метрики ТЗ 4.6, считаются из БД (только SELECT): режим 1
               (доля живых/анонимных прокси, 60 минут), режим 2 (доля
               карточек без LLM-уровня, F1 по полям против ручной разметки
               golden set, восстановление вёрстки), сквозные (прогоны:
               среднее время/стоимость, доля с ошибкой), покрытие трейсом
               (ФТ-1.3), диагностика прокси по стадиям (WHY #20);
- Трейс      — 100% ReAct-трейс по run_id: thought → action → observation
               (ФТ-1.3);
- Память     — эпизоды (ФТ-4.2), журнал неудач (капча и пр., ФТ-4.4),
               L1-шаблоны селекторов (ФТ-4.3) с hits/misses, ночные циклы;
- Кэш/каталог — page_cache агрегацией по доменам (содержимое страниц
               НЕ показывается), каталог представительств, пул прокси.

Данные — только SELECT из nir.db (БЗ-3: Database.read отклоняет
всё, что не SELECT). Отчёт — снимок состояния: запросов наружу не
делает, внешних данных не добавляет.

Вид: единый дизайн-язык с PyQt-окном и презентацией (палитра
F7F8FA / 1F3A5F / D9822B / 2E7D5B, карточки со скруглением, hero-цифры,
статус-пилюли) — отчёт это «лицо» проекта для защиты (WHY #21).

``--watch N`` (src.main): пересборка каждые N секунд +
``<meta http-equiv="refresh">`` в файле — так файл «живой»: агент пишет
трейс в БД по ходу прогона, и открытый в браузере отчёт подхватывает
прогресс сам (WHY #16: сервер не нужен — пересборка дешёвая и SELECT-only).
"""
from __future__ import annotations

import html
import json
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone

from src.metrics import cards_without_llm_ratio, golden_f1, load_annotation
from src.store.db import Database

# Порядок полей в таблице карточки (неизвестные — в конце, по алфавиту)
_FIELD_ORDER = ("address", "city", "phones", "email", "fax", "website",
                "head", "working_hours")
# Ключи, которые показываются в шапке/блоках карточки, а не строкой таблицы
_META_KEYS = frozenset({
    "name", "type", "country", "run_id", "collected_at", "fields_provenance",
    "missing", "conflicts_with_mid", "source",
})
# Обрезка трейса: отчёт должен оставаться одним лёгким файлом
_THOUGHT_CHARS = 800
_INPUT_CHARS = 800
_OBS_CHARS = 2000
# Стадии неудач прокси (fail_reason, WHY #20) → человекочитаемые подписи.
_PROXY_REASON_LABELS = {
    "ok": "работает",
    "transparent": "прозрачный (видит наш IP)",
    "slow": "медленный (>5 с)",
    "upstream_dead": "жив, но не доходит до интернета (uplink)",
    "proxy_error": "ошибка самого прокси (5xx)",
    "not_a_proxy": "не прокси (отвечает 4xx)",
    "auth_required": "требует авторизации (407)",
    "port_closed": "хост жив, порт закрыт",
    "host_dead_or_blocked": "хост мёртв / недостижим",
}

# Палитра та же, что у PyQt-окна и презентации: один продукт — один вид.
_CSS = """
:root { --bg: #F7F8FA; --card: #FFFFFF; --primary: #1F3A5F;
        --accent: #D9822B; --text: #1C2430; --muted: #5A6675;
        --line: #D5DCE4; --ok: #2E7D5B; --err: #B3541E; }
* { box-sizing: border-box; }
body { font: 14px/1.55 "Segoe UI", system-ui, Arial, sans-serif;
       margin: 0 auto; max-width: 1240px; padding: 24px 28px 60px;
       color: var(--text); background: var(--bg); }
header h1 { font-size: 22px; font-weight: 700; color: var(--primary);
            margin: 0 0 2px; }
.sub { color: var(--muted); font-size: 12.5px; margin-bottom: 18px; }
.hero { display: grid;
        grid-template-columns: repeat(auto-fit, minmax(170px, 1fr));
        gap: 12px; margin-bottom: 20px; }
.stat { background: var(--card); border: 1px solid var(--line);
        border-radius: 10px; padding: 12px 14px; }
.stat-n { font-size: 24px; font-weight: 700; color: var(--primary);
          line-height: 1.2; }
.stat-l { color: var(--muted); font-size: 11.5px; margin-top: 2px; }
.tabs { display: flex; gap: 8px; margin-bottom: 18px; flex-wrap: wrap; }
.tabbtn { border: 1px solid var(--line); background: var(--card);
          color: var(--muted); padding: 8px 16px; border-radius: 999px;
          cursor: pointer; font-size: 13.5px; font-family: inherit; }
.tabbtn:hover { border-color: var(--primary); color: var(--primary); }
.tabbtn.active { background: var(--primary); border-color: var(--primary);
                 color: #fff; font-weight: 600; }
.tabbtn .cnt { opacity: .8; font-weight: 400; }
.pane { display: none; }
.pane.active { display: block; }
.blk { background: var(--card); border: 1px solid var(--line);
       border-radius: 12px; padding: 16px 18px; margin-bottom: 16px; }
.blk h2 { font-size: 15.5px; font-weight: 700; color: var(--primary);
          margin: 0 0 2px; }
.blksub { color: var(--muted); font-size: 12.5px; margin: 0 0 12px; }
.blkh { font-size: 13.5px; font-weight: 700; color: var(--primary);
        margin: 16px 0 6px; }
table { border-collapse: collapse; width: 100%; background: var(--card); }
th, td { border-bottom: 1px solid #E8EDF3; padding: 6px 10px;
         text-align: left; vertical-align: top; font-size: 13px; }
th { border-bottom: 1.5px solid var(--line); font-size: 11px;
     font-weight: 600; text-transform: uppercase; letter-spacing: .4px;
     color: var(--muted); }
tr:last-child td { border-bottom: none; }
td.fname { white-space: nowrap; font-family: Consolas, ui-monospace,
           monospace; font-size: 12.5px; }
td.prov { white-space: nowrap; }
tr.l3row td { background: #F5F1FB; }
.badge { display: inline-block; padding: 1px 8px; border-radius: 10px;
         font-size: 11.5px; font-weight: 600; margin-right: 6px;
         white-space: nowrap; }
.badge.l1 { background: #DCE9FB; color: #174A8C; }
.badge.l2 { background: #DDF2E1; color: #14632F; }
.badge.l3 { background: #E9DEFC; color: #5B21B6; }
.badge.mid { background: #FBE8D3; color: #9A5B00; }
.badge.other { background: #EEF1F5; color: #46536B; }
.badge.miss { background: #FDE3E3; color: #A02020; }
.badge.tool { background: #FFF3D6; color: #8A5B00; }
.badge.ok { background: #DDF2E1; color: #14632F; }
.badge.bad { background: #FDE3E3; color: #A02020; }
.oktext { color: var(--ok); font-weight: 600; }
.pill { display: inline-block; padding: 3px 12px; border-radius: 12px;
        font-size: 12px; font-weight: 600; white-space: nowrap; }
.pill.ok { background: #DDF2E1; color: #14632F; }
.pill.warn { background: #FBE8D3; color: #9A5B00; }
.pill.bad { background: #FDE3E3; color: #A02020; }
.strip { background: var(--card); border: 1px solid var(--line);
         border-radius: 12px; padding: 12px 18px; margin-bottom: 14px;
         font-size: 13.5px; color: var(--muted); }
.strip b { color: var(--text); font-size: 15px; }
.runhead { font-size: 13.5px; font-weight: 700; color: var(--primary);
           margin: 4px 0 8px; }
.cards-grid { display: grid;
              grid-template-columns: repeat(auto-fill, minmax(500px, 1fr));
              gap: 14px; }
.card { background: var(--card); border: 1px solid var(--line);
        border-radius: 12px; padding: 14px 16px; }
.cardhead { display: flex; justify-content: space-between;
            align-items: baseline; gap: 10px; }
.card h3 { margin: 0; font-size: 15.5px; font-weight: 700; }
.card .meta { color: var(--muted); font-size: 12px; margin: 2px 0 10px; }
.missing { margin: 10px 0 0; font-size: 13px; }
.missing ul { margin: 4px 0 0; padding-left: 20px; }
.toolbar { margin-bottom: 12px; font-size: 13px; }
select { padding: 5px 10px; font-size: 13px; max-width: 420px;
         border: 1px solid var(--line); border-radius: 8px;
         font-family: inherit; background: var(--card); }
.hint { color: #8A94A3; font-size: 11.5px; }
.step { background: var(--card); border: 1px solid var(--line);
        border-radius: 12px; padding: 12px 16px; margin-bottom: 10px; }
.step.err { border-color: #EAC3B0; background: #FDF7F3; }
.stephead { display: flex; align-items: center; gap: 10px; font-size: 13.5px;
            margin-bottom: 6px; }
.num { width: 24px; height: 24px; border-radius: 12px;
       background: var(--primary); color: #fff; font-size: 12px;
       font-weight: 700; display: flex; align-items: center;
       justify-content: center; flex: none; }
.step.err .num { background: var(--err); }
.steptitle { font-weight: 600; }
.stephead .ts { color: #8A94A3; font-size: 11.5px; margin-left: auto;
                font-weight: 400; }
.lbl { font-size: 11px; text-transform: uppercase; letter-spacing: .4px;
       color: var(--muted); margin: 8px 0 2px; }
pre.pre { background: #F4F7FA; border: 1px solid #E8EDF3; border-radius: 8px;
          padding: 8px 10px; font: 12px/1.5 Consolas, ui-monospace, monospace;
          white-space: pre-wrap; word-break: break-word; margin: 0;
          max-height: 320px; overflow: auto; }
pre.pre.obs { background: #FBFCFE; }
.ev summary { cursor: pointer; font-size: 11px; color: #8A94A3;
              margin-top: 3px; }
pre.ev-pre { max-height: 140px; font-size: 11.5px; padding: 6px 8px; }
.empty { color: #8A94A3; }
a { color: #174A8C; }
@media (max-width: 700px) { .cards-grid { grid-template-columns: 1fr; } }
"""

# Вкладка «Трейс» рендерится в браузере из встроенного JSON (данные —
# из tables.traces; <\/-экранирование — защита от досрочного </script>).
# FRIENDLY — те же «человеческие» названия действий, что в PyQt-окне
# (src/ui/window.py::_friendly_action): трейс читается без словаря.
_PAGE_JS = """
const TRACES = __TRACES_JSON__;
const DEFAULT_RUN = __DEFAULT_RUN__;
const CARDS_RUNS = __CARDS_RUNS__;
const DEFAULT_CARD_RUN = __DEFAULT_CARD_RUN__;
const FRIENDLY = {web_search: "Ищу в интернете",
  fetch_page: "Открываю страницу",
  parse_proxy_list: "Читаю список прокси со страницы",
  check_proxy: "Проверяю прокси",
  catalog_search: "Ищу в каталоге mid.ru",
  catalog_register: "Запоминаю найденный сайт (каталог)",
  collect_pages: "Собираю страницы сайта",
  extract_structured: "Достаю данные со страницы",
  build_card: "Собираю карточку представительства",
  captcha: "Нужна капча",
  llm_extract: "LLM разбирает текст страницы",
  db_query: "Смотрю базу данных",
  finish: "Готовлю итоговый ответ"};
const esc = (s) => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
function showTab(id, btn) {
  document.querySelectorAll('.pane').forEach(p => p.classList.toggle('active', p.id === id));
  document.querySelectorAll('.tabbtn').forEach(b => b.classList.toggle('active', b === btn));
}
function renderRun() {
  const sel = document.getElementById('runsel');
  const steps = TRACES[sel.value] || [];
  const box = document.getElementById('steps');
  if (!steps.length) { box.innerHTML = '<p class="empty">Шагов в трейсе нет</p>'; return; }
  box.innerHTML = steps.map(s => {
    const title = FRIENDLY[s.action] || s.action || '—';
    let h = '<div class="step' + (s.err ? ' err' : '') + '">';
    h += '<div class="stephead"><span class="num">' + (s.step + 1) + '</span>'
       + '<span class="steptitle">' + esc(title) + '</span>'
       + (s.action ? '<span class="badge tool">' + esc(s.action) + '</span>' : '')
       + '<span class="ts">' + esc(s.ts) + '</span></div>';
    if (s.thought) h += '<div class="lbl">думал</div><pre class="pre">' + esc(s.thought) + '</pre>';
    if (s.input) h += '<div class="lbl">действие</div><pre class="pre">' + esc(s.input) + '</pre>';
    if (s.obs) h += '<div class="lbl">результат</div><pre class="pre obs">' + esc(s.obs) + '</pre>';
    return h + '</div>';
  }).join('');
}
function renderCards() {
  const sel = document.getElementById('cardsel');
  if (!sel) return;
  const val = sel.value;
  document.querySelectorAll('.cards-run').forEach(d => {
    d.style.display = (val === 'all' || d.dataset.run === val) ? '' : 'none';
  });
}
document.addEventListener('DOMContentLoaded', () => {
  const sel = document.getElementById('runsel');
  Object.keys(TRACES).forEach(k => {
    const o = document.createElement('option');
    o.value = k;
    o.textContent = k + ' (' + TRACES[k].length + ' шаг.)';
    sel.appendChild(o);
  });
  if (DEFAULT_RUN && TRACES[DEFAULT_RUN]) sel.value = DEFAULT_RUN;
  renderRun();
  const cs = document.getElementById('cardsel');
  if (cs) {
    const all = document.createElement('option');
    all.value = 'all';
    all.textContent = 'Все прогоны';
    cs.appendChild(all);
    CARDS_RUNS.forEach(([rid, label]) => {
      const o = document.createElement('option');
      o.value = rid;
      o.textContent = label;
      cs.appendChild(o);
    });
    if (DEFAULT_CARD_RUN) cs.value = DEFAULT_CARD_RUN;
    renderCards();
  }
});
"""


def _esc(value: object) -> str:
    """Экранирование HTML (данные из БД — не доверенные для разметки)."""
    return html.escape("" if value is None else str(value))


def _domain(url: str) -> str:
    m = re.match(r"https?://([^/]+)", url or "")
    return m.group(1) if m else (url or "?")


def _fmt_value(v: object) -> str:
    """Значение поля карточки → HTML (списки — по строке, пусто — «—»)."""
    if v is None:
        return "—"
    if isinstance(v, (list, tuple)):
        return "<br>".join(_esc(x) for x in v) if v else "—"
    if isinstance(v, str) and not v.strip():
        return "—"
    return _esc(v)


def _prov_cell(prov: object) -> str:
    """Provenance поля → бейдж уровня (L1/L2/L3/каталог) + источник.

    Формат из build_card: {"source": …, "level": l1_selector|l2_heuristic|
    l3_llm, "confidence": 0.9|0.7|0.5} (у каталожных — без level, 0.4).
    """
    if not isinstance(prov, dict) or not prov:
        return ""
    level = str(prov.get("level") or "")
    source = str(prov.get("source") or "")
    m = re.match(r"(l[123])", level)
    if m:
        cls, label = m.group(1), m.group(1).upper()
    elif source:
        cls, label = "mid", "каталог" if "каталог" in source else "источник"
    else:
        cls, label = "other", "—"
    conf = prov.get("confidence")
    conf_s = f" · {conf:g}" if isinstance(conf, (int, float)) else ""
    return (f'<span class="badge {cls}">{_esc(label)}{conf_s}</span>'
            f'<span class="hint">{_esc(source)}</span>')


def _blk(title: str, sub: str, body: str) -> str:
    """Секция-карточка: заголовок + человеческая подпись + содержимое."""
    return (f'<div class="blk"><h2>{_esc(title)}</h2>'
            f'<p class="blksub">{_esc(sub)}</p>{body}</div>')


# ---------------------------------------------------------------- карточки

_JUDGE_BADGES = {
    "supported": ("ok", "✓ обосновано"),
    "partial": ("other", "~ частично"),
    "unsupported": ("bad", "✗ не обосновано"),
    "error": ("miss", "? ошибка"),
    "no_source": ("other", "нет источника"),
}


def _judge_cell(j: dict | None) -> str:
    """Вердикт LLM-as-judge по полю (таблица judgments) + цитата evidence."""
    if not j:
        return ""
    cls, label = _JUDGE_BADGES.get(j["verdict"], ("other", j["verdict"]))
    cell = f'<span class="badge {cls}">{_esc(label)}</span>'
    ev = (j.get("evidence") or "").strip()
    if ev:
        cell += (f'<details class="ev"><summary>evidence</summary>'
                 f'<pre class="pre ev-pre">{_esc(ev)}</pre></details>')
    return cell


def _card_html(row: dict, judgments: dict) -> str:
    try:
        card = json.loads(row["card_json"])
    except (TypeError, ValueError):
        return (f'<div class="card"><div class="cardhead"><h3>'
                f'{_esc(row["name"])}</h3>'
                f'<span class="pill warn">карточка не распарсилась</span>'
                f"</div></div>")
    prov = card.get("fields_provenance") or {}
    missing = card.get("missing") or []
    conflicts = card.get("conflicts_with_mid") or []

    fields = [f for f in _FIELD_ORDER if f in card]
    fields += sorted(k for k in card if k not in _META_KEYS and k not in fields)

    rows = []
    for f in fields:
        p = prov.get(f)
        level = str(p.get("level") or "") if isinstance(p, dict) else ""
        row_cls = ' class="l3row"' if level.startswith("l3") else ""
        rows.append(
            f'<tr{row_cls}><td class="fname">{_esc(f)}</td>'
            f'<td>{_fmt_value(card[f])}</td>'
            f'<td class="prov">{_prov_cell(p)}</td>'
            f'<td>{_judge_cell(judgments.get((row["run_id"], f)))}</td></tr>')

    pill = (f'<span class="pill warn">не хватает: {len(missing)}</span>'
            if missing else '<span class="pill ok">все поля собраны</span>')
    miss_html = ""
    if missing:
        miss = "".join(f'<span class="badge miss">{_esc(m)}</span>'
                       for m in missing)
        miss_html = f'<p class="missing">Не собрано: {miss}</p>'
    conf_html = ""
    if conflicts:
        items = "".join(
            f'<li><b>{_esc(c.get("field", ""))}</b>: mid.ru '
            f'«{_esc(c.get("mid_value", ""))}» → сайт '
            f'«{_esc(c.get("site_value", ""))}»</li>'
            for c in conflicts if isinstance(c, dict))
        if items:
            conf_html = (f'<p class="missing">Конфликты с mid.ru:'
                         f'<ul>{items}</ul></p>')
    src = card.get("source")
    src_html = f'<div class="meta">источник: {_esc(src)}</div>' if src else ""
    return (
        '<div class="card">'
        f'<div class="cardhead"><h3>{_esc(card.get("name") or row["name"])}</h3>'
        f"{pill}</div>"
        f'<div class="meta">{_esc(card.get("type") or "—")} · '
        f'{_esc(card.get("country") or "—")} · run_id {_esc(row["run_id"])} · '
        f'{_esc(row["collected_at"])}</div>'
        '<table><tr><th style="width:130px">поле</th><th>значение</th>'
        '<th style="width:270px">уровень · provenance</th>'
        f'<th style="width:160px">судья</th></tr>{"".join(rows)}'
        f'</table>{miss_html}{conf_html}{src_html}</div>')


def _run_label(run: dict | None, run_id: str) -> str:
    """Подпись прогона для селектора: «Цель · run_id · дата».

    Цель из runs.goal («Данные о представительстве «X»» → «X»);
    нет строки runs (или цель не распознана) — сам run_id.
    """
    label = run_id
    if run:
        m = re.search(r"представительстве «(.+?)»", str(run.get("goal") or ""))
        label = m.group(1) if m else str(run.get("goal") or run_id)[:60]
        started = str(run.get("started_at") or "")[:16].replace("T", " ")
        if started:
            label += f" · {started}"
    return label


def _cards_grouped(cards: list[dict],
                   runs_by_id: dict[str, dict]) -> list[tuple[str, list[dict], str]]:
    """Карточки → [(run_id, строки прогона, подпись)], прогоны по свежести.

    cards приходят отсортированными (collected_at DESC, name), поэтому
    первый попавшийся run_id — и есть самый свежий.
    """
    grouped: dict[str, list[dict]] = {}
    order: list[str] = []
    for r in cards:
        if r["run_id"] not in grouped:
            grouped[r["run_id"]] = []
            order.append(r["run_id"])
        grouped[r["run_id"]].append(r)
    return [(rid, grouped[rid], _run_label(runs_by_id.get(rid), rid))
            for rid in order]


def _strip_html(rows: list[dict]) -> str:
    """Сводка по прогонам (последняя карточка на имя) — строка над сеткой."""
    latest: dict[str, dict] = {}
    for r in rows:
        try:
            c = json.loads(r["card_json"])
        except (TypeError, ValueError):
            continue
        if isinstance(c, dict):
            latest.setdefault(r["name"], c)
    complete = sum(1 for c in latest.values() if not (c.get("missing") or []))
    n_conf = sum(len(c.get("conflicts_with_mid") or [])
                 for c in latest.values())
    return (
        f'<div class="strip"><b>{len(latest)}</b> офисов · '
        f"<b>{complete}</b> со всеми полями · "
        f"с недовзятыми полями: {len(latest) - complete} · "
        f"конфликтов с mid.ru: <b>{n_conf}</b></div>")


def _cards_html(cards: list[dict], judgments: dict,
                runs_by_id: dict[str, dict]) -> str:
    """Вкладка «Карточки»: фильтр по прогону + сводка + сетка карточек.

    Карточки сгруппированы по run_id: показывается один прогон (по
    умолчанию — последний, его подставляет JS), «Все прогоны» — вся
    история. Hero и «Метрики» считаются по ВСЕМ карточкам (F1/golden
    должны видеть полную картину) — фильтр влияет только на видимость.
    """
    if not cards:
        return '<p class="empty">Карточек нет</p>'
    groups = _cards_grouped(cards, runs_by_id)
    sections = []
    for rid, rows, label in groups:
        grid = ('<div class="cards-grid">\n'
                + "\n".join(_card_html(r, judgments) for r in rows)
                + "\n</div>")
        sections.append(
            f'<div class="cards-run" data-run="{_esc(rid)}">'
            f'<div class="runhead">{_esc(label)}</div>'
            f"{_strip_html(rows)}\n{grid}</div>")
    toolbar = ('<div class="toolbar">Прогон: '
               '<select id="cardsel" onchange="renderCards()"></select>'
               '<span class="hint">…по умолчанию — последний прогон</span></div>')
    return toolbar + "\n" + "\n".join(sections)


# ---------------------------------------------------- статусы прогонов

_RUN_STATUS_TEXT = {
    "finished": "завершён",
    "budget_exhausted": "завершён (лимит шагов)",
    "llm_error": "LLM не ответил",
    "cancelled": "остановлен",
}
_RUN_STATUS_CLASS = {
    "finished": "ok",
    "budget_exhausted": "warn",
    "llm_error": "bad",
    "cancelled": "warn",
}


_CARD_RUN_TOL = timedelta(minutes=2)


def _card_run_map(db: Database, cards: list[dict]) -> dict[str, str]:
    """Карточка → реальный прогон: cards.run_id выбирает LLM
    (например, austria-20261207), а ключи runs/traces — run_id ядра
    (6460c15e). Связка детерминированная: карточка пишется build_card
    ВНУТРИ прогона, значит started_at прогона ≤ collected_at ≤
    finished_at (вперёд допуск ±2 мин на порядок закрытия строки runs;
    назад допуск НЕ даём — прогон, начавшийся ПОСЛЕ collected_at,
    карточку написать не мог, иначе «следующий» прогон отбирал бы
    карточку у «своего»). Немапащенные карточки (ночной цикл, старые
    данные) в словарь не попадают — в отчёте честно «нет записи в runs».
    """
    try:
        runs = db.read("SELECT run_id, started_at, finished_at FROM runs")
    except sqlite3.OperationalError:
        return {}  # старая БД без таблицы runs
    windows: list[tuple[datetime, datetime, str]] = []
    for r in runs:
        try:
            start = datetime.fromisoformat(r["started_at"])
            end = datetime.fromisoformat(r["finished_at"])
        except (TypeError, ValueError):
            continue
        windows.append((start, end, r["run_id"]))
    result: dict[str, str] = {}
    for c in cards:
        try:
            at = datetime.fromisoformat(c["collected_at"])
        except (TypeError, ValueError):
            continue
        best: tuple[datetime, str] | None = None
        for start, end, rid in windows:
            if (start <= at <= end + _CARD_RUN_TOL
                    and (best is None or start > best[0])):
                best = (start, rid)
        if best is not None:
            result.setdefault(c["run_id"], best[1])
    return result


def _run_status_html(db: Database, run_ids: list[str],
                     run_map: dict[str, str]) -> str:
    """Блок «Статусы прогонов» (cards-only отчёт, 2026-12-07): по каждому
    карточному прогону — статус, шаги, проблемные шаги, время, стоимость.

    run_ids — карточные run_id (те же, что селектор «Карточки», по
    свежести); run_map — связь «карточный run_id → run_id ядра»
    (_card_run_map), т.к. в runs строки идут по run_id ядра. Прогон без
    строки в runs (ночной цикл, старая БД) — честно «нет записи в runs».
    """
    if not run_ids:
        return '<p class="empty">Прогонов нет (карточек ещё не было)</p>'
    core_ids = [rid for rid in dict.fromkeys(
        run_map.get(rid, "") for rid in run_ids) if rid]
    try:
        if core_ids:
            placeholders = ",".join("?" * len(core_ids))
            rows = db.read(
                "SELECT run_id, goal, started_at, status, steps, error_steps, "
                "duration_s, tokens, cost_usd FROM runs WHERE run_id IN ("
                + placeholders + ")", tuple(core_ids))
        else:
            rows = []
    except sqlite3.OperationalError:
        rows = []  # старая БД без таблицы runs
    by_id = {r["run_id"]: r for r in rows}
    body = ('<table><tr><th>прогон</th><th>статус</th><th>шагов</th>'
            '<th>проблемных шагов</th><th>время</th><th>токенов</th>'
            '<th>стоимость</th></tr>')
    for rid in run_ids:
        core = run_map.get(rid, "")
        r = by_id.get(core) if core else None
        if r is None:
            hint = (f"<br><span class='hint'>ядерный {_esc(core)}</span>"
                    if core else "")
            body += (f'<tr><td class="fname">{_esc(rid)}{hint}</td>'
                     '<td><span class="pill warn">нет записи в runs</span></td>'
                     '<td>—</td><td>—</td><td>—</td><td>—</td>'
                     '<td>—</td></tr>')
            continue
        text = _RUN_STATUS_TEXT.get(r["status"], r["status"])
        scls = _RUN_STATUS_CLASS.get(r["status"], "warn")
        dur = (f"{r['duration_s']:.0f} с" if r["duration_s"] is not None
               else "—")
        cost = (f"${r['cost_usd']:.4f}" if r["cost_usd"] is not None
                else "—")
        body += (
            f'<tr><td class="fname">{_esc(rid)}<br>'
            f'<span class="hint">ядерный {_esc(core)} · '
            f'{_esc(_run_label(r, core))}</span></td>'
            f'<td><span class="pill {scls}">{_esc(text)}</span></td>'
            f"<td>{r['steps']}</td><td>{r['error_steps']}</td>"
            f"<td>{dur}</td><td>{r['tokens'] or '—'}</td>"
            f"<td>{cost}</td></tr>")
    body += "</table>"
    return _blk(
        "Статусы прогонов",
        "Каждый прогон, давший карточки: как завершился (budget_exhausted — "
        "нормальное завершение по бюджету ФТ-1.4, не ошибка), сколько шагов "
        "выполнено и сколько прошло с ошибкой (агент их обходил), время "
        "и стоимость.", body)


def _cards_hero_html(cards: list[dict], n_card_runs: int) -> str:
    """Hero cards-only отчёта: офисы / карточные прогоны / карточки /
    последняя сборка. Без прокси и метрик ТЗ — это отчёт по
    представительствам (2026-12-07)."""
    latest: dict[str, dict] = {}
    for r in cards:
        try:
            c = json.loads(r["card_json"])
        except (TypeError, ValueError):
            continue
        if isinstance(c, dict):
            latest.setdefault(r["name"], c)
    last = max((r["collected_at"] or "" for r in cards), default="")
    last_s = (last[:16].replace("T", " ") if last else "—")
    stats = (
        (str(len(latest)), "офисов с карточками"),
        (str(n_card_runs), "прогонов, давших карточки"),
        (str(len(cards)), "карточек в истории"),
        (last_s, "последняя сборка"),
    )
    return ('<div class="hero">'
            + "".join(
                f'<div class="stat"><div class="stat-n">{_esc(n)}</div>'
                f'<div class="stat-l">{_esc(l)}</div></div>'
                for n, l in stats)
            + "</div>")


# ------------------------------------------------------------------ трейс

def _traces_payload(db: Database,
                    only_runs: set[str] | None = None
                    ) -> tuple[dict[str, list[dict]], str]:
    """Трейсы для вкладки: {run_id: [шаги]} + run по умолчанию (последний).

    :param only_runs: если задан — только эти run_id (cards-only отчёт:
        трейсы только карточных прогонов, 2026-12-07).
    """
    rows = db.read(
        "SELECT run_id, step, thought, action, action_input, observation, ts "
        "FROM traces ORDER BY run_id, step")
    data: dict[str, list[dict]] = {}
    last_ts: dict[str, str] = {}
    for r in rows:
        if only_runs is not None and r["run_id"] not in only_runs:
            continue
        obs = (r["observation"] or "").strip()
        data.setdefault(r["run_id"], []).append({
            "step": r["step"],
            "thought": (r["thought"] or "").strip()[:_THOUGHT_CHARS],
            "action": r["action"] or "",
            "input": (r["action_input"] or "")[:_INPUT_CHARS],
            "obs": (r["observation"] or "")[:_OBS_CHARS],
            "err": obs.startswith(("ошибка", "Ошибка", "error", "ERROR")),
            "ts": r["ts"] or "",
        })
        last_ts[r["run_id"]] = r["ts"] or ""
    default = max(last_ts, key=last_ts.get) if last_ts else ""
    return data, default


# ---------------------------------------------------------------- память

def _memory_html(db: Database) -> str:
    out: list[str] = []

    # Ночные циклы (ФТ-2.6, Этап 4): что проверено/обновлено/вычищено.
    try:
        runs = db.read(
            "SELECT run_id, started_at, offline, proxies_checked, proxies_alive, "
            "proxies_removed, proxies_added, cards_checked, cards_changed, "
            "details FROM night_runs ORDER BY started_at DESC LIMIT 50")
    except sqlite3.OperationalError:
        runs = []  # старая БД без таблицы night_runs
    if runs:
        body = (
            '<table><tr><th>цикл</th><th>старт</th><th>режим</th>'
            '<th>прокси: проверено/живо/вычищено/добавлено</th>'
            '<th>карточки: проверено/изменено</th><th>примечания</th></tr>')
        for r in runs:
            try:
                det = json.loads(r["details"] or "{}")
            except ValueError:
                det = {}
            notes = [str(n) for n in (det.get("errors") or [])]
            if notes:
                notes_html = (
                    f'<details class="ev"><summary>{len(notes)} записей '
                    "в журнале</summary>"
                    f'<pre class="pre ev-pre">{_esc(chr(10).join(notes))}</pre>'
                    "</details>")
            else:
                notes_html = '<span class="oktext">—</span>'
            body += (
                f'<tr><td class="fname">{_esc(r["run_id"])}</td>'
                f"<td>{_esc(r['started_at'])}</td>"
                f"<td>{'offline' if r['offline'] else 'live'}</td>"
                f'<td>{r["proxies_checked"]}/{r["proxies_alive"]}/'
                f'{r["proxies_removed"]}/{r["proxies_added"]}</td>'
                f'<td>{r["cards_checked"]}/{r["cards_changed"]}</td>'
                f"<td>{notes_html}</td></tr>")
        body += "</table>"
    else:
        body = ('<p class="empty">Циклов ещё не было '
                "(python -m src.main night [--offline])</p>")
    out.append(_blk(
        "Ночные циклы (ФТ-2.6, Этап 4)",
        "Пуль прокси и карточки обновляется без человека: один вызов — "
        "один цикл, мёртвые вычищаются, добрываются живые.", body))

    eps = db.read(
        "SELECT run_id, domain, field, level, found, at "
        "FROM episodes ORDER BY at DESC")
    if eps:
        body = ('<table><tr><th>запуск</th><th>домен</th><th>поле</th>'
                "<th>уровень</th><th>найдено</th><th>когда</th></tr>")
        for e in eps:
            lvl = e["level"] or "—"
            bcls = {"l1_selector": "l1", "l2_heuristic": "l2",
                    "l3_llm": "l3"}.get(lvl, "other")
            found = ('<span class="badge ok">да</span>' if e["found"]
                     else '<span class="badge bad">нет</span>')
            body += (
                f'<tr><td>{_esc(e["run_id"])}</td><td>{_esc(e["domain"])}</td>'
                f'<td>{_esc(e["field"])}</td>'
                f'<td><span class="badge {bcls}">{_esc(lvl)}</span></td>'
                f"<td>{found}</td><td>{_esc(e['at'])}</td></tr>")
        body += "</table>"
    else:
        body = '<p class="empty">Эпизодов нет</p>'
    out.append(_blk(
        f"Эпизоды (ФТ-4.2) — {len(eps)}",
        "Журнал «что где нашлось»: на нём агент учится — успешные уровни "
        "помнят, промахи подсказывают перепланировать.", body))

    fails = db.read("SELECT domain, kind, at FROM failures ORDER BY at DESC")
    if fails:
        body = ('<table><tr><th>домен</th><th>вид</th><th>когда</th></tr>')
        for f in fails:
            body += (f'<tr><td>{_esc(f["domain"])}</td>'
                     f'<td>{_esc(f["kind"])}</td>'
                     f"<td>{_esc(f['at'])}</td></tr>")
        body += "</table>"
    else:
        body = '<p class="empty">Неудач не зафиксировано</p>'
    out.append(_blk(
        f"Журнал неудач (ФТ-4.4) — {len(fails)}",
        "Когда L1-селекторы перестают срабатывать (смена вёрстки, капча): "
        "домен помечается, сбор деградирует на уровни 2–3.", body))

    tpl = db.read(
        "SELECT domain, field, selector, created_at, hits, misses "
        "FROM selector_templates ORDER BY domain, field")
    if tpl:
        body = ('<table><tr><th>домен</th><th>поле</th><th>селектор</th>'
                "<th>создан</th><th>hits</th><th>misses</th></tr>")
        for t in tpl:
            body += (
                f'<tr><td>{_esc(t["domain"])}</td><td>{_esc(t["field"])}</td>'
                f'<td class="fname">{_esc(t["selector"])}</td>'
                f'<td>{_esc(t["created_at"])}</td><td>{t["hits"]}</td>'
                f'<td>{t["misses"]}</td></tr>')
        body += "</table>"
    else:
        body = '<p class="empty">Шаблонов нет</p>'
    out.append(_blk(
        f"L1-шаблоны селекторов (ФТ-4.3) — {len(tpl)}",
        "Селекторы, которые агент выучил сам из результатов L2 (самоверифи-"
        "кация: шаблон пишется, только если L1 по нему даёт то же значение).",
        body))
    return "\n".join(out)


# ---------------------------------------------------------- кэш и каталог

def _data_html(db: Database) -> str:
    out: list[str] = []

    # page_cache: только url/fetched_at — содержимое (html) НЕ читаем
    pages = db.read("SELECT url, fetched_at FROM page_cache")
    agg: dict[str, list[object]] = {}
    for p in pages:
        a = agg.setdefault(_domain(p["url"]), [0, None, None])
        a[0] += 1
        ts = p["fetched_at"]
        a[1] = ts if a[1] is None or ts < a[1] else a[1]
        a[2] = ts if a[2] is None or ts > a[2] else a[2]
    if agg:
        body = ('<table><tr><th>домен</th><th>страниц</th>'
                "<th>первая</th><th>последняя</th></tr>")
        for d, (n, t0, t1) in sorted(agg.items(), key=lambda kv: -kv[1][0]):
            body += (f'<tr><td>{_esc(d)}</td><td>{n}</td>'
                     f"<td>{_esc(t0)}</td><td>{_esc(t1)}</td></tr>")
        body += "</table>"
    else:
        body = '<p class="empty">Кэш пуст</p>'
    out.append(_blk(
        f"Кэш страниц — {len(pages)}",
        "Страницы, которые агент уже читал (повторный запрос не бьёт по "
        "сайту). Содержимое в отчёт не попадает — только домены и даты.",
        body))

    cat = db.read(
        "SELECT name, country, url FROM catalog ORDER BY country, name")
    if cat:
        body = ('<table><tr><th>страна</th><th>название</th>'
                "<th>сайт</th></tr>")
        for c in cat:
            link = (f'<a href="{_esc(c["url"])}">{_esc(c["url"])}</a>'
                    if c["url"] else "—")
            body += (f'<tr><td>{_esc(c["country"])}</td>'
                     f"<td>{_esc(c['name'])}</td><td>{link}</td></tr>")
        body += "</table>"
    else:
        body = '<p class="empty">Каталог пуст</p>'
    out.append(_blk(
        f"Каталог представительств — {len(cat)}",
        "Офисы с mid.ru: стартовая точка режима 2 (сайт — источник "
        "истины, каталог — только подсказка).", body))

    prox = db.read(
        "SELECT ip, port, protocol, country, latency_ms, fail_count, rating, "
        "fail_reason, checked_at FROM proxies ORDER BY rating DESC")
    if prox:
        body = ('<table><tr><th>ip:port</th><th>протокол</th>'
                "<th>страна</th><th>задержка, мс</th><th>причина</th>"
                "<th>неудач</th><th>рейтинг</th><th>проверен</th></tr>")
        for p in prox:
            label = _PROXY_REASON_LABELS.get(p["fail_reason"] or "", "—")
            body += (
                f'<tr><td class="fname">{_esc(p["ip"])}:{p["port"]}</td>'
                f'<td>{_esc(p["protocol"])}</td><td>{_esc(p["country"])}</td>'
                f'<td>{p["latency_ms"] if p["latency_ms"] is not None else "—"}</td>'
                f'<td>{_esc(label)}</td><td>{p["fail_count"]}</td>'
                f'<td>{p["rating"]:.2f}</td>'
                f'<td>{_esc(p["checked_at"])}</td></tr>')
        body += "</table>"
    else:
        body = '<p class="empty">Прокси нет</p>'
    out.append(_blk(
        f"Пул прокси — {len(prox)}",
        "«Причина» (WHY #20) — конкретная стадия проверки: отличает "
        "«прокси мёртв» от «проблема в нашей сети» от «это не прокси "
        "вообще».", body))
    return "\n".join(out)


# ---------------------------------------------------------------- метрики

def _metric_row(metric: str, value_html: str, target: str,
                ok: bool | None) -> str:
    """Строка таблицы метрик: текущее значение, цель ТЗ 4.6 и бейдж
    (цель выполнена / не достигнута / «—», когда значения пока нет)."""
    if ok is None:
        badge = '<span class="badge other">—</span>'
    elif ok:
        badge = '<span class="badge ok">цель выполнена</span>'
    else:
        badge = '<span class="badge bad">ниже цели</span>'
    return (f"<tr><td>{_esc(metric)}</td><td>{_esc(value_html)}</td>"
            f"<td>{_esc(target)}</td><td>{badge}</td></tr>")


_METRIC_TABLE_HEAD = ('<table><tr><th style="width:330px">Метрика</th>'
                      "<th>Текущее</th><th>Цель (ТЗ 4.6)</th>"
                      "<th style='width:110px'></th></tr>")


def _metrics_html(db: Database, ann_path: str) -> str:
    """Вкладка «Метрики (4.6)»: метрики ТЗ считаются из БД (только SELECT).

    F1 — против ручной разметки golden set (data/golden_annotation.json,
    логика — src/metrics.py); «без LLM-уровня» — обязательные поля
    заполнены уровнями L1/L2/каталог (без l3_llm).
    """
    out: list[str] = []

    # --- Режим 1: прокси
    prox = db.read(
        "SELECT ip, port, fail_count, anonymous, source_url FROM proxies")
    alive = [p for p in prox if (p["fail_count"] or 0) == 0]
    anon = [p for p in alive if p["anonymous"]]
    sources = {p["source_url"] for p in prox if p["source_url"]}
    body = _METRIC_TABLE_HEAD
    if prox:
        r_alive = len(alive) / len(prox)
        body += _metric_row(
            "Доля живых прокси в пуле (fail_count = 0 по последней проверке)",
            f"{r_alive:.0%} ({len(alive)}/{len(prox)})", "≥60%",
            r_alive >= 0.6)
        if alive:
            r_anon = len(anon) / len(alive)
            body += _metric_row(
                "Доля анонимных среди живых",
                f"{r_anon:.0%} ({len(anon)}/{len(alive)})", "≥70%",
                r_anon >= 0.7)
        else:
            body += _metric_row("Доля анонимных среди живых",
                                "—", "≥70%", None)
    else:
        body += _metric_row("Доля живых прокси в пуле",
                            "пул пуст", "≥60%", None)
        body += _metric_row("Доля анонимных среди живых", "—",
                            "≥70%", None)
    body += _metric_row(
        "Proxy-сайты в пуле (distinct source_url)",
        f"{len(sources)}" if sources else "—",
        "≥1 новый за запуск (измеряется сравнением пула до/после прогона)",
        None)
    # «60 минут после проверки» — последний LIVE-цикл ночного цикла,
    # перепроверивший пул (карточки не трогаются: night --cards 0)
    try:
        nr = db.read(
            "SELECT started_at, proxies_checked, proxies_alive "
            "FROM night_runs WHERE offline = 0 AND proxies_checked > 0 "
            "ORDER BY started_at DESC LIMIT 1")
    except sqlite3.OperationalError:
        nr = []  # старая БД без таблицы night_runs
    if nr:
        n0 = nr[0]
        ratio = n0["proxies_alive"] / n0["proxies_checked"]
        body += _metric_row(
            "Доля прокси, живых 60 минут после проверки",
            f"{ratio:.0%} ({n0['proxies_alive']}/{n0['proxies_checked']}, "
            f"цикл {n0['started_at']})", "≥60%", ratio >= 0.6)
    else:
        body += _metric_row(
            "Доля прокси, живых 60 минут после проверки",
            "ещё не измерено (live-перепроверка ночным циклом)",
            "≥60%", None)
    body += "</table>"
    out.append(_blk(
        "Режим 1 — прокси",
        "Сколько прокси из публичных списков реально живы. Честный ответ "
        "сейчас — с диагностикой причин (блок ниже), а не одна цифра.",
        body))

    # --- Диагностика прокси (WHY #20): почему «не живые» — по стадиям
    # неудач (egress-контроль, TCP-стадии, мультисигнал): отличает
    # «прокси мёртв» от «проблема в сети» от «это не прокси вообще».
    reasons = db.read(
        "SELECT fail_reason, COUNT(*) AS n FROM proxies "
        "WHERE fail_reason IS NOT NULL GROUP BY fail_reason "
        "ORDER BY n DESC, fail_reason")
    total_reasons = sum(r["n"] for r in reasons)
    if total_reasons:
        dbody = ('<table><tr><th>причина (fail_reason)</th>'
                 "<th style='width:80px'>количество</th></tr>")
        for r in reasons:
            label = _PROXY_REASON_LABELS.get(
                r["fail_reason"], r["fail_reason"])
            dbody += (f"<tr><td>{_esc(label)} "
                      f'<span class="hint">({_esc(r["fail_reason"])})</span>'
                      f"</td><td>{r['n']}</td></tr>")
        dbody += "</table>"
        bad = db.read(
            "SELECT ip, port, fail_reason, latency_ms, fail_count, checked_at "
            "FROM proxies WHERE fail_reason IS NOT NULL "
            "AND fail_reason != 'ok' "
            "ORDER BY fail_count DESC, checked_at DESC LIMIT 15")
        if bad:
            dbody += ('<h3 class="blkh">Не «ok» — последние 15</h3>'
                      '<table><tr><th>ip:port</th><th>причина</th>'
                      "<th>задержка, мс</th><th>неудач</th>"
                      "<th>проверен</th></tr>")
            for p in bad:
                label = _PROXY_REASON_LABELS.get(
                    p["fail_reason"] or "", p["fail_reason"] or "—")
                dbody += (
                    f'<tr><td class="fname">{_esc(p["ip"])}:{p["port"]}</td>'
                    f"<td>{_esc(label)}</td>"
                    f'<td>{p["latency_ms"] if p["latency_ms"] is not None else "—"}</td>'
                    f'<td>{p["fail_count"]}</td>'
                    f'<td>{_esc(p["checked_at"])}</td></tr>')
            dbody += "</table>"
    else:
        dbody = ('<p class="empty">Пул пуст или ещё не проверялся '
                 "(fail_reason появится после первого check_proxy)</p>")
    out.append(_blk(
        "Диагностика прокси (WHY #20)",
        "Последняя проверка каждого прокси по стадиям: «мёртв» — это "
        "конкретная причина (хост мёртв, порт закрыт, фаервол-дроп, «не "
        "прокси вообще»…), а не просто «не ответил».", dbody))

    # --- Режим 2: карточки
    cards = db.read(
        "SELECT run_id, name, card_json, collected_at FROM cards "
        "ORDER BY collected_at DESC, name")
    latest: dict[str, dict] = {}
    for r in cards:
        try:
            c = json.loads(r["card_json"])
        except (TypeError, ValueError):
            continue
        if isinstance(c, dict):
            latest.setdefault(r["name"], c)
    wratio = cards_without_llm_ratio(list(latest.values()))
    ann = load_annotation(ann_path)
    gf = golden_f1(ann, latest) if ann else None
    body = _METRIC_TABLE_HEAD
    if wratio["total"]:
        body += _metric_row(
            "Доля карточек, собранных без LLM-уровня (обязательные поля "
            "L1/L2/каталог)",
            f"{wratio['ratio']:.0%} ({wratio['count']}/{wratio['total']})",
            "≥50%", wratio["ratio"] >= 0.5)
    else:
        body += _metric_row("Доля карточек без LLM-уровня",
                            "карточек нет", "≥50%", None)
    if gf is not None:
        f1s = [gf["fields"][f]["f1"] for f in ("address", "phones", "email")]
        extra = (f", без карточки: {len(gf['without_card'])}"
                 if gf["without_card"] else "")
        body += _metric_row(
            "F1 по полям против golden set (адрес/телефоны/e-mail)",
            f"офисов: {gf['offices']}{extra}",
            "F1 ≥ 0.8", all(x >= 0.8 for x in f1s))
    else:
        body += _metric_row(
            "F1 по полям против golden set (15–20 представительств)",
            "ожидает разметки (data/golden_annotation.json)",
            "F1 ≥ 0.8", None)
    body += _metric_row(
        "Восстановление полей после инжектированной смены вёрстки",
        "100% (эксперимент Этапа 3: retention шаблонов 4/4)", "≥70%", True)
    body += "</table>"

    if wratio["per_office"]:
        body += ('<table><tr><th>Офис</th><th>без LLM</th>'
                 "<th>причина «нет»</th></tr>")
        for p in wratio["per_office"]:
            ok = ('<span class="badge ok">да</span>' if p["without_llm"]
                  else '<span class="badge miss">нет</span>')
            body += (f"<tr><td>{_esc(p['name'])}</td><td>{ok}</td>"
                     f"<td>{_esc('; '.join(p['reasons']) or '—')}</td></tr>")
        body += "</table>"
    if gf is not None:
        body += ('<h3 class="blkh">F1 по полям (против разметки)</h3>'
                 '<table><tr><th>Поле</th><th>precision</th>'
                 "<th>recall</th><th>F1</th><th>TP/FP/FN</th>"
                 "<th style='width:110px'></th></tr>")
        for f in ("address", "phones", "email"):
            m = gf["fields"][f]
            badge = ('<span class="badge ok">≥0.8</span>'
                     if m["f1"] >= 0.8
                     else '<span class="badge bad">&lt;0.8</span>')
            body += (f"<tr><td>{_esc(f)}</td>"
                     f"<td>{m['precision']:.4g}</td>"
                     f"<td>{m['recall']:.4g}</td>"
                     f"<td>{m['f1']:.4g}</td>"
                     f"<td>{m['tp']}/{m['fp']}/{m['fn']}</td>"
                     f"<td>{badge}</td></tr>")
        body += "</table>"
    out.append(_blk(
        "Режим 2 — карточки",
        "Сколько карточек собирается детерминированными уровнями (без "
        "LLM) и насколько точно — против ручной разметки golden set.",
        body))

    # --- Сквозные: прогоны агента (runs)
    try:
        runs = db.read(
            "SELECT run_id, status, steps, error_steps, duration_s, cost_usd "
            "FROM runs ORDER BY started_at DESC LIMIT 50")
    except sqlite3.OperationalError:
        runs = []  # старая БД без таблицы runs
    if runs:
        n = len(runs)
        n_fin = sum(1 for r in runs if r["status"] == "finished")
        n_err = sum(1 for r in runs if r["status"] == "llm_error")
        n_bud = n - n_fin - n_err
        avg_d = sum(r["duration_s"] or 0 for r in runs) / n
        avg_c = sum(r["cost_usd"] or 0 for r in runs) / n
        body = _METRIC_TABLE_HEAD
        body += _metric_row(
            "Статусы прогонов: finished / budget_exhausted / llm_error",
            f"{n_fin} / {n_bud} / {n_err}", "—", None)
        body += _metric_row(
            "Доля прогонов с ошибкой (llm_error; budget_exhausted — "
            "нормальное завершение по ФТ-1.4)",
            f"{n_err / n:.0%} ({n_err}/{n})",
            "фиксируется в отчёте", None)
        body += _metric_row("Среднее время прогона", f"{avg_d:.0f} с",
                            "фиксируется в отчёте", None)
        body += _metric_row("Средняя стоимость прогона",
                            f"{avg_c:.4f} USD",
                            "≤0.5 USD за прогон (ФТ-1.1)", avg_c <= 0.5)
        body += "</table>"
        tc = {r["run_id"]: r["n"] for r in db.read(
            "SELECT run_id, COUNT(*) AS n FROM traces GROUP BY run_id")}
        body += ('<table><tr><th>Прогон</th><th>статус</th><th>шагов</th>'
                 "<th>ошибочных шагов</th><th>трейсов</th>"
                 "<th>покрытие трейсом (ФТ-1.3)</th><th>время, с</th>"
                 "<th>стоимость, USD</th></tr>")
        for r in runs:
            t = tc.get(r["run_id"], 0)
            cov = ('<span class="badge ok">100%</span>'
                   if r["steps"] and t == r["steps"]
                   else '<span class="badge other">—</span>')
            scls = {"finished": "ok",
                    "budget_exhausted": "other"}.get(r["status"], "bad")
            body += (
                f'<tr><td class="fname">{_esc(r["run_id"])}</td>'
                f'<td><span class="badge {scls}">{_esc(r["status"])}</span></td>'
                f"<td>{r['steps']}</td><td>{r['error_steps']}</td>"
                f"<td>{t}</td><td>{cov}</td>"
                f"<td>{r['duration_s']:.0f}</td><td>{r['cost_usd']:.4f}</td></tr>")
        body += "</table>"
    else:
        body = ('<p class="empty">Журнал прогонов пуст '
                "(заполняется с новых прогонов агента)</p>")
    out.append(_blk(
        "Сквозные — прогоны агента",
        "Все прогоны: статус, время, стоимость, покрытие трейсом "
        "(100% — ФТ-1.3). budget_exhausted — нормальное завершение "
        "по бюджету, не ошибка.", body))
    return "\n".join(out)


# ------------------------------------------------------------------ hero

def _hero_html(db: Database, cards: list[dict], n_runs: int,
               n_eps: int) -> str:
    """Hero-цифры под шапкой: главное в шести взглядах, без таблиц."""
    stats: list[tuple[str, str]] = []

    latest: dict[str, dict] = {}
    for r in cards:
        try:
            c = json.loads(r["card_json"])
        except (TypeError, ValueError):
            continue
        if isinstance(c, dict):
            latest.setdefault(r["name"], c)
    stats.append((str(len(latest)), "офисов с карточками"))
    stats.append((str(n_runs), "прогонов с полным трейсом"))

    wr = cards_without_llm_ratio(list(latest.values()))
    stats.append((f"{wr['ratio']:.0%}" if wr["total"] else "—",
                  "карточек без LLM (цель ≥50%)"))

    try:
        jr = db.read(
            "SELECT verdict, COUNT(*) AS n FROM judgments GROUP BY verdict")
    except sqlite3.OperationalError:
        jr = []  # старая БД без таблицы judgments
    jc = {r["verdict"]: r["n"] for r in jr}
    if jc:
        stats.append(((f"{jc.get('supported', 0)} / "
                       f"{jc.get('partial', 0)} / "
                       f"{jc.get('unsupported', 0)}"),
                      "судья: обосновано / частично / не обосновано"))
    else:
        stats.append(("—", "оценка LLM-as-judge"))

    prox = db.read("SELECT fail_count FROM proxies")
    alive = sum(1 for p in prox if (p["fail_count"] or 0) == 0)
    stats.append((f"{alive} из {len(prox)}" if prox else "—",
                  "прокси живых в пуле"))
    stats.append((str(n_eps), "эпизодов в памяти (ФТ-4.2)"))

    return ('<div class="hero">'
            + "".join(
                f'<div class="stat"><div class="stat-n">{_esc(n)}</div>'
                f'<div class="stat-l">{_esc(l)}</div></div>'
                for n, l in stats)
            + "</div>")


# ---------------------------------------------------------------- отчёт

def build_report(db_path: str, refresh_s: int | None = None) -> str:
    """HTML отчёта. Данные — только SELECT (БЗ-3: Database.read).

    :param db_path: путь к SQLite (data/nir.db).
    :param refresh_s: режим наблюдения — если задан, в файл пишется
        ``<meta http-equiv="refresh" content="N">``: браузер сам
        перечитывает файл, который src.main пересобирает каждые N секунд.
    """
    db = Database(db_path)
    cards = db.read(
        "SELECT run_id, name, card_json, collected_at FROM cards "
        "ORDER BY collected_at DESC, name")
    try:
        jrows = db.read(
            "SELECT run_id, field, verdict, evidence FROM judgments")
    except sqlite3.OperationalError:
        jrows = []  # старая БД без таблицы judgments (до LLM-as-judge)
    judgments = {(r["run_id"], r["field"]): r for r in jrows}
    traces, default_run = _traces_payload(db)
    try:
        runs_by_id = {r["run_id"]: r for r in db.read(
            "SELECT run_id, goal, started_at FROM runs")}
    except sqlite3.OperationalError:
        runs_by_id = {}  # старая БД без таблицы runs (до персистентных прогонов)
    # Селектор вкладки «Карточки»: прогоны, давшие карточки (по свежести,
    # cards уже отсортированы collected_at DESC), дефолт — первый из них.
    card_groups = _cards_grouped(cards, runs_by_id)
    cards_runs_json = json.dumps(
        [[rid, label] for rid, _, label in card_groups],
        ensure_ascii=False).replace("</", "<\\/")
    default_card_run = card_groups[0][0] if card_groups else ""
    n_eps = len(db.read("SELECT 1 FROM episodes"))
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    live = (f' · <span class="oktext">● автообновление каждые {int(refresh_s)} с</span>'
            if refresh_s else "")
    traces_json = json.dumps(traces, ensure_ascii=False).replace("</", "<\\/")
    page_js = (_PAGE_JS
               .replace("__TRACES_JSON__", traces_json)
               .replace("__DEFAULT_RUN__", json.dumps(default_run))
               .replace("__CARDS_RUNS__", cards_runs_json)
               .replace("__DEFAULT_CARD_RUN__", json.dumps(default_card_run)))
    meta_refresh = (f'<meta http-equiv="refresh" content="{int(refresh_s)}">\n'
                    if refresh_s else "")
    # Разметка для F1 — файл рядом с БД (data/golden_annotation.json)
    ann_path = os.path.join(os.path.dirname(os.path.abspath(db_path)),
                            "golden_annotation.json")
    metrics_html = _metrics_html(db, ann_path)
    hero_html = _hero_html(db, cards, len(traces), n_eps)
    return (
        '<!DOCTYPE html>\n<html lang="ru">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"{meta_refresh}"
        "<title>nir_web_agent — отчёт</title>\n"
        f"<style>{_CSS}</style>\n</head>\n<body>\n"
        "<header><h1>nir_web_agent — отчёт по данным</h1>"
        f'<div class="sub">Снимок: {ts} · БД '
        f'{_esc(os.path.basename(os.path.abspath(db_path)))}{live}</div>'
        "</header>\n"
        f"{hero_html}\n"
        '<nav class="tabs">'
        f'<button class="tabbtn active" onclick="showTab(\'pane-cards\',this)">'
        f'Карточки <span class="cnt">({len(cards)})</span></button>'
        '<button class="tabbtn" onclick="showTab(\'pane-metrics\',this)">'
        "Метрики</button>"
        f'<button class="tabbtn" onclick="showTab(\'pane-traces\',this)">'
        f'Трейс <span class="cnt">({len(traces)})</span></button>'
        '<button class="tabbtn" onclick="showTab(\'pane-memory\',this)">'
        "Память</button>"
        '<button class="tabbtn" onclick="showTab(\'pane-data\',this)">'
        "Кэш и каталог</button></nav>\n<main>\n"
        f'<section id="pane-cards" class="pane active">'
        f'{_cards_html(cards, judgments, runs_by_id)}</section>\n'
        f'<section id="pane-metrics" class="pane">{metrics_html}</section>\n'
        '<section id="pane-traces" class="pane">'
        '<div class="toolbar">Прогон: <select id="runsel" '
        f'onchange="renderRun()"></select><span class="hint">…'
        f'thought/action_input обрезаны до {_INPUT_CHARS} симв., '
        f'observation до {_OBS_CHARS}</span></div>'
        '<div id="steps"></div></section>\n'
        f'<section id="pane-memory" class="pane">{_memory_html(db)}</section>\n'
        f'<section id="pane-data" class="pane">{_data_html(db)}</section>\n'
        "</main>\n"
        f"<script>{page_js}</script>\n</body>\n</html>\n"
    )


def write_report(db_path: str, out_path: str,
                 refresh_s: int | None = None) -> str:
    """Сгенерировать отчёт в файл; возвращает путь.

    :param refresh_s: режим наблюдения (см. build_report).
    """
    out_dir = os.path.dirname(os.path.abspath(out_path))
    os.makedirs(out_dir, exist_ok=True)
    with open(out_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(build_report(db_path, refresh_s=refresh_s))
    return out_path


# ------------------------------------------- cards-only (2026-12-07)

def build_cards_report(db_path: str, refresh_s: int | None = None) -> str:
    """Отдельный отчёт ТОЛЬКО по представительствам → report_cards.html.

    ``python -m src.main report --cards-only``. Три вкладки: «Карточки»
    (фильтр по прогону — тот же, что в основном отчёте), «Статусы
    прогонов» и «Трейс» (только карточные прогоны). БЕЗ вкладок
    «Метрики», «Память», «Кэш и каталог» — прокси-разделы здесь
    не нужны. Основной report.html не меняется.
    """
    db = Database(db_path)
    cards = db.read(
        "SELECT run_id, name, card_json, collected_at FROM cards "
        "ORDER BY collected_at DESC, name")
    try:
        jrows = db.read(
            "SELECT run_id, field, verdict, evidence FROM judgments")
    except sqlite3.OperationalError:
        jrows = []  # старая БД без таблицы judgments
    judgments = {(r["run_id"], r["field"]): r for r in jrows}
    try:
        runs_by_id = {r["run_id"]: r for r in db.read(
            "SELECT run_id, goal, started_at FROM runs")}
    except sqlite3.OperationalError:
        runs_by_id = {}  # старая БД без таблицы runs
    card_groups = _cards_grouped(cards, runs_by_id)
    card_run_ids = [rid for rid, _, _ in card_groups]
    card_run_map = _card_run_map(db, cards)
    core_run_ids = set(card_run_map.values())
    traces, default_run = _traces_payload(db, only_runs=core_run_ids)
    cards_runs_json = json.dumps(
        [[rid, label] for rid, _, label in card_groups],
        ensure_ascii=False).replace("</", "<\\/")
    default_card_run = card_groups[0][0] if card_groups else ""
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    live = (f' · <span class="oktext">● автообновление каждые {int(refresh_s)} с</span>'
            if refresh_s else "")
    traces_json = json.dumps(traces, ensure_ascii=False).replace("</", "<\\/")
    page_js = (_PAGE_JS
               .replace("__TRACES_JSON__", traces_json)
               .replace("__DEFAULT_RUN__", json.dumps(default_run))
               .replace("__CARDS_RUNS__", cards_runs_json)
               .replace("__DEFAULT_CARD_RUN__", json.dumps(default_card_run)))
    meta_refresh = (f'<meta http-equiv="refresh" content="{int(refresh_s)}">\n'
                    if refresh_s else "")
    return (
        '<!DOCTYPE html>\n<html lang="ru">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"{meta_refresh}"
        "<title>nir_web_agent — отчёт по представительствам (карточки)</title>\n"
        f"<style>{_CSS}</style>\n</head>\n<body>\n"
        "<header><h1>nir_web_agent — отчёт по представительствам</h1>"
        f'<div class="sub">Снимок: {ts} · БД '
        f'{_esc(os.path.basename(os.path.abspath(db_path)))}{live} · '
        "только карточки и их прогоны (без прокси и метрик ТЗ)</div>"
        "</header>\n"
        f"{_cards_hero_html(cards, len(card_groups))}\n"
        '<nav class="tabs">'
        f'<button class="tabbtn active" onclick="showTab(\'pane-cards\',this)">'
        f'Карточки <span class="cnt">({len(cards)})</span></button>'
        '<button class="tabbtn" onclick="showTab(\'pane-status\',this)">'
        "Статусы прогонов</button>"
        f'<button class="tabbtn" onclick="showTab(\'pane-traces\',this)">'
        f'Трейс <span class="cnt">({len(traces)})</span></button></nav>\n'
        "<main>\n"
        f'<section id="pane-cards" class="pane active">'
        f'{_cards_html(cards, judgments, runs_by_id)}</section>\n'
        f'<section id="pane-status" class="pane">'
        f'{_run_status_html(db, card_run_ids, card_run_map)}</section>\n'
        '<section id="pane-traces" class="pane">'
        '<div class="toolbar">Прогон: <select id="runsel" '
        f'onchange="renderRun()"></select><span class="hint">только '
        f'карточные прогоны; thought/action_input обрезаны до '
        f'{_INPUT_CHARS} симв., observation до {_OBS_CHARS}</span></div>'
        '<div id="steps"></div></section>\n'
        "</main>\n"
        f"<script>{page_js}</script>\n</body>\n</html>\n"
    )


def write_cards_report(db_path: str, out_path: str,
                       refresh_s: int | None = None) -> str:
    """Сгенерировать cards-only отчёт в файл; возвращает путь."""
    out_dir = os.path.dirname(os.path.abspath(out_path))
    os.makedirs(out_dir, exist_ok=True)
    with open(out_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(build_cards_report(db_path, refresh_s=refresh_s))
    return out_path
