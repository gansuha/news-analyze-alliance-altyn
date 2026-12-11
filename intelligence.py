"""
Модуль аналитики угроз (intelligence.py) для «Альянс Алтын»:
1) Детектор каскадных (составных) рисков (detect_compound_risks)
2) Кросс-проверка «Датчики vs СМИ» за 48 ч (cross_check_sensors_vs_media)
3) Прогноз инерции на +7 дней через index_engine.compute_index (compute_inertia_forecast)
"""
from __future__ import annotations

import datetime
from typing import Any, Dict, List, Optional

from engine_service import _parse_date
from index_engine import EngineConfig, IndicatorSnapshot, NewsEvent, compute_index


def _is_active_negative(ev: Dict[str, Any], as_of: datetime.date) -> bool:
    if ev.get("status") != "active":
        return False
    res_d = _parse_date(ev.get("resolved_date"))
    if res_d is not None and as_of >= res_d:
        return False
    return int(ev.get("score_s") or 0) < 0


def _recent_48h(ev: Dict[str, Any], as_of: datetime.date) -> bool:
    ev_d = _parse_date(ev.get("event_date"))
    if ev_d is None:
        return False
    age = (as_of - ev_d).days
    return 0 <= age <= 2 and ev.get("status") == "active"


def detect_compound_risks(
    events: List[Dict[str, Any]],
    indicators: List[Dict[str, Any]],
    as_of: datetime.date,
) -> List[Dict[str, Any]]:
    """Выявляет опасные сочетания активных событий и внешних показателей."""
    ind_map = {ind["indicator_code"]: ind for ind in indicators}
    active_neg = [e for e in events if _is_active_negative(e, as_of)]

    cascades: List[Dict[str, Any]] = []

    # 1. Энерго-логистический шторм (Критично)
    elec_hits = [
        e for e in active_neg
        if any(k in (e.get("canonical_title") or "").lower() for k in ("электроэнерг", "свет", "энергодефицит", "лэп"))
    ]
    pass_hits = [
        e for e in active_neg
        if any(k in (e.get("canonical_title") or "").lower() for k in ("перевал", "тоо-ашуу", "отмок", "трасс"))
    ]
    weather_ind = ind_map.get("weather_pass", {})
    weather_u = float(weather_ind.get("score_u") or 0.0)
    diesel_ind = ind_map.get("diesel_kgs", {})
    diesel_u = float(diesel_ind.get("score_u") or 0.0)
    fuel_hits = [
        e for e in active_neg
        if any(k in (e.get("canonical_title") or "").lower() for k in ("дизел", "гсм", "топлив"))
    ]

    if elec_hits and (pass_hits or weather_u <= -2.0) and (diesel_u <= -2.0 or fuel_hits):
        triggers: List[str] = [f"Энергия: {elec_hits[0]['canonical_title'][:55]} (s={elec_hits[0]['score_s']})"]
        if pass_hits:
            triggers.append(f"Перевал: {pass_hits[0]['canonical_title'][:55]} (s={pass_hits[0]['score_s']})")
        if weather_u <= -2.0:
            triggers.append(f"Погода на перевалах: u = {weather_u:+.1f} ({weather_ind.get('value_display', '')})")
        if diesel_u <= -2.0:
            triggers.append(f"Дизель: u = {diesel_u:+.1f} ({diesel_ind.get('value_display', '')})")
        elif fuel_hits:
            triggers.append(f"Топливо: {fuel_hits[0]['canonical_title'][:55]}")

        cascades.append({
            "id": "energy_logistics_storm",
            "title": "Энерго-логистический шторм",
            "severity": "Критично",
            "triggers": triggers,
            "departments": ["Энергетика и ГЭС", "Закупки и логистика", "Руководство компании"],
            "action": "Проверить резервные ДЭС на ЗИФ и руднике, скорректировать график завоза ГСМ через Тоо-Ашуу.",
        })

    # 2. Двойной удар по марже (Высокий)
    gold_ind = ind_map.get("gold_usd", {})
    gold_u = float(gold_ind.get("score_u") or 0.0)
    cost_hits = [
        e for e in active_neg
        if any(k in (e.get("canonical_title") or "").lower() for k in ("налог", "роялти", "пошлин", "тариф"))
    ]
    if gold_u <= -2.0 and (diesel_u <= -2.0 or cost_hits):
        triggers = [f"Золото: u = {gold_u:+.1f} ({gold_ind.get('value_display', '')})"]
        if diesel_u <= -2.0:
            triggers.append(f"Дизель: u = {diesel_u:+.1f} ({diesel_ind.get('value_display', '')})")
        if cost_hits:
            triggers.append(f"Издержки/налоги: {cost_hits[0]['canonical_title'][:55]} (s={cost_hits[0]['score_s']})")

        cascades.append({
            "id": "margin_double_squeeze",
            "title": "Двойной удар по марже",
            "severity": "Высокий",
            "triggers": triggers,
            "departments": ["Финансы и экономика", "Руководство компании"],
            "action": "Пересчитать бюджетную маржу при текущем споте золота и росте издержек, оценить хеджирование.",
        })

    # 3. Регуляторно-экологическая эскалация (Высокий)
    soc_hits = [e for e in active_neg if int(e.get("cat_soc") or 0) >= 2]
    polit_hits = [e for e in active_neg if int(e.get("cat_polit") or 0) >= 1]
    if soc_hits and polit_hits:
        cascades.append({
            "id": "regulatory_eco_escalation",
            "title": "Регуляторно-экологическая эскалация",
            "severity": "Высокий",
            "triggers": [
                f"Соц/Эко: {soc_hits[0]['canonical_title'][:55]}",
                f"Надзор/Полит: {polit_hits[0]['canonical_title'][:55]}",
            ],
            "departments": ["Связи с государством и общественностью (GR/PR)", "Экология"],
            "action": "Подготовить проактивный отчёт по экомониторингу и согласовать позицию GR/PR с профильными ведомствами.",
        })

    return cascades


