"""
Seed-скрипт для начального наполнения БД из Concept_AllianceAltyn_v2_final.xlsx (или Concept_AllianceAltyn_v2.xlsx).
Загружает 20 новостей и 30-дневную историю показателей (10.11–09.12.2026),
затем пересчитывает все витрины mart_* через index_engine.py.
"""
from __future__ import annotations

import datetime
import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import openpyxl

from db import get_db, init_schema
from engine_service import build_engine_config, load_rules, recalculate_all_marts, tone_from_s
from index_engine import NewsEvent, evaluate_event

BASE_DIR = Path(__file__).resolve().parent


def find_excel_path() -> Path:
    for name in ("Concept_AllianceAltyn_v2_final.xlsx", "Concept_AllianceAltyn_v2.xlsx"):
        p = BASE_DIR / name
        if p.exists():
            return p
    raise FileNotFoundError("Не найден файл Concept_AllianceAltyn_v2_final.xlsx или Concept_AllianceAltyn_v2.xlsx")


def _to_date(val: Any) -> Optional[datetime.date]:
    if val is None:
        return None
    if isinstance(val, datetime.datetime):
        return val.date()
    if isinstance(val, datetime.date):
        return val
    return datetime.date.fromisoformat(str(val)[:10])


def seed_database(force: bool = True) -> Dict[str, Any]:
    init_schema()
    rules = load_rules()
    rules_version = rules["version"]
    cfg = build_engine_config(rules)

    with get_db() as db:
        if not force:
            cnt_row = db.fetchone("SELECT COUNT(*) AS cnt FROM event_clusters")
            if cnt_row and int(cnt_row["cnt"]) > 0:
                return {"seeded": False, "reason": "already_populated"}

        excel_path = find_excel_path()
        wb = openpyxl.load_workbook(excel_path, data_only=True)

        # Очистка перед повторным засевом
        for tbl in (
            "mart_index_daily",
            "mart_events_feed",
            "mart_contributions",
            "mart_indicators_status",
            "analyst_feedback",
            "event_scores",
            "cluster_articles",
            "event_clusters",
            "raw_articles",
            "indicator_timeseries",
            "indicator_baselines",
        ):
            db.execute(f"DELETE FROM {tbl}")

        # 1. Лист «5 Лента»: 20 реальных новостей
        ws5 = wb["5 Лента"]
        events_count = 0
        for r in range(5, ws5.max_row + 1):
            dt_val = ws5.cell(r, 1).value
            title = ws5.cell(r, 4).value
            if not dt_val or not title:
                continue

            ev_date = _to_date(dt_val)
            assert ev_date is not None
            source_name = str(ws5.cell(r, 2).value or "СМИ").strip()
            source_type = str(ws5.cell(r, 3).value or "СМИ").strip()
            r_val = float(ws5.cell(r, 7).value or 0.0)
            cats = {
                "econ": int(ws5.cell(r, 8).value or 0),
                "polit": int(ws5.cell(r, 9).value or 0),
                "soc": int(ws5.cell(r, 10).value or 0),
                "tech": int(ws5.cell(r, 11).value or 0),
                "nat": int(ws5.cell(r, 12).value or 0),
            }
            sign_val = int(ws5.cell(r, 13).value or 0)
            explanation = str(ws5.cell(r, 17).value or "").strip()
            depts_raw = str(ws5.cell(r, 18).value or "").strip()
            depts_list = [d.strip() for d in depts_raw.split(";") if d.strip()]
            n_sources = int(ws5.cell(r, 19).value or 1)
            covered = str(ws5.cell(r, 20).value or "").strip().lower() == "да"
            horizon = str(ws5.cell(r, 21).value or "обычный").strip()
            if horizon not in ("обычный", "долгосрочный"):
                horizon = "обычный"
            res_date = _to_date(ws5.cell(r, 22).value)
            status = "resolved" if res_date is not None else "active"

            url = f"https://news.alliance-altyn.local/articles/{r}"
            url_hash = hashlib.sha256(f"{ev_date.isoformat()}|{source_name}|{title}".encode("utf-8")).hexdigest()
            pub_ts = f"{ev_date.isoformat()}T09:00:00Z"

            db.execute(
                """
                INSERT INTO raw_articles (url_hash, source_name, source_type, lang, published_at, url, title)
                VALUES (?, ?, ?, 'ru', ?, ?, ?)
                """,
                (url_hash, source_name, source_type, pub_ts, url, str(title).strip()),
            )
            art_row = db.fetchone("SELECT article_id FROM raw_articles WHERE url_hash = ?", (url_hash,))
            article_id = art_row["article_id"]  # type: ignore[index]

            db.execute(
                """
                INSERT INTO event_clusters (
                    first_seen_at, event_date, canonical_title, primary_source,
                    max_source_type, source_count, status, resolved_date
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    pub_ts,
                    ev_date.isoformat(),
                    str(title).strip(),
                    source_name,
                    source_type,
                    n_sources,
                    status,
                    res_date.isoformat() if res_date else None,
                ),
            )
            cl_row = db.fetchone("SELECT MAX(cluster_id) AS cid FROM event_clusters")
            cluster_id = cl_row["cid"]  # type: ignore[index]

            db.execute(
                "INSERT INTO cluster_articles (cluster_id, article_id, similarity) VALUES (?, ?, 1.0)",
                (cluster_id, article_id),
            )

            ev_obj = NewsEvent(
                event_date=ev_date,
                title=str(title).strip(),
                source_type=source_type,
                R=r_val,
                cats=cats,
                sign=sign_val,
                n_sources=n_sources,
                covered_by_indicator=covered,
                horizon=horizon,
                resolved_date=res_date,
            )
            ev_eval = evaluate_event(ev_obj, ev_date, cfg)
            s_val = int(ev_eval["s"])
            tone = tone_from_s(s_val)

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
                    r_val,
                    cats["econ"],
                    cats["polit"],
                    cats["soc"],
                    cats["tech"],
                    cats["nat"],
                    sign_val,
                    s_val,
                    tone,
                    horizon,
                    1 if covered else 0,
                    json.dumps(depts_list, ensure_ascii=False),
                    explanation,
                ),
            )
            events_count += 1

        # 2. Лист «6 Формулы»: базовые параметры и срез на 2026-12-09
        ws6 = wb["6 Формулы"]
        row_to_code = {
            29: "gold_usd",
            30: "diesel_kgs",
            31: "usd_kgs",
            32: "tariff_ee",
            33: "weather_pass",
            34: "seismic_150km",
        }
        latest_from_f6: Dict[str, Dict[str, Any]] = {}
        for r, code in row_to_code.items():
            source_name = str(ws6.cell(r, 2).value or "API").strip()
            x_raw = ws6.cell(r, 5).value
            mean_90 = ws6.cell(r, 6).value
            sigma_90 = ws6.cell(r, 7).value
            age_hours = float(ws6.cell(r, 10).value or 1.0)
            rule_u_raw = ws6.cell(r, 13).value

            is_rule = code in ("weather_pass", "seismic_150km")
            mean_num = 0.0 if (mean_90 is None or isinstance(mean_90, str)) else float(mean_90)
            sigma_num = 0.0 if (sigma_90 is None or isinstance(sigma_90, str)) else float(sigma_90)
            val_text = str(x_raw).strip() if is_rule and x_raw is not None else None
            val_num = None if is_rule else float(x_raw or 0.0)
            rule_u = float(rule_u_raw or 0.0) if is_rule else None

            db.execute(
                """
                INSERT INTO indicator_baselines (indicator_code, source_name, mean_90, sigma_90, age_hours, value_text)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (code, source_name, mean_num, sigma_num, age_hours, val_text),
            )
            latest_from_f6[code] = {
                "value_num": val_num,
                "value_text": val_text,
                "rule_u": rule_u,
            }

        # 3. Лист «6б История показателей»: 30 дней (10.11–09.12.2026)
        ws6b = wb["6б История показателей"]
        ind_cfg = rules["indicators"]
        col_to_code = {
            2: "gold_usd",
            3: "diesel_kgs",
            4: "usd_kgs",
            5: "tariff_ee",
            6: "weather_pass",
            7: "seismic_150km",
        }
        days_count = 0
        for r in range(5, ws6b.max_row + 1):
            dt_val = ws6b.cell(r, 1).value
            if not dt_val:
                continue
            obs_date = _to_date(dt_val)
            assert obs_date is not None
            obs_ts = f"{obs_date.isoformat()}T12:00:00Z"

            for col, code in col_to_code.items():
                ttl_hours = int(ind_cfg[code]["ttl_hours"])
                cell_val = ws6b.cell(r, col).value
                is_rule = code in ("weather_pass", "seismic_150km")

                if cell_val is None:
                    # Последняя строка (2026-12-09) ссылается на лист «6 Формулы»
                    fb = latest_from_f6[code]
                    val_num = fb["value_num"]
                    val_text = fb["value_text"]
                    rule_u = fb["rule_u"]
                else:
                    if is_rule:
                        val_num = None
                        rule_u = float(cell_val)
                        val_text = latest_from_f6[code]["value_text"] if obs_date == datetime.date(2026, 12, 9) else f"u = {rule_u:+.0f}"
                    else:
                        val_num = float(cell_val)
                        val_text = None
                        rule_u = None

                db.execute(
                    """
                    INSERT INTO indicator_timeseries (
                        indicator_code, observed_date, observed_at,
                        value_num, value_text, rule_u, ttl_hours
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (code, obs_date.isoformat(), obs_ts, val_num, val_text, rule_u, ttl_hours),
                )
            days_count += 1

        # 4. Материализация всех 4 витрин через index_engine.py
        calc_dates = recalculate_all_marts(db)

    return {
        "seeded": True,
        "events_count": events_count,
        "days_count": days_count,
        "marts_dates": len(calc_dates),
        "latest_date": calc_dates[-1] if calc_dates else None,
    }


if __name__ == "__main__":
    res = seed_database(force=True)
    print("Seed result:", res)
