"""
FastAPI бэкенд для системы расчёта индекса влияния внешней среды I(t) · «Альянс Алтын».
Использует index_engine.py как единственный источник правды для всей математики.
"""
from __future__ import annotations

import asyncio
import datetime
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from analytics_lab import (
    run_data_quality_audit,
    run_historical_backtest,
    run_sensitivity_analysis,
)
from collectors import collect_all_live
from db import get_db
from engine_service import (
    _parse_date,
    build_engine_config,
    compare_stat_modes,
    compute_live_dashboard,
    load_events_from_db,
    load_indicators_for_date,
    load_rules,
    recalculate_all_marts,
    run_simulation,
    to_news_events,
)
from index_engine import compute_index
from intelligence import (
    compute_inertia_forecast,
    cross_check_sensors_vs_media,
    detect_compound_risks,
)
from scorer import score_article
from seed import seed_database
from telegram_bot import (
    dispatch_alerts_for_dashboard,
    get_telegram_status,
    save_telegram_config,
    send_test_alert,
    telegram_polling_loop,
)

BASE_DIR = Path(__file__).resolve().parent


async def _auto_sync_loop():
    while True:
        await asyncio.sleep(1800)
        try:
            sync_live_once()
        except Exception:
            pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    seed_database(force=False)
    tasks = [asyncio.create_task(telegram_polling_loop())]
    if os.getenv("AUTO_SYNC", "false").lower() == "true":
        tasks.append(asyncio.create_task(_auto_sync_loop()))
    try:
        yield
    finally:
        for t in tasks:
            t.cancel()


