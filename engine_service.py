"""
Сервисный слой расчёта витрин и симуляции поверх index_engine.py и rules_v1.yaml.
Вся математика Уровня 1 и Уровня 2 делегируется исключительно в index_engine.py.
"""
from __future__ import annotations

import datetime
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml

from db import DBConnection, get_db
from index_engine import EngineConfig, IndicatorSnapshot, NewsEvent, compute_index, evaluate_indicators

BASE_DIR = Path(__file__).resolve().parent
RULES_PATH = BASE_DIR / "rules_v1.yaml"


def load_rules() -> Dict[str, Any]:
    with RULES_PATH.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def build_engine_config(
    rules: Optional[Dict[str, Any]] = None,
    alpha_override: Optional[float] = None,
    k_sat_override: Optional[float] = None,
) -> EngineConfig:
    rules = rules or load_rules()
    gp = rules["global_params"]
    cats = rules["categories"]
    return EngineConfig(
        alpha=float(alpha_override if alpha_override is not None else gp["alpha"]),
        k_sat=float(k_sat_override if k_sat_override is not None else gp["k_saturation"]),
        r_thresh=float(gp["relevance_threshold"]),
        max_window_days=int(gp["max_window_days"]),
        long_horizon_t_half=int(gp["long_horizon_t_half"]),
        cat_weights={k: float(v["weight"]) for k, v in cats.items()},
        cat_t_half={k: int(v["t_half"]) for k, v in cats.items()},
        src_trust={k: float(v) for k, v in rules["source_trust"].items()},
    )


def tone_from_s(s: int) -> str:
    if s > 0:
        return "Возможность"
    if s < 0:
        return "Риск"
    return "Нейтрально"


def impact_level_from_s(s: int) -> str:
    a = abs(s)
    if a >= 5:
        return "Критический"
    if a == 4:
        return "Высокий"
    if a == 3:
        return "Средний"
    if a >= 1:
        return "Низкий"
    return "Нет влияния"


def _parse_date(val: Any) -> Optional[datetime.date]:
    if val is None:
        return None
    if isinstance(val, datetime.date) and not isinstance(val, datetime.datetime):
        return val
    if isinstance(val, datetime.datetime):
        return val.date()
    return datetime.date.fromisoformat(str(val)[:10])


def load_events_from_db(db: DBConnection, rules_version: str, is_live: int = 0) -> List[Dict[str, Any]]:
    rows = db.fetchall(
        """
        SELECT
            c.cluster_id,
            c.event_date,
            c.canonical_title,
            c.primary_source,
            c.max_source_type,
            c.source_count,
            c.status,
            c.resolved_date,
            c.is_live,
            s.relevance_r,
            s.cat_econ,
            s.cat_polit,
            s.cat_soc,
            s.cat_tech,
            s.cat_nat,
            s.sign_val,
            s.score_s,
            s.tone,
            s.horizon,
            s.covered_by_indicator,
            s.departments,
            s.explanation,
            s.needs_review
        FROM event_clusters c
        JOIN event_scores s ON s.cluster_id = c.cluster_id
        WHERE s.rules_version = ? AND c.is_live = ?
        ORDER BY c.event_date DESC, c.cluster_id ASC
        """,
        (rules_version, is_live),
    )
    return rows


def to_news_events(rows: List[Dict[str, Any]]) -> List[NewsEvent]:
    result: List[NewsEvent] = []
    for r in rows:
        ev_date = _parse_date(r["event_date"])
        res_date = _parse_date(r["resolved_date"])
        # Если статус manually переключён на 'resolved' без даты, закрываем с event_date (или вчерашней)
        if r["status"] == "resolved" and res_date is None:
            res_date = ev_date
        if r["status"] == "active":
            res_date = None

        result.append(
            NewsEvent(
                event_date=ev_date,  # type: ignore[arg-type]
                title=r["canonical_title"],
                source_type=r["max_source_type"],
                R=float(r["relevance_r"]),
                cats={
                    "econ": int(r["cat_econ"]),
                    "polit": int(r["cat_polit"]),
                    "soc": int(r["cat_soc"]),
                    "tech": int(r["cat_tech"]),
                    "nat": int(r["cat_nat"]),
                },
                sign=int(r["sign_val"]),
                n_sources=int(r["source_count"]),
                covered_by_indicator=bool(r["covered_by_indicator"]),
                horizon=r["horizon"] or "обычный",
                resolved_date=res_date,
            )
        )
    return result


