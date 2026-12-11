"""
Аналитическая лаборатория (analytics_lab.py) уровня Senior Data Analyst:
1) Анализ чувствительности (матрица 3x3 alpha x k_sat + сдвиг весов категорий ±20%)
2) Исторический бэктест на 4 стресс-эпизодах (окно 14 дней через index_engine.py)
3) Аудит качества данных и дрейфа оценок (Data Quality & Drift + Quality Gates)
"""
from __future__ import annotations

import datetime
from typing import Any, Dict, List, Optional

from db import DBConnection
from index_engine import EngineConfig, IndicatorSnapshot, NewsEvent, compute_index
from scorer import score_article


def run_sensitivity_analysis(
    events: List[NewsEvent],
    indicators: List[IndicatorSnapshot],
    calc_date: datetime.date,
    base_cfg: Optional[EngineConfig] = None,
    event_titles: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Анализ устойчивости к весам по сетке 3x3 (alpha x k_sat) и сдвигу весов категорий ±20%."""
    base_cfg = base_cfg or EngineConfig()
    alphas = [0.50, 0.60, 0.70]
    k_sats = [7.0, 9.0, 11.0]

    grid: List[Dict[str, Any]] = []
    top3_orders: List[List[int]] = []

    for a in alphas:
        for k in k_sats:
            cfg = EngineConfig(
                alpha=a,
                k_sat=k,
                r_thresh=base_cfg.r_thresh,
                max_window_days=base_cfg.max_window_days,
                long_horizon_t_half=base_cfg.long_horizon_t_half,
                cat_weights=dict(base_cfg.cat_weights),
                cat_t_half=dict(base_cfg.cat_t_half),
                src_trust=dict(base_cfg.src_trust),
            )
            out = compute_index(events, indicators, calc_date, cfg)
            grid.append({
                "alpha": a,
                "k_sat": k,
                "i_total": round(float(out["i_total"]), 4),
                "i_nov": round(float(out["i_nov"]), 4),
                "i_pok": round(float(out["i_pok"]), 4),
                "zone": out["zone"],
            })
            ranked = sorted(
                [(idx, r["contrib_i"]) for idx, r in enumerate(out["events"]) if r["contrib_i"] < 0],
                key=lambda x: x[1],
            )[:3]
            top3_orders.append([idx for idx, _ in ranked])

    i_vals = [cell["i_total"] for cell in grid]
    zones = [cell["zone"] for cell in grid]
    min_i = min(i_vals)
    max_i = max(i_vals)
    spread = round(max_i - min_i, 4)
    zone_stable = len(set(zones)) == 1
    top3_stable = len({tuple(o) for o in top3_orders}) <= 1

    # Базовый топ-3 рисков для отображения
    base_out = compute_index(events, indicators, calc_date, base_cfg)
    base_top3 = sorted(
        [
            {
                "title": (event_titles[idx] if event_titles and idx < len(event_titles) else f"Событие #{idx+1}"),
                "contrib_i": round(float(r["contrib_i"]), 3),
            }
            for idx, r in enumerate(base_out["events"])
            if r["contrib_i"] < 0
        ],
        key=lambda x: x["contrib_i"],
    )[:3]

    # Дополнительно: 2 прогона со сдвигом весов категорий (±20% на главную категорию 'polit' с перенормировкой на 1.0)
    category_shifts: List[Dict[str, Any]] = []
    main_cat = max(base_cfg.cat_weights.items(), key=lambda x: x[1])[0]
    for factor, label in ((0.80, f"{main_cat} −20%"), (1.20, f"{main_cat} +20%")):
        w_new = dict(base_cfg.cat_weights)
        w_new[main_cat] = w_new[main_cat] * factor
        w_sum = sum(w_new.values())
        w_norm = {k: v / w_sum for k, v in w_new.items()}
        cfg_shift = EngineConfig(
            alpha=base_cfg.alpha,
            k_sat=base_cfg.k_sat,
            r_thresh=base_cfg.r_thresh,
            max_window_days=base_cfg.max_window_days,
            long_horizon_t_half=base_cfg.long_horizon_t_half,
            cat_weights=w_norm,
            cat_t_half=dict(base_cfg.cat_t_half),
            src_trust=dict(base_cfg.src_trust),
        )
        out_s = compute_index(events, indicators, calc_date, cfg_shift)
        category_shifts.append({
            "shift": label,
            "i_total": round(float(out_s["i_total"]), 4),
            "zone": out_s["zone"],
        })

    return {
        "alphas": alphas,
        "k_sats": k_sats,
        "grid": grid,
        "min_i": round(min_i, 4),
        "max_i": round(max_i, 4),
        "spread": spread,
        "zone_stable": zone_stable,
        "dominant_zone": max(set(zones), key=zones.count),
        "top3_stable": top3_stable,
        "top3_risks": base_top3,
        "category_shifts": category_shifts,
    }


def _neutral_indicators() -> List[IndicatorSnapshot]:
    return [
        IndicatorSnapshot("gold_usd", "Цена золота", "zscore", 0.40, 1, 96, 1.0, 4100, 4100, 120, 25),
        IndicatorSnapshot("diesel_kgs", "Дизель", "zscore", 0.15, 1, 336, -1.0, 94, 94, 2, 1),
        IndicatorSnapshot("usd_kgs", "Курс USD/KGS", "zscore", 0.10, 1, 96, 0.5, 87.4, 87.4, 0.3, 0.25),
        IndicatorSnapshot("tariff_ee", "Тариф ЭЭ", "tariff_step", 0.10, 1, 2160, -1.0, 2.24, 2.24, 0, 0),
        IndicatorSnapshot("weather_pass", "Погода на перевалах", "rule", 0.15, 1, 6, rule_u=0.0),
        IndicatorSnapshot("seismic_150km", "Сейсмика (150 км)", "rule", 0.10, 1, 3, rule_u=0.0),
    ]


def run_historical_backtest() -> List[Dict[str, Any]]:
    """Прогон ядра на 4 типовых исторических стресс-сценариях (окно 14 дней)."""
    cfg = EngineConfig()
    d0 = datetime.date(2026, 12, 1)
    episodes: List[Dict[str, Any]] = []

    # Эпизод 1: Регуляторный шок (лицензия / закон о недрах), s = -5, Полит T½ = 21
    ev1 = [
        NewsEvent(
            event_date=d0,
            title="Приостановка лицензии на недропользование — проверка ГКПЭН",
            source_type="Официальный",
            R=1.0,
            cats={"econ": 0, "polit": 5, "soc": 0, "tech": 0, "nat": 0},
            sign=-1,
            n_sources=3,
        ),
        NewsEvent(
            event_date=d0,
            title="Поправки в закон о недрах и повышение роялти для золотодобытчиков",
            source_type="Официальный",
            R=1.0,
            cats={"econ": 4, "polit": 4, "soc": 0, "tech": 0, "nat": 0},
            sign=-1,
            n_sources=2,
        ),
    ]
    inds1 = _neutral_indicators()
    series1 = []
    alert0 = 0
    for day in range(14):
        out = compute_index(ev1, inds1, d0 + datetime.timedelta(days=day), cfg)
        if day == 0:
            alert0 = out["alert_48h"]
        series1.append({"day": day, "i_total": round(out["i_total"], 3), "i_nov": round(out["i_nov"], 3)})
    pass1 = (series1[0]["i_total"] <= -2.5) and (alert0 >= 1) and (series1[13]["i_total"] < -1.0)
    episodes.append({
        "id": "regulatory_shock",
        "title": "Эпизод 1: Регуляторный шок (лицензия / недра)",
        "status": "PASS" if pass1 else "FAIL",
        "peak_i": min(p["i_total"] for p in series1),
        "day14_i": series1[13]["i_total"],
        "series": series1,
        "summary": (
            f"День 0: I(t)={series1[0]['i_total']:+.2f}, алерт 48ч={alert0}. "
            f"На 14-й день (T½=21) риск сохраняет инерцию I(t)={series1[13]['i_total']:+.2f}."
        ),
    })

    # Эпизод 2: Зимняя блокада Тоо-Ашуу + снятие (resolved) на 3-й день
    ev2 = [
        NewsEvent(
            event_date=d0,
            title="Перевал Тоо-Ашуу закрыт для большегрузов — Минтранс",
            source_type="Официальный",
            R=0.7,
            cats={"econ": 0, "polit": 0, "soc": 0, "tech": 4, "nat": 0},
            sign=-1,
            n_sources=2,
            resolved_date=d0 + datetime.timedelta(days=3),
        )
    ]
    series2 = []
    for day in range(14):
        inds2 = _neutral_indicators()
        inds2[4].rule_u = -4.0 if day < 3 else 0.0
        out = compute_index(ev2, inds2, d0 + datetime.timedelta(days=day), cfg)
        series2.append({"day": day, "i_total": round(out["i_total"], 3), "i_nov": round(out["i_nov"], 3)})
    pass2 = (series2[0]["i_total"] < -1.0) and (series2[3]["i_nov"] == 0.0) and (series2[3]["i_total"] > -0.5)
    episodes.append({
        "id": "winter_blockade_resolved",
        "title": "Эпизод 2: Зимняя блокада Тоо-Ашуу + resolved",
        "status": "PASS" if pass2 else "FAIL",
        "peak_i": min(p["i_total"] for p in series2),
        "day14_i": series2[13]["i_total"],
        "series": series2,
        "summary": (
            f"День 0: провал до {series2[0]['i_total']:+.2f}; день 3 (resolved + погода 0): "
            f"мгновенный отскок до {series2[3]['i_total']:+.2f} (I_нов = {series2[3]['i_nov']:.2f})."
        ),
    })

    # Эпизод 3: Сырьевые ножницы (золото -15% + дизель +12%) без новостей
    inds3 = _neutral_indicators()
    inds3[0].x_cur = 4100.0 * 0.85  # -15%
    inds3[1].x_cur = 94.0 * 1.12    # +12%
    series3 = []
    for day in range(14):
        out = compute_index([], inds3, d0 + datetime.timedelta(days=day), cfg)
        series3.append({"day": day, "i_total": round(out["i_total"], 3), "i_nov": round(out["i_nov"], 3)})
    pass3 = series3[0]["i_total"] <= -1.0 and series3[0]["i_nov"] == 0.0
    episodes.append({
        "id": "commodity_scissors",
        "title": "Эпизод 3: Сырьевые ножницы (золото −15%, дизель +12%)",
        "status": "PASS" if pass3 else "FAIL",
        "peak_i": min(p["i_total"] for p in series3),
        "day14_i": series3[13]["i_total"],
        "series": series3,
        "summary": (
            f"При пустой ленте новостей I_пок тянет индекс до {series3[0]['i_total']:+.2f} "
            f"(зона «Внимание/Критично»)."
        ),
    })

    # Эпизод 4: Шум и ложные тревоги (5 новостей через scorer.score_article)
    noise_headlines = [
        "Спортсмен из Кыргызстана выиграл золото на полумарафоне в КНР",
        "В Таласе прошла спартакиада по борьбе, разыграли золото",
        "Минэнерго опровергло слухи о веерных отключениях электроэнергии",
        "ДТП и кража на окраине Таласа",
        "Налоговая проверка на АЗС Red Petroleum в Таласской области",
    ]
    ev4: List[NewsEvent] = []
    for h in noise_headlines:
        sc = score_article(h, event_date=d0)
        ev4.append(
            NewsEvent(
                event_date=d0,
                title=h,
                source_type="СМИ",
                R=sc["R"],
                cats=sc["cats"],
                sign=sc["sign"],
            )
        )
    inds4 = _neutral_indicators()
    series4 = []
    for day in range(14):
        out = compute_index(ev4, inds4, d0 + datetime.timedelta(days=day), cfg)
        series4.append({"day": day, "i_total": round(out["i_total"], 3), "i_nov": round(out["i_nov"], 3)})
    pass4 = all(p["i_nov"] == 0.0 for p in series4)
    episodes.append({
        "id": "noise_false_alarms",
        "title": "Эпизод 4: Шум и ложные тревоги (5 провокаций)",
        "status": "PASS" if pass4 else "FAIL",
        "peak_i": min(p["i_total"] for p in series4),
        "day14_i": series4[13]["i_total"],
        "series": series4,
        "summary": (
            f"Все 5 ложных триггеров (спорт, спартакиада, опровержение, ДТП, Red Petroleum) "
            f"отсеяны: I_нов = {series4[0]['i_nov']:.2f}."
        ),
    })

    return episodes


def run_data_quality_audit(db: DBConnection, mode: str = "demo", indicators: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """Мониторинг качества данных и дрейфа оценок (Data Quality & Drift)."""
    is_live = 1 if mode == "live" else 0
    articles = db.fetchall(
        "SELECT article_id, source_name, title, lead_text, body_text, published_at FROM raw_articles WHERE is_live = ?",
        (is_live,),
    )
    scores = db.fetchall(
        """
        SELECT c.cluster_id, c.canonical_title, c.primary_source, s.relevance_r, s.score_s
        FROM event_clusters c
        JOIN event_scores s ON s.cluster_id = c.cluster_id
        WHERE c.is_live = ?
        """,
        (is_live,),
    )

    total_art = len(articles)
    empty_lead_cnt = sum(1 for a in articles if not (a.get("lead_text") or "").strip())
    short_body_cnt = sum(1 for a in articles if len((a.get("body_text") or "").strip()) < 40)
    empty_lead_pct = round((empty_lead_cnt / total_art) * 100.0, 1) if total_art else 0.0
    short_body_pct = round((short_body_cnt / total_art) * 100.0, 1) if total_art else 0.0

    # Здоровье источников
    sources = {a.get("source_name") for a in articles if a.get("source_name")}
    silent_sources: List[str] = []
    if is_live:
        sync_row = db.fetchone("SELECT details_json FROM live_sync_log ORDER BY sync_id DESC LIMIT 1")
        if sync_row and sync_row.get("details_json"):
            import json
            try:
                det = json.loads(sync_row["details_json"])
                for r in det.get("rss_logs", []):
                    if r.get("status") != "ok":
                        silent_sources.append(r.get("source", "RSS"))
            except Exception:
                pass

    # Здоровье API (TTL)
    ind_list = indicators or []
    stale_inds = [i["indicator_code"] for i in ind_list if i.get("is_stale")]
    fresh_api_cnt = len(ind_list) - len(stale_inds)

    # Распределение оценок s от -5 до +5
    hist_s = {str(k): 0 for k in range(-5, 6)}
    relevant_rows = [r for r in scores if float(r.get("relevance_r") or 0.0) >= 0.30]
    noise_cnt = len(scores) - len(relevant_rows)
    ext5_rows = [r for r in relevant_rows if abs(int(r.get("score_s") or 0)) == 5]
    ext4_rows = [r for r in relevant_rows if abs(int(r.get("score_s") or 0)) >= 4]

    for r in scores:
        sv = str(int(r.get("score_s") or 0))
        if sv in hist_s:
            hist_s[sv] += 1

    n_rel = len(relevant_rows)
    ext5_pct = round((len(ext5_rows) / n_rel) * 100.0, 1) if n_rel else 0.0
    ext4_pct = round((len(ext4_rows) / n_rel) * 100.0, 1) if n_rel else 0.0
    noise_pct = round((noise_cnt / len(scores)) * 100.0, 1) if scores else 0.0

    # Quality Gates
    anomalies: List[Dict[str, Any]] = []
    warnings: List[str] = []

    if ext5_pct > 10.0:
        warnings.append(f"Доля экстремальных оценок |s|=5 среди релевантных: {ext5_pct}% (> 10%)")
        for r in ext5_rows[:5]:
            anomalies.append({
                "cluster_id": r["cluster_id"],
                "title": r["canonical_title"],
                "score_s": r["score_s"],
                "reason": "Экстремальный балл |s|=5 — проверьте калибровку триггеров",
            })

    for r in relevant_rows:
        low_t = (r.get("canonical_title") or "").lower()
        if any(w in low_t for w in ("открыт", "восстановлен")) and abs(int(r.get("score_s") or 0)) >= 3:
            msg = f"Новость со снятием ограничения («открыто/восстановлено») получила |s|={abs(int(r['score_s']))} ≥ 3"
            if msg not in warnings:
                warnings.append(msg)
            anomalies.append({
                "cluster_id": r["cluster_id"],
                "title": r["canonical_title"],
                "score_s": r["score_s"],
                "reason": "Снятие ограничения («открыто/восстановлено») не должно давать |s| ≥ 3",
            })

    if empty_lead_pct > 30.0:
        warnings.append(f"Доля новостей с пустым lead_text: {empty_lead_pct}% (> 30%)")

    if stale_inds:
        warnings.append(f"Устаревшие API (TTL): {', '.join(stale_inds)}")

    gate_status = "WARNING" if warnings else "OK"

    return {
        "mode": mode,
        "gate_status": gate_status,
        "warnings": warnings,
        "anomalies": anomalies[:8],
        "text_completeness": {
            "total_articles": total_art,
            "empty_lead_pct": empty_lead_pct,
            "short_body_pct": short_body_pct,
        },
        "source_health": {
            "active_sources": len(sources),
            "silent_sources": silent_sources,
        },
        "api_health": {
            "fresh_cnt": fresh_api_cnt,
            "total_cnt": len(ind_list),
            "stale_codes": stale_inds,
        },
        "score_distribution": {
            "total_clusters": len(scores),
            "relevant_count": n_rel,
            "noise_pct": noise_pct,
            "ext5_pct": ext5_pct,
            "ext4_pct": ext4_pct,
            "histogram": hist_s,
        },
    }