app = FastAPI(
    title="Индекс I(t) — Альянс Алтын",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------------------
# Pydantic-схемы запросов
# ---------------------------------------------------------------------------
class SimulateRequest(BaseModel):
    gold_usd: Optional[float] = None
    diesel_kgs: Optional[float] = None
    usd_kgs: Optional[float] = None
    tariff_ee: Optional[float] = None
    weather_pass: Optional[float] = None
    seismic_150km: Optional[float] = None
    age_hours: Optional[Dict[str, float]] = None
    alpha: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    k_sat: Optional[float] = Field(default=None, gt=0.0)
    calc_date: Optional[str] = None
    mode: str = "demo"
    stat_mode: str = Field(default="classic", pattern="^(classic|robust)$")


class ManualIndicatorRequest(BaseModel):
    indicator_code: str = Field(pattern="^(gold_usd|diesel_kgs|tariff_ee)$")
    value_num: float


class TelegramConfigRequest(BaseModel):
    token: str
    chat_id: str


class TelegramTestRequest(BaseModel):
    mode: str = "demo"


class TestHeadlineRequest(BaseModel):
    title: str
    trigger: Optional[str] = None


class StatusPatchRequest(BaseModel):
    status: Optional[str] = Field(default=None, pattern="^(active|resolved)$")


class FeedbackRequest(BaseModel):
    cluster_id: int
    analyst_login: str = "analyst"
    expected_rel: bool = True
    expected_s: int = Field(ge=-5, le=5)
    expected_depts: List[str] = Field(default_factory=list)
    comment: Optional[str] = None


# ---------------------------------------------------------------------------
# Вспомогательные функции
# ---------------------------------------------------------------------------
def _resolve_calc_date(db: Any, date_str: Optional[str]) -> str:
    if date_str:
        return date_str
    row = db.fetchone("SELECT MAX(calc_date) AS max_d FROM mart_index_daily")
    if not row or not row["max_d"]:
        raise HTTPException(status_code=404, detail="Витрины пусты. Запустите seed.py.")
    return str(row["max_d"])[:10]


# ---------------------------------------------------------------------------
# Эндпоинты
# ---------------------------------------------------------------------------
@app.get("/")
def serve_index():
    index_path = BASE_DIR / "index.html"
    if not index_path.exists():
        raise HTTPException(status_code=404, detail="index.html не найден")
    return FileResponse(index_path)


@app.get("/api/dashboard")
def get_dashboard(
    mode: str = Query(default="demo", pattern="^(demo|live)$"),
    stat_mode: str = Query(default="classic", pattern="^(classic|robust)$"),
    date: Optional[str] = Query(default=None, description="Дата среза YYYY-MM-DD"),
):
    rules = load_rules()
    with get_db() as db:
        if mode == "live":
            res = compute_live_dashboard(db, stat_mode=stat_mode)
            res.pop("events_enriched", None)
            as_of = _parse_date(res["calc_date"]) or datetime.date.today()
            ev_db_rows = load_events_from_db(db, rules["version"], is_live=1)
            snapshots, _ = load_indicators_for_date(db, as_of, rules, mode="live")
            cfg = build_engine_config(rules)
            res["stat_mode"] = stat_mode
            res["stat_comparison"] = compare_stat_modes(snapshots, cfg, res["i_nov"])
            res["compound_risks"] = detect_compound_risks(ev_db_rows, res["indicators"], as_of)
            res["sensor_cross_checks"] = cross_check_sensors_vs_media(ev_db_rows, res["indicators"], as_of)
            res["forecast_7d"] = compute_inertia_forecast(to_news_events(ev_db_rows), snapshots, as_of, cfg, days=7)
            return res

        calc_date = _resolve_calc_date(db, date)
        kpi = db.fetchone("SELECT * FROM mart_index_daily WHERE calc_date = ?", (calc_date,))
        if not kpi:
            raise HTTPException(status_code=404, detail=f"Нет расчёта за дату {calc_date}")

        top_events = db.fetchall(
            """
            SELECT
                c.driver_id AS cluster_id,
                f.event_date,
                f.canonical_title,
                f.score_s,
                f.tone,
                f.impact_level,
                f.departments_str,
                f.status,
                f.covered_by_ind,
                c.contrib_i,
                c.abs_contrib
            FROM mart_contributions c
            JOIN mart_events_feed f
              ON f.calc_date = c.calc_date AND CAST(f.cluster_id AS TEXT) = c.driver_id
            WHERE c.calc_date = ? AND c.driver_type = 'news' AND c.abs_contrib > 0
            ORDER BY c.abs_contrib DESC
            LIMIT 6
            """,
            (calc_date,),
        )

        indicators = db.fetchall(
            """
            SELECT
                s.*,
                b.source_name,
                b.mean_90,
                b.sigma_90,
                ts.value_num,
                ts.rule_u
            FROM mart_indicators_status s
            LEFT JOIN indicator_baselines b ON b.indicator_code = s.indicator_code
            LEFT JOIN indicator_timeseries ts
              ON ts.indicator_code = s.indicator_code AND ts.observed_date = s.calc_date AND ts.is_live = 0
            WHERE s.calc_date = ?
            ORDER BY s.v_base DESC, s.indicator_code ASC
            """,
            (calc_date,),
        )

        history_30d = db.fetchall(
            """
            SELECT calc_date, i_total, i_nov, i_pok, s_nov_raw, zone, alert_cnt_48h, stale_api_cnt
            FROM mart_index_daily
            ORDER BY calc_date ASC
            """
        )

        all_feed = db.fetchall(
            "SELECT departments_str, contrib_i, score_s, status FROM mart_events_feed WHERE calc_date = ?",
            (calc_date,),
        )
        dept_loads: Dict[str, float] = {}
        for row in all_feed:
            depts = [d.strip() for d in (row["departments_str"] or "").split(";") if d.strip()]
            for d in depts:
                dept_loads[d] = dept_loads.get(d, 0.0) + float(row["contrib_i"])

        total_api_cnt = len(indicators)
        stale_api_cnt = int(kpi["stale_api_cnt"])
        fresh_api_cnt = total_api_cnt - stale_api_cnt

        as_of = _parse_date(calc_date) or datetime.date(2026, 12, 9)
        ev_db_rows = load_events_from_db(db, rules["version"], is_live=0)
        snapshots, _ = load_indicators_for_date(db, as_of, rules, mode="demo")
        cfg = build_engine_config(rules)
        news_events = to_news_events(ev_db_rows)
        stat_comparison = compare_stat_modes(snapshots, cfg, float(kpi["i_nov"]))

        i_total_val = float(kpi["i_total"])
        i_pok_val = float(kpi["i_pok"])
        zone_val = kpi["zone"]
        attrib_delta_val = float(kpi["attrib_delta"])
        risk_sum_val = float(kpi["risk_sum"])
        opp_sum_val = float(kpi["opp_sum"])

        if stat_mode == "robust":
            rob_out = compute_index(news_events, snapshots, as_of, cfg, stat_mode="robust")
            i_total_val = float(rob_out["i_total"])
            i_pok_val = float(rob_out["i_pok"])
            zone_val = rob_out["zone"]
            attrib_delta_val = float(rob_out["attrib_delta"])
            all_c = [r["contrib_i"] for r in rob_out["events"]] + [ir["contrib_i"] for ir in rob_out["indicators"]]
            risk_sum_val = sum(x for x in all_c if x < 0)
            opp_sum_val = sum(x for x in all_c if x > 0)
            rob_by_code = {ir["code"]: ir for ir in rob_out["indicators"]}
            for ind in indicators:
                ir = rob_by_code.get(ind["indicator_code"])
                if ir:
                    ind["score_u"] = ir["u"]
                    ind["contrib_i"] = ir["contrib_i"]

        compound_risks = detect_compound_risks(ev_db_rows, indicators, as_of)
        sensor_cross_checks = cross_check_sensors_vs_media(ev_db_rows, indicators, as_of)
        forecast_7d = compute_inertia_forecast(news_events, snapshots, as_of, cfg, days=7)

        return {
            "mode": "demo",
            "stat_mode": stat_mode,
            "calc_date": calc_date,
            "rules_version": kpi["rules_version"],
            "alpha": float(rules["global_params"]["alpha"]),
            "k_sat": float(rules["global_params"]["k_saturation"]),
            "i_total": i_total_val,
            "i_nov": float(kpi["i_nov"]),
            "i_pok": i_pok_val,
            "s_nov_raw": float(kpi["s_nov_raw"]),
            "zone": zone_val,
            "alert_48h": int(kpi["alert_cnt_48h"]),
            "alert_cnt_48h": int(kpi["alert_cnt_48h"]),
            "risk_sum": risk_sum_val,
            "opp_sum": opp_sum_val,
            "attrib_delta": attrib_delta_val,
            "stale_api_cnt": stale_api_cnt,
            "fresh_api_cnt": fresh_api_cnt,
            "total_api_cnt": total_api_cnt,
            "stat_comparison": stat_comparison,
            "top_events": top_events,
            "indicators": indicators,
            "history_30d": history_30d,
            "forecast_7d": forecast_7d,
            "compound_risks": compound_risks,
            "sensor_cross_checks": sensor_cross_checks,
            "departments": sorted(dept_loads.keys()),
            "department_loads": [
                {"department": k, "load": v}
                for k, v in sorted(dept_loads.items(), key=lambda x: x[1])
            ],
        }


@app.get("/api/events")
def get_events(
    mode: str = Query(default="demo", pattern="^(demo|live)$"),
    date: Optional[str] = Query(default=None),
    department: Optional[str] = Query(default=None),
    tone: Optional[str] = Query(default=None),
    status: Optional[str] = Query(default=None),
    covered_by_indicator: Optional[bool] = Query(default=None),
):
    with get_db() as db:
        if mode == "live":
            live_data = compute_live_dashboard(db)
            calc_date = live_data["calc_date"]
            rows = live_data["events_enriched"]
        else:
            calc_date = _resolve_calc_date(db, date)
            rows = db.fetchall(
                """
                SELECT
                    f.*,
                    c.primary_source,
                    c.max_source_type,
                    c.source_count,
                    c.resolved_date,
                    s.relevance_r,
                    s.horizon,
                    s.departments AS departments_json
                FROM mart_events_feed f
                JOIN event_clusters c ON c.cluster_id = f.cluster_id
                JOIN event_scores s ON s.cluster_id = f.cluster_id
                WHERE f.calc_date = ? AND c.is_live = 0
                ORDER BY ABS(f.contrib_i) DESC, f.event_date DESC, f.cluster_id ASC
                """,
                (calc_date,),
            )

    filtered = []
    for r in rows:
        if "departments" in r and isinstance(r["departments"], list):
            depts = r["departments"]
        else:
            try:
                depts = json.loads(r.get("departments_json") or "[]")
            except Exception:
                depts = [d.strip() for d in (r.get("departments_str") or "").split(";") if d.strip()]

        if department and department not in depts:
            continue
        if tone and r["tone"] != tone:
            continue
        if status and r["status"] != status:
            continue
        if covered_by_indicator is not None and bool(r.get("covered_by_ind", r.get("covered_by_indicator"))) != covered_by_indicator:
            continue

        r["departments"] = depts
        r["covered_by_indicator"] = bool(r.get("covered_by_ind", r.get("covered_by_indicator")))
        filtered.append(r)

    return {
        "mode": mode,
        "calc_date": calc_date,
        "count": len(filtered),
        "events": filtered,
    }


@app.post("/api/simulate")
def simulate_what_if(req: SimulateRequest):
    as_of = datetime.date.fromisoformat(req.calc_date) if req.calc_date else None
    overrides = req.model_dump(exclude={"calc_date", "mode", "stat_mode"}, exclude_none=True)
    return run_simulation(overrides, as_of=as_of, mode=req.mode, stat_mode=req.stat_mode)


@app.post("/api/test-headline")
def test_headline(req: TestHeadlineRequest):
    title = req.title.strip()
    if not title:
        raise HTTPException(status_code=400, detail="Заголовок не должен быть пустым")
    return score_article(title)


def sync_live_once() -> Dict[str, Any]:
    """Синхронизация Live-данных: collectors.py -> scorer.py -> DB -> index_engine.py."""
    collected = collect_all_live()
    rules = load_rules()
    rules_version = rules["version"]
    ind_cfg = rules["indicators"]
    now_iso = collected["fetched_at"]
    today_str = datetime.date.today().isoformat()

    news_fetched = len(collected["news_clusters"])
    news_relevant = 0
    scored_preview: List[Dict[str, Any]] = []

    with get_db() as db:
        # Обновляем live-новости (перезаписываем текущий live-пул или добавляем новые)
        db.execute("DELETE FROM event_clusters WHERE is_live = 1")
        db.execute("DELETE FROM raw_articles WHERE is_live = 1")

        for cl in collected["news_clusters"]:
            pub_dt = cl["published_at"]
            ev_date = pub_dt.date() if isinstance(pub_dt, datetime.datetime) else datetime.date.today()
            scored = score_article(
                title=cl["title"],
                lead_text=cl.get("lead_text", ""),
                body_text=cl.get("body_text", ""),
                source_type=cl["source_type"],
                n_sources=cl["n_sources"],
                event_date=ev_date,
            )
            if not scored["passed_threshold"]:
                continue

            news_relevant += 1
            scored_preview.append({
                "title": cl["title"],
                "source": cl["source_name"],
                "R": scored["R"],
                "s": scored["s"],
                "tone": scored["tone"],
                "departments": scored["departments"],
            })

            db.execute(
                """
                INSERT INTO raw_articles (
                    url_hash, source_name, source_type, lang, published_at,
                    fetched_at, url, title, lead_text, body_text, is_live
                ) VALUES (?, ?, ?, 'ru', ?, ?, ?, ?, ?, ?, 1)
                """,
                (
                    cl["url_hash"],
                    cl["source_name"],
                    cl["source_type"],
                    pub_dt.isoformat(),
                    now_iso,
                    cl["url"],
                    cl["title"],
                    cl.get("lead_text", ""),
                    cl.get("body_text", ""),
                ),
            )
            art_row = db.fetchone("SELECT article_id FROM raw_articles WHERE url_hash = ?", (cl["url_hash"],))
            article_id = art_row["article_id"]  # type: ignore[index]

            db.execute(
                """
                INSERT INTO event_clusters (
                    first_seen_at, event_date, canonical_title, primary_source,
                    max_source_type, source_count, status, is_live
                ) VALUES (?, ?, ?, ?, ?, ?, 'active', 1)
                """,
                (
                    pub_dt.isoformat(),
                    ev_date.isoformat(),
                    cl["title"],
                    cl["source_name"],
                    cl["source_type"],
                    cl["n_sources"],
                ),
            )
            cl_row = db.fetchone("SELECT MAX(cluster_id) AS cid FROM event_clusters")
            cluster_id = cl_row["cid"]  # type: ignore[index]

            db.execute(
                "INSERT INTO cluster_articles (cluster_id, article_id, similarity) VALUES (?, ?, 1.0)",
                (cluster_id, article_id),
            )
            db.execute(
                """
                INSERT INTO event_scores (
                    cluster_id, rules_version, relevance_r,
                    cat_econ, cat_polit, cat_soc, cat_tech, cat_nat,
                    sign_val, score_s, tone, horizon, covered_by_indicator,
                    departments, explanation, needs_review
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                """,
                (
                    cluster_id,
                    rules_version,
                    scored["R"],
                    scored["cats"]["econ"],
                    scored["cats"]["polit"],
                    scored["cats"]["soc"],
                    scored["cats"]["tech"],
                    scored["cats"]["nat"],
                    scored["sign"],
                    scored["s"],
                    scored["tone"],
                    scored["horizon"],
                    1 if scored["covered_by_indicator"] else 0,
                    json.dumps(scored["departments"], ensure_ascii=False),
                    scored["explanation"],
                ),
            )

        # Обновляем открытые API показатели
        api_ok = 0
        for api_res in collected["api_results"]:
            if api_res.get("status") != "ok":
                continue
            api_ok += 1
            code = api_res["code"]
            ttl_hours = int(ind_cfg[code]["ttl_hours"])
            db.execute(
                "DELETE FROM indicator_timeseries WHERE indicator_code = ? AND observed_date = ? AND is_live = 1",
                (code, today_str),
            )
            db.execute(
                """
                INSERT INTO indicator_timeseries (
                    indicator_code, observed_date, observed_at,
                    value_num, value_text, rule_u, fetched_at, ttl_hours, is_live
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)
                """,
                (
                    code,
                    today_str,
                    now_iso,
                    api_res.get("value_num"),
                    api_res.get("value_text"),
                    api_res.get("rule_u"),
                    now_iso,
                    ttl_hours,
                ),
            )

        details = {
            "rss_logs": collected["rss_logs"],
            "api_results": collected["api_results"],
            "scored_preview": scored_preview[:15],
        }
        db.execute(
            """
            INSERT INTO live_sync_log (
                synced_at, news_fetched, news_relevant, api_ok, api_total, details_json
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                now_iso,
                news_fetched,
                news_relevant,
                api_ok,
                len(collected["api_results"]),
                json.dumps(details, ensure_ascii=False),
            ),
        )
        live_dash = compute_live_dashboard(db)
        ev_enriched = live_dash.pop("events_enriched", [])
        as_of = _parse_date(live_dash["calc_date"]) or datetime.date.today()
        ev_db_rows = load_events_from_db(db, rules_version, is_live=1)
        snapshots, _ = load_indicators_for_date(db, as_of, rules, mode="live")
        cfg = build_engine_config(rules)
        live_dash["compound_risks"] = detect_compound_risks(ev_db_rows, live_dash["indicators"], as_of)
        live_dash["sensor_cross_checks"] = cross_check_sensors_vs_media(ev_db_rows, live_dash["indicators"], as_of)
        live_dash["forecast_7d"] = compute_inertia_forecast(to_news_events(ev_db_rows), snapshots, as_of, cfg, days=7)

    alerts_sent = dispatch_alerts_for_dashboard(live_dash, ev_enriched)

    return {
        "synced_at": now_iso,
        "news_fetched": news_fetched,
        "news_relevant": news_relevant,
        "api_ok": api_ok,
        "api_total": len(collected["api_results"]),
        "alerts_sent": len(alerts_sent),
        "rss_logs": collected["rss_logs"],
        "api_results": collected["api_results"],
        "scored_preview": scored_preview,
        "dashboard": live_dash,
    }


@app.post("/api/sync-live")
def sync_live_endpoint():
    return sync_live_once()


@app.post("/api/indicators/manual")
def update_manual_indicator(req: ManualIndicatorRequest):
    rules = load_rules()
    ttl_hours = int(rules["indicators"][req.indicator_code]["ttl_hours"])
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    today_str = datetime.date.today().isoformat()
    with get_db() as db:
        db.execute(
            "DELETE FROM indicator_timeseries WHERE indicator_code = ? AND observed_date = ? AND is_live = 1",
            (req.indicator_code, today_str),
        )
        db.execute(
            """
            INSERT INTO indicator_timeseries (
                indicator_code, observed_date, observed_at,
                value_num, value_text, rule_u, fetched_at, ttl_hours, is_live
            ) VALUES (?, ?, ?, ?, NULL, NULL, ?, ?, 1)
            """,
            (req.indicator_code, today_str, now_iso, req.value_num, now_iso, ttl_hours),
        )
        live_dash = compute_live_dashboard(db)
        live_dash.pop("events_enriched", None)
    return {"status": "updated", "indicator_code": req.indicator_code, "dashboard": live_dash}


@app.patch("/api/events/{cluster_id}/status")
def patch_event_status(cluster_id: int, req: Optional[StatusPatchRequest] = None):
    with get_db() as db:
        row = db.fetchone("SELECT * FROM event_clusters WHERE cluster_id = ?", (cluster_id,))
        if not row:
            raise HTTPException(status_code=404, detail=f"Событие {cluster_id} не найдено")

        current_status = row["status"]
        new_status = req.status if (req and req.status) else ("resolved" if current_status == "active" else "active")

        latest_row = db.fetchone("SELECT MAX(observed_date) AS max_d FROM indicator_timeseries")
        latest_date = str(latest_row["max_d"])[:10] if latest_row and latest_row["max_d"] else "2026-12-09"
        resolved_date = latest_date if new_status == "resolved" else None

        db.execute(
            "UPDATE event_clusters SET status = ?, resolved_date = ? WHERE cluster_id = ?",
            (new_status, resolved_date, cluster_id),
        )
        if row.get("is_live") == 1:
            kpi = compute_live_dashboard(db)
            kpi.pop("events_enriched", None)
        else:
            recalculate_all_marts(db)
            kpi = db.fetchone("SELECT * FROM mart_index_daily WHERE calc_date = ?", (latest_date,))

    return {
        "cluster_id": cluster_id,
        "status": new_status,
        "resolved_date": resolved_date,
        "dashboard_kpi": kpi,
    }


@app.get("/api/feedback")
def list_feedback():
    with get_db() as db:
        rows = db.fetchall(
            """
            SELECT f.*, c.canonical_title
            FROM analyst_feedback f
            LEFT JOIN event_clusters c ON c.cluster_id = f.cluster_id
            ORDER BY f.feedback_id DESC
            """
        )
    for r in rows:
        try:
            r["expected_depts"] = json.loads(r.get("expected_depts") or "[]")
        except Exception:
            r["expected_depts"] = []
    return {"feedback_list": rows}


@app.post("/api/feedback")
def submit_feedback(req: FeedbackRequest):
    with get_db() as db:
        ev = db.fetchone("SELECT cluster_id FROM event_clusters WHERE cluster_id = ?", (req.cluster_id,))
        if not ev:
            raise HTTPException(status_code=404, detail=f"Событие {req.cluster_id} не найдено")

        db.execute(
            """
            INSERT INTO analyst_feedback (
                cluster_id, analyst_login, expected_rel, expected_s, expected_depts, comment
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                req.cluster_id,
                req.analyst_login,
                1 if req.expected_rel else 0,
                req.expected_s,
                json.dumps(req.expected_depts, ensure_ascii=False),
                req.comment or "",
            ),
        )
        rows = db.fetchall(
            """
            SELECT f.*, c.canonical_title
            FROM analyst_feedback f
            LEFT JOIN event_clusters c ON c.cluster_id = f.cluster_id
            ORDER BY f.feedback_id DESC
            """
        )
    for r in rows:
        try:
            r["expected_depts"] = json.loads(r.get("expected_depts") or "[]")
        except Exception:
            r["expected_depts"] = []
    return {"status": "saved", "feedback_list": rows}


def _pick_preview_event(mode: str):
    dash = get_dashboard(mode=mode, date=None)
    evs = get_events(mode=mode, date=None, department=None, tone=None, status="active", covered_by_indicator=None)["events"]
    high = [e for e in evs if abs(int(e.get("score_s") or 0)) >= 4]
    ev = high[0] if high else (evs[0] if evs else None)
    return ev, dash["i_total"], dash["zone"]


@app.get("/api/telegram/status")
def telegram_status_endpoint(mode: str = Query(default="demo", pattern="^(demo|live)$")):
    ev, i_total, zone = _pick_preview_event(mode)
    return get_telegram_status(ev, i_total, zone)


@app.post("/api/telegram/config")
def telegram_config_endpoint(req: TelegramConfigRequest):
    return save_telegram_config(req.token, req.chat_id)


@app.post("/api/telegram/test")
def telegram_test_endpoint(req: TelegramTestRequest):
    ev, i_total, zone = _pick_preview_event(req.mode)
    return send_test_alert(ev, i_total, zone)


@app.get("/api/analytics/lab")
def analytics_lab_endpoint(mode: str = Query(default="demo", pattern="^(demo|live)$")):
    rules = load_rules()
    cfg = build_engine_config(rules)
    with get_db() as db:
        if mode == "live":
            dash = compute_live_dashboard(db)
            as_of = _parse_date(dash["calc_date"]) or datetime.date.today()
            ev_db_rows = load_events_from_db(db, rules["version"], is_live=1)
            snapshots, _ = load_indicators_for_date(db, as_of, rules, mode="live")
            indicators = dash["indicators"]
            i_nov = float(dash["i_nov"])
        else:
            calc_date = _resolve_calc_date(db, None)
            as_of = _parse_date(calc_date) or datetime.date(2026, 12, 9)
            kpi = db.fetchone("SELECT i_nov FROM mart_index_daily WHERE calc_date = ?", (calc_date,))
            i_nov = float(kpi["i_nov"]) if kpi else 0.0
            ev_db_rows = load_events_from_db(db, rules["version"], is_live=0)
            snapshots, _ = load_indicators_for_date(db, as_of, rules, mode="demo")
            indicators = db.fetchall("SELECT * FROM mart_indicators_status WHERE calc_date = ?", (calc_date,))

        news_events = to_news_events(ev_db_rows)
        titles = [r["canonical_title"] for r in ev_db_rows]

        stat_comparison = compare_stat_modes(snapshots, cfg, i_nov)
        sensitivity = run_sensitivity_analysis(news_events, snapshots, as_of, cfg, event_titles=titles)
        backtest = run_historical_backtest()
        data_quality = run_data_quality_audit(db, mode=mode, indicators=indicators)

    return {
        "mode": mode,
        "calc_date": as_of.isoformat(),
        "stat_comparison": stat_comparison,
        "sensitivity": sensitivity,
        "backtest": backtest,
        "data_quality": data_quality,
    }