def load_indicators_for_date(
    db: DBConnection,
    as_of: datetime.date,
    rules: Optional[Dict[str, Any]] = None,
    mode: str = "demo",
) -> Tuple[List[IndicatorSnapshot], Dict[str, Dict[str, Any]]]:
    rules = rules or load_rules()
    ind_cfg = rules["indicators"]
    baselines = {
        b["indicator_code"]: b
        for b in db.fetchall("SELECT * FROM indicator_baselines")
    }
    if mode == "live":
        ts_rows = {}
        for code in ind_cfg.keys():
            row_live = db.fetchone(
                "SELECT * FROM indicator_timeseries WHERE indicator_code = ? AND is_live = 1 ORDER BY observed_date DESC, obs_id DESC LIMIT 1",
                (code,),
            )
            if row_live:
                ts_rows[code] = row_live
            else:
                row_fb = db.fetchone(
                    "SELECT * FROM indicator_timeseries WHERE indicator_code = ? AND is_live = 0 ORDER BY observed_date DESC LIMIT 1",
                    (code,),
                )
                if row_fb:
                    ts_rows[code] = row_fb
    else:
        ts_rows = {
            t["indicator_code"]: t
            for t in db.fetchall(
                "SELECT * FROM indicator_timeseries WHERE observed_date = ? AND is_live = 0",
                (as_of.isoformat(),),
            )
        }

    snapshots: List[IndicatorSnapshot] = []
    meta: Dict[str, Dict[str, Any]] = {}
    now_utc = datetime.datetime.now(datetime.timezone.utc)

    for code, spec in ind_cfg.items():
        base = baselines.get(code, {})
        ts = ts_rows.get(code, {})
        mode_ind = spec["mode"]
        v_base = float(spec["v_base"])
        ttl_hours = float(ts.get("ttl_hours") or spec["ttl_hours"])
        if mode == "live":
            if ts.get("is_live") == 1 and ts.get("fetched_at"):
                try:
                    ft = datetime.datetime.fromisoformat(str(ts["fetched_at"]).replace("Z", "+00:00"))
                    if ft.tzinfo is None:
                        ft = ft.replace(tzinfo=datetime.timezone.utc)
                    age_hours = max(0.0, round((now_utc - ft).total_seconds() / 3600.0, 2))
                except Exception:
                    age_hours = 0.1
            else:
                # Старое значение из Excel-базы без свежего API: честный возраст с 2026-12-09 (или > TTL при реальной дате)
                obs_d = _parse_date(ts.get("observed_date")) or datetime.date(2026, 12, 9)
                age_hours = max(float(base.get("age_hours") or 1.0), abs((as_of - obs_d).days) * 24.0)
        else:
            age_hours = float(base.get("age_hours") if base.get("age_hours") is not None else 1.0)
        direction = float(spec.get("dir", 0.0))
        sigma_min = float(spec.get("sigma_min", 0.0))
        mean_90 = float(base.get("mean_90") or 0.0)
        sigma_90 = float(base.get("sigma_90") or 0.0)
        x_cur = float(ts.get("value_num") or 0.0)
        rule_u = float(ts.get("rule_u") or 0.0)

        if mode_ind == "rule":
            val_display = ts.get("value_text") or base.get("value_text") or f"u = {rule_u:+.1f}"
        elif code == "gold_usd":
            val_display = f"{x_cur:,.0f} $/унц".replace(",", " ")
        elif code == "diesel_kgs":
            val_display = f"{x_cur:.1f} сом/л"
        elif code == "usd_kgs":
            val_display = f"{x_cur:.2f} сом"
        elif code == "tariff_ee":
            val_display = f"{x_cur:.2f} сом/кВт·ч"
        else:
            val_display = str(x_cur)

        hist_list: Optional[List[float]] = None
        if mode_ind == "zscore":
            h_rows = db.fetchall(
                "SELECT value_num FROM indicator_timeseries WHERE indicator_code = ? AND is_live = 0 AND value_num IS NOT NULL AND observed_date <= ? ORDER BY observed_date ASC",
                (code, as_of.isoformat()),
            )
            if h_rows:
                hist_list = [float(r["value_num"]) for r in h_rows]

        snapshots.append(
            IndicatorSnapshot(
                code=code,
                name=spec["name"],
                mode=mode_ind,
                v_base=v_base,
                age_hours=age_hours,
                ttl_hours=ttl_hours,
                direction=direction,
                x_cur=x_cur,
                mean_90=mean_90,
                sigma_90=sigma_90,
                sigma_min=sigma_min,
                rule_u=rule_u,
                history=hist_list,
            )
        )
        meta[code] = {
            "source_name": base.get("source_name", "API"),
            "value_display": val_display,
            "v_base": v_base,
            "age_hours": age_hours,
            "ttl_hours": int(ttl_hours),
            "x_cur": x_cur,
            "mean_90": mean_90,
            "sigma_90": sigma_90,
            "rule_u": rule_u,
            "mode": mode_ind,
            "is_live_value": bool(ts.get("is_live") == 1),
        }

    return snapshots, meta