def cross_check_sensors_vs_media(
    events: List[Dict[str, Any]],
    indicators: List[Dict[str, Any]],
    as_of: datetime.date,
) -> List[Dict[str, Any]]:
    """Сравнивает живые показатели за 48 ч с активными новостями в СМИ."""
    ind_map = {ind["indicator_code"]: ind for ind in indicators}
    recent_evs = [e for e in events if _recent_48h(e, as_of)]
    checks: List[Dict[str, Any]] = []

    # 1. Погода на перевалах (Open-Meteo)
    w_ind = ind_map.get("weather_pass", {})
    w_u = float(w_ind.get("score_u") or 0.0)
    w_media = [
        e for e in recent_evs
        if any(k in (e.get("canonical_title") or "").lower() for k in ("перевал", "тоо-ашуу", "отмок", "лавин", "снегопад", "штормов"))
    ]
    if w_u <= -2.0 and not w_media:
        w_status, w_msg = "early_warning", "Опережающий сигнал датчика: ухудшение погоды до публикаций в СМИ"
    elif w_u <= -2.0 and w_media:
        w_status, w_msg = "confirmed", "Подтверждено датчиком Open-Meteo и СМИ"
    elif w_u == 0.0 and any(any(k in (e.get("canonical_title") or "").lower() for k in ("снегопад", "лавин", "штормов")) for e in w_media):
        w_status, w_msg = "mismatch", "Расхождение: в СМИ есть стихия, но Open-Meteo спокоен — проверьте актуальность"
    else:
        w_status, w_msg = "normal", "Штатно: расхождений по перевалам нет"
    checks.append({
        "sensor": "Погода (Open-Meteo)",
        "indicator_code": "weather_pass",
        "sensor_value": w_ind.get("value_display", "—"),
        "sensor_u": w_u,
        "media_count": len(w_media),
        "status": w_status,
        "message": w_msg,
    })

    # 2. Сейсмика (USGS)
    s_ind = ind_map.get("seismic_150km", {})
    s_u = float(s_ind.get("score_u") or 0.0)
    s_media = [
        e for e in recent_evs
        if any(k in (e.get("canonical_title") or "").lower() for k in ("землетрясен", "магнитуд", "подземн"))
    ]
    if s_u < 0.0 and not s_media:
        s_status, s_msg = "early_warning", "Опережающий сигнал USGS: сейсмика зафиксирована до публикаций в СМИ"
    elif s_u < 0.0 and s_media:
        s_status, s_msg = "confirmed", "Подтверждено USGS и СМИ"
    elif s_u == 0.0 and s_media:
        s_status, s_msg = "mismatch", "Расхождение: СМИ пишут о толчках, но USGS M≥4.0 в 150 км не фиксирует"
    else:
        s_status, s_msg = "normal", "Штатно: сейсмика в норме"
    checks.append({
        "sensor": "Сейсмика (USGS)",
        "indicator_code": "seismic_150km",
        "sensor_value": s_ind.get("value_display", "—"),
        "sensor_u": s_u,
        "media_count": len(s_media),
        "status": s_status,
        "message": s_msg,
    })

    # 3. Валюта (НБКР USD/KGS)
    u_ind = ind_map.get("usd_kgs", {})
    u_u = float(u_ind.get("score_u") or 0.0)
    u_media = [
        e for e in recent_evs
        if any(k in (e.get("canonical_title") or "").lower() for k in ("курс доллар", "курс сома", "нбкр", "usd", "валют"))
    ]
    if abs(u_u) >= 2.0 and not u_media:
        u_status, u_msg = "early_warning", "Опережающий сигнал НБКР: заметный сдвиг USD/KGS до публикаций в СМИ"
    elif abs(u_u) >= 2.0 and u_media:
        u_status, u_msg = "confirmed", "Подтверждено НБКР и СМИ"
    elif abs(u_u) < 2.0 and u_media:
        u_status, u_msg = "mismatch", "Расхождение: СМИ обсуждают курс, но USD/KGS в пределах 90-дневной нормы"
    else:
        u_status, u_msg = "normal", "Штатно: курс USD/KGS стабилен"
    checks.append({
        "sensor": "Курс USD/KGS (НБКР)",
        "indicator_code": "usd_kgs",
        "sensor_value": u_ind.get("value_display", "—"),
        "sensor_u": u_u,
        "media_count": len(u_media),
        "status": u_status,
        "message": u_msg,
    })

    return checks


def compute_inertia_forecast(
    news_events: List[NewsEvent],
    indicators: List[IndicatorSnapshot],
    as_of: datetime.date,
    cfg: EngineConfig,
    days: int = 7,
) -> List[Dict[str, Any]]:
    """Траектория I(t) и I_нов(t) на +1..+7 дней при отсутствии новых шоков."""
    forecast: List[Dict[str, Any]] = []
    for k in range(1, days + 1):
        d = as_of + datetime.timedelta(days=k)
        out = compute_index(news_events, indicators, d, cfg)
        forecast.append({
            "calc_date": d.isoformat(),
            "i_total": float(out["i_total"]),
            "i_nov": float(out["i_nov"]),
            "i_pok": float(out["i_pok"]),
            "zone": out["zone"],
        })
    return forecast