def recalculate_all_marts(db: DBConnection) -> List[str]:
    """Пересчитывает все витрины mart_* для всех дат из indicator_timeseries через index_engine."""
    rules = load_rules()
    rules_version = rules["version"]
    cfg = build_engine_config(rules)

    date_rows = db.fetchall(
        "SELECT DISTINCT observed_date FROM indicator_timeseries WHERE is_live = 0 ORDER BY observed_date ASC"
    )
    dates = [_parse_date(r["observed_date"]) for r in date_rows if r["observed_date"]]
    if not dates:
        return []

    ev_db_rows = load_events_from_db(db, rules_version, is_live=0)
    news_events = to_news_events(ev_db_rows)

    db.execute("DELETE FROM mart_index_daily")
    db.execute("DELETE FROM mart_events_feed")
    db.execute("DELETE FROM mart_contributions")
    db.execute("DELETE FROM mart_indicators_status")

    calculated_dates: List[str] = []
    for d in dates:
        assert d is not None
        d_str = d.isoformat()
        snapshots, ind_meta = load_indicators_for_date(db, d, rules)
        out = compute_index(news_events, snapshots, d, cfg)

        ev_contribs = [r["contrib_i"] for r in out["events"]]
        ind_contribs = [ir["contrib_i"] for ir in out["indicators"]]
        all_contribs = ev_contribs + ind_contribs
        risk_sum = sum(x for x in all_contribs if x < 0)
        opp_sum = sum(x for x in all_contribs if x > 0)
        stale_cnt = sum(1 for ir in out["indicators"] if ir["is_stale"])

        db.execute(
            """
            INSERT INTO mart_index_daily (
                calc_date, rules_version, s_nov_raw, i_nov, i_pok, i_total,
                zone, alert_cnt_48h, risk_sum, opp_sum, attrib_delta, stale_api_cnt
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                d_str,
                rules_version,
                out["S"],
                out["i_nov"],
                out["i_pok"],
                out["i_total"],
                out["zone"],
                out["alert_48h"],
                risk_sum,
                opp_sum,
                out["attrib_delta"],
                stale_cnt,
            ),
        )

        # Заполняем витрины событий, вкладов и индикаторов
        for raw_ev, ev_calc in zip(ev_db_rows, out["events"]):
            depts_raw = raw_ev["departments"]
            if isinstance(depts_raw, str):
                try:
                    depts_list = json.loads(depts_raw)
                except Exception:
                    depts_list = [depts_raw]
            else:
                depts_list = list(depts_raw or [])
            depts_str = "; ".join(depts_list)

            db.execute(
                """
                INSERT INTO mart_events_feed (
                    calc_date, cluster_id, event_date, canonical_title,
                    score_s, tone, impact_level, departments_str, status,
                    covered_by_ind, contrib_i, explanation, needs_review
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    d_str,
                    raw_ev["cluster_id"],
                    str(raw_ev["event_date"])[:10],
                    raw_ev["canonical_title"],
                    int(ev_calc["s"]),
                    tone_from_s(int(ev_calc["s"])),
                    impact_level_from_s(int(ev_calc["s"])),
                    depts_str,
                    raw_ev["status"],
                    1 if raw_ev["covered_by_indicator"] else 0,
                    ev_calc["contrib_i"],
                    raw_ev["explanation"],
                    1 if raw_ev["needs_review"] else 0,
                ),
            )

            db.execute(
                """
                INSERT INTO mart_contributions (
                    calc_date, driver_type, driver_id, driver_name, contrib_i, abs_contrib
                ) VALUES (?, 'news', ?, ?, ?, ?)
                """,
                (
                    d_str,
                    str(raw_ev["cluster_id"]),
                    raw_ev["canonical_title"],
                    ev_calc["contrib_i"],
                    abs(ev_calc["contrib_i"]),
                ),
            )

        for ir in out["indicators"]:
            code = ir["code"]
            m = ind_meta[code]
            db.execute(
                """
                INSERT INTO mart_indicators_status (
                    calc_date, indicator_code, indicator_name, value_display,
                    score_u, v_base, v_eff, age_hours, ttl_hours, is_stale, contrib_i
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    d_str,
                    code,
                    ir["name"],
                    m["value_display"],
                    ir["u"],
                    m["v_base"],
                    ir["v_eff"],
                    m["age_hours"],
                    m["ttl_hours"],
                    1 if ir["is_stale"] else 0,
                    ir["contrib_i"],
                ),
            )
            db.execute(
                """
                INSERT INTO mart_contributions (
                    calc_date, driver_type, driver_id, driver_name, contrib_i, abs_contrib
                ) VALUES (?, 'indicator', ?, ?, ?, ?)
                """,
                (
                    d_str,
                    code,
                    ir["name"],
                    ir["contrib_i"],
                    abs(ir["contrib_i"]),
                ),
            )

        calculated_dates.append(d_str)

    return calculated_dates


def compare_stat_modes(
    snapshots: List[IndicatorSnapshot],
    cfg: EngineConfig,
    i_nov: float,
) -> Dict[str, Any]:
    """Сравнение classic (Mean/Std) vs robust (Median/MAD) по показателям и итогу I(t)."""
    ipok_c, rows_c = evaluate_indicators(snapshots, cfg, stat_mode="classic")
    ipok_r, rows_r = evaluate_indicators(snapshots, cfg, stat_mode="robust")
    itot_c = cfg.alpha * i_nov + (1.0 - cfg.alpha) * ipok_c
    itot_r = cfg.alpha * i_nov + (1.0 - cfg.alpha) * ipok_r

    snap_map = {s.code: s for s in snapshots}
    by_code_r = {r["code"]: r for r in rows_r}
    rows = []
    for rc in rows_c:
        code = rc["code"]
        rr = by_code_r[code]
        sp = snap_map[code]
        if sp.mode != "zscore":
            continue
        rows.append({
            "code": code,
            "name": rc["name"],
            "x_cur": sp.x_cur,
            "sigma_min": sp.sigma_min,
            "classic": {
                "center": round(float(rc["center"]), 3),
                "sigma_eff": round(float(rc["sigma_eff"]), 3),
                "z": round(float(rc["z"]), 3),
                "u": round(float(rc["u"]), 3),
                "floor_active": sp.sigma_90 < sp.sigma_min,
            },
            "robust": {
                "center": round(float(rr["center"]), 3),
                "sigma_eff": round(float(rr["sigma_eff"]), 3),
                "z": round(float(rr["z"]), 3),
                "u": round(float(rr["u"]), 3),
                "floor_active": float(rr["sigma_eff"]) <= sp.sigma_min + 1e-9,
            },
        })

    return {
        "classic": {"i_pok": round(ipok_c, 4), "i_total": round(itot_c, 4)},
        "robust": {"i_pok": round(ipok_r, 4), "i_total": round(itot_r, 4)},
        "delta_i": round(itot_r - itot_c, 4),
        "indicators": rows,
    }


def compute_live_dashboard(db: DBConnection, stat_mode: str = "classic") -> Dict[str, Any]:
    """Расчёт текущего Live-среза через index_engine.py без порчи demo-витрин."""
    rules = load_rules()
    rules_version = rules["version"]
    cfg = build_engine_config(rules)
    as_of = datetime.date.today()

    ev_db_rows = load_events_from_db(db, rules_version, is_live=1)
    news_events = to_news_events(ev_db_rows)
    snapshots, ind_meta = load_indicators_for_date(db, as_of, rules, mode="live")
    out = compute_index(news_events, snapshots, as_of, cfg, stat_mode=stat_mode)

    all_contribs = [r["contrib_i"] for r in out["events"]] + [ir["contrib_i"] for ir in out["indicators"]]
    risk_sum = sum(x for x in all_contribs if x < 0)
    opp_sum = sum(x for x in all_contribs if x > 0)
    stale_cnt = sum(1 for ir in out["indicators"] if ir["is_stale"])

    top_events_raw = []
    dept_loads: Dict[str, float] = {}
    events_enriched = []

    for raw_ev, ev_calc in zip(ev_db_rows, out["events"]):
        try:
            depts_list = json.loads(raw_ev.get("departments") or "[]")
        except Exception:
            depts_list = []
        depts_str = "; ".join(depts_list)
        for d in depts_list:
            dept_loads[d] = dept_loads.get(d, 0.0) + float(ev_calc["contrib_i"])

        item = {
            "cluster_id": raw_ev["cluster_id"],
            "event_date": str(raw_ev["event_date"])[:10],
            "canonical_title": raw_ev["canonical_title"],
            "score_s": int(ev_calc["s"]),
            "tone": tone_from_s(int(ev_calc["s"])),
            "impact_level": impact_level_from_s(int(ev_calc["s"])),
            "departments_str": depts_str,
            "departments": depts_list,
            "status": raw_ev["status"],
            "covered_by_ind": 1 if raw_ev["covered_by_indicator"] else 0,
            "covered_by_indicator": bool(raw_ev["covered_by_indicator"]),
            "contrib_i": ev_calc["contrib_i"],
            "abs_contrib": abs(ev_calc["contrib_i"]),
            "explanation": raw_ev["explanation"],
            "primary_source": raw_ev["primary_source"],
            "max_source_type": raw_ev["max_source_type"],
            "source_count": raw_ev["source_count"],
            "relevance_r": raw_ev["relevance_r"],
            "horizon": raw_ev["horizon"],
        }
        events_enriched.append(item)
        if abs(ev_calc["contrib_i"]) > 0:
            top_events_raw.append(item)

    top_events = sorted(top_events_raw, key=lambda x: x["abs_contrib"], reverse=True)[:6]

    indicators = []
    for ir in out["indicators"]:
        m = ind_meta[ir["code"]]
        indicators.append(
            {
                "indicator_code": ir["code"],
                "indicator_name": ir["name"],
                "value_display": m["value_display"],
                "score_u": ir["u"],
                "v_base": m["v_base"],
                "v_eff": ir["v_eff"],
                "age_hours": m["age_hours"],
                "ttl_hours": m["ttl_hours"],
                "is_stale": 1 if ir["is_stale"] else 0,
                "contrib_i": ir["contrib_i"],
                "source_name": m["source_name"],
                "mean_90": m["mean_90"],
                "sigma_90": m["sigma_90"],
                "value_num": m["x_cur"] if m["mode"] != "rule" else None,
                "rule_u": m["rule_u"] if m["mode"] == "rule" else None,
                "is_live_value": m["is_live_value"],
            }
        )

    history_30d = db.fetchall(
        "SELECT calc_date, i_total, i_nov, i_pok, s_nov_raw, zone, alert_cnt_48h, stale_api_cnt FROM mart_index_daily ORDER BY calc_date ASC"
    )
    last_sync = db.fetchone("SELECT * FROM live_sync_log ORDER BY sync_id DESC LIMIT 1")
    if last_sync and last_sync.get("details_json"):
        try:
            last_sync["details"] = json.loads(last_sync["details_json"])
        except Exception:
            last_sync["details"] = {}

    return {
        "mode": "live",
        "calc_date": as_of.isoformat(),
        "rules_version": rules_version,
        "alpha": cfg.alpha,
        "k_sat": cfg.k_sat,
        "i_total": float(out["i_total"]),
        "i_nov": float(out["i_nov"]),
        "i_pok": float(out["i_pok"]),
        "s_nov_raw": float(out["S"]),
        "zone": out["zone"],
        "alert_48h": int(out["alert_48h"]),
        "alert_cnt_48h": int(out["alert_48h"]),
        "risk_sum": float(risk_sum),
        "opp_sum": float(opp_sum),
        "attrib_delta": float(out["attrib_delta"]),
        "stale_api_cnt": stale_cnt,
        "fresh_api_cnt": len(indicators) - stale_cnt,
        "total_api_cnt": len(indicators),
        "top_events": top_events,
        "indicators": indicators,
        "history_30d": history_30d,
        "departments": sorted(dept_loads.keys()),
        "department_loads": [
            {"department": k, "load": v}
            for k, v in sorted(dept_loads.items(), key=lambda x: x[1])
        ],
        "events_enriched": events_enriched,
        "last_sync": last_sync,
    }


def run_simulation(
    overrides: Dict[str, Any],
    as_of: Optional[datetime.date] = None,
    mode: str = "demo",
    stat_mode: str = "classic",
) -> Dict[str, Any]:
    """What-If симуляция через index_engine.py без изменения БД."""
    rules = load_rules()
    rules_version = rules["version"]
    cfg = build_engine_config(
        rules,
        alpha_override=overrides.get("alpha"),
        k_sat_override=overrides.get("k_sat"),
    )

    with get_db() as db:
        if as_of is None:
            if mode == "live":
                as_of = datetime.date.today()
            else:
                row = db.fetchone("SELECT MAX(calc_date) AS max_d FROM mart_index_daily")
                as_of = _parse_date(row["max_d"]) if row and row["max_d"] else datetime.date(2026, 12, 9)
        assert as_of is not None

        ev_db_rows = load_events_from_db(db, rules_version, is_live=1 if mode == "live" else 0)
        news_events = to_news_events(ev_db_rows)
        snapshots, ind_meta = load_indicators_for_date(db, as_of, rules, mode=mode)

    age_map: Dict[str, float] = overrides.get("age_hours") or {}
    for snap in snapshots:
        code = snap.code
        if code in overrides and overrides[code] is not None:
            val = float(overrides[code])
            if snap.mode == "rule":
                snap.rule_u = val
                ind_meta[code]["value_display"] = f"u = {val:+.1f} (симуляция)"
            else:
                snap.x_cur = val
                if code == "gold_usd":
                    ind_meta[code]["value_display"] = f"{val:,.0f} $/унц".replace(",", " ")
                elif code == "diesel_kgs":
                    ind_meta[code]["value_display"] = f"{val:.1f} сом/л"
                elif code == "usd_kgs":
                    ind_meta[code]["value_display"] = f"{val:.2f} сом"
                elif code == "tariff_ee":
                    ind_meta[code]["value_display"] = f"{val:.2f} сом/кВт·ч"

        if code in age_map and age_map[code] is not None:
            snap.age_hours = float(age_map[code])
            ind_meta[code]["age_hours"] = snap.age_hours

    out = compute_index(news_events, snapshots, as_of, cfg, stat_mode=stat_mode)
    all_contribs = [r["contrib_i"] for r in out["events"]] + [ir["contrib_i"] for ir in out["indicators"]]
    risk_sum = sum(x for x in all_contribs if x < 0)
    opp_sum = sum(x for x in all_contribs if x > 0)
    stale_cnt = sum(1 for ir in out["indicators"] if ir["is_stale"])

    ind_list = []
    for ir in out["indicators"]:
        m = ind_meta[ir["code"]]
        ind_list.append(
            {
                "indicator_code": ir["code"],
                "indicator_name": ir["name"],
                "value_display": m["value_display"],
                "score_u": ir["u"],
                "v_base": m["v_base"],
                "v_eff": ir["v_eff"],
                "age_hours": m["age_hours"],
                "ttl_hours": m["ttl_hours"],
                "is_stale": ir["is_stale"],
                "contrib_i": ir["contrib_i"],
            }
        )

    return {
        "calc_date": as_of.isoformat(),
        "alpha": cfg.alpha,
        "k_sat": cfg.k_sat,
        "s_nov_raw": out["S"],
        "i_nov": out["i_nov"],
        "i_pok": out["i_pok"],
        "i_total": out["i_total"],
        "zone": out["zone"],
        "alert_48h": out["alert_48h"],
        "risk_sum": risk_sum,
        "opp_sum": opp_sum,
        "attrib_delta": out["attrib_delta"],
        "stale_api_cnt": stale_cnt,
        "indicators": ind_list,
    }
