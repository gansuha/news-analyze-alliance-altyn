"""
Слой хранения данных для системы расчёта индекса I(t) · «Альянс Алтын».
По умолчанию использует SQLite (app.db), но поддерживает переключение на PostgreSQL 16
через переменную окружения DATABASE_URL без изменения бизнес-логики.
"""
from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_SQLITE_PATH = BASE_DIR / "app.db"
DATABASE_URL = os.getenv("DATABASE_URL", f"sqlite:///{DEFAULT_SQLITE_PATH}")


def is_postgres(url: str = DATABASE_URL) -> bool:
    return url.startswith("postgresql://") or url.startswith("postgres://")


def _sqlite_path_from_url(url: str) -> str:
    if url.startswith("sqlite:///"):
        return url[len("sqlite:///"):]
    if url.startswith("sqlite://"):
        return url[len("sqlite://"):]
    return str(DEFAULT_SQLITE_PATH)


SQLITE_DDL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS raw_articles (
    article_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    url_hash        TEXT NOT NULL UNIQUE,
    source_name     TEXT NOT NULL,
    source_type     TEXT NOT NULL CHECK (source_type IN ('Официальный', 'СМИ', 'Агрегатор')),
    lang            TEXT NOT NULL DEFAULT 'ru',
    published_at    TEXT NOT NULL,
    fetched_at      TEXT NOT NULL DEFAULT (datetime('now')),
    url             TEXT NOT NULL,
    title           TEXT NOT NULL,
    lead_text       TEXT,
    body_text       TEXT,
    is_live         INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_raw_articles_pub ON raw_articles (published_at DESC);

CREATE TABLE IF NOT EXISTS indicator_timeseries (
    obs_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    indicator_code  TEXT NOT NULL CHECK (
                        indicator_code IN ('gold_usd', 'diesel_kgs', 'usd_kgs', 'tariff_ee', 'weather_pass', 'seismic_150km')
                    ),
    observed_date   TEXT NOT NULL,
    observed_at     TEXT NOT NULL,
    value_num       REAL,
    value_text      TEXT,
    rule_u          REAL,
    fetched_at      TEXT NOT NULL DEFAULT (datetime('now')),
    ttl_hours       INTEGER NOT NULL,
    is_live         INTEGER NOT NULL DEFAULT 0,
    UNIQUE (indicator_code, observed_date, is_live)
);
CREATE INDEX IF NOT EXISTS idx_ind_ts_lookup ON indicator_timeseries (indicator_code, observed_date DESC);

CREATE TABLE IF NOT EXISTS indicator_baselines (
    indicator_code  TEXT PRIMARY KEY,
    source_name     TEXT NOT NULL,
    mean_90         REAL NOT NULL DEFAULT 0.0,
    sigma_90        REAL NOT NULL DEFAULT 0.0,
    age_hours       REAL NOT NULL DEFAULT 1.0,
    value_text      TEXT
);

CREATE TABLE IF NOT EXISTS event_clusters (
    cluster_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    first_seen_at       TEXT NOT NULL,
    event_date          TEXT NOT NULL,
    canonical_title     TEXT NOT NULL,
    primary_source      TEXT NOT NULL,
    max_source_type     TEXT NOT NULL,
    source_count        INTEGER NOT NULL DEFAULT 1,
    status              TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'resolved', 'retracted')),
    resolved_date       TEXT,
    resolves_cluster_id INTEGER REFERENCES event_clusters(cluster_id),
    is_live         INTEGER NOT NULL DEFAULT 0,
    created_at          TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS cluster_articles (
    cluster_id  INTEGER NOT NULL REFERENCES event_clusters(cluster_id) ON DELETE CASCADE,
    article_id  INTEGER NOT NULL REFERENCES raw_articles(article_id) ON DELETE CASCADE,
    similarity  REAL NOT NULL,
    PRIMARY KEY (cluster_id, article_id)
);

CREATE TABLE IF NOT EXISTS event_scores (
    score_id             INTEGER PRIMARY KEY AUTOINCREMENT,
    cluster_id           INTEGER NOT NULL REFERENCES event_clusters(cluster_id) ON DELETE CASCADE,
    rules_version        TEXT NOT NULL,
    relevance_r          REAL NOT NULL CHECK (relevance_r BETWEEN 0 AND 1),
    cat_econ             INTEGER NOT NULL DEFAULT 0 CHECK (cat_econ BETWEEN 0 AND 5),
    cat_polit            INTEGER NOT NULL DEFAULT 0 CHECK (cat_polit BETWEEN 0 AND 5),
    cat_soc              INTEGER NOT NULL DEFAULT 0 CHECK (cat_soc BETWEEN 0 AND 5),
    cat_tech             INTEGER NOT NULL DEFAULT 0 CHECK (cat_tech BETWEEN 0 AND 5),
    cat_nat              INTEGER NOT NULL DEFAULT 0 CHECK (cat_nat BETWEEN 0 AND 5),
    sign_val             INTEGER NOT NULL DEFAULT 0 CHECK (sign_val IN (-1, 0, 1)),
    score_s              INTEGER NOT NULL DEFAULT 0 CHECK (score_s BETWEEN -5 AND 5),
    tone                 TEXT NOT NULL,
    horizon              TEXT NOT NULL DEFAULT 'обычный' CHECK (horizon IN ('обычный', 'долгосрочный')),
    covered_by_indicator INTEGER NOT NULL DEFAULT 0,
    departments          TEXT NOT NULL DEFAULT '[]',
    explanation          TEXT NOT NULL,
    llm_second_opinion_s INTEGER,
    needs_review         INTEGER NOT NULL DEFAULT 0,
    scored_at            TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (cluster_id, rules_version)
);

CREATE TABLE IF NOT EXISTS analyst_feedback (
    feedback_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    cluster_id       INTEGER NOT NULL REFERENCES event_clusters(cluster_id),
    analyst_login    TEXT NOT NULL,
    expected_rel     INTEGER NOT NULL,
    expected_s       INTEGER NOT NULL CHECK (expected_s BETWEEN -5 AND 5),
    expected_depts   TEXT DEFAULT '[]',
    comment          TEXT,
    created_at       TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS mart_index_daily (
    calc_date        TEXT PRIMARY KEY,
    rules_version    TEXT NOT NULL,
    s_nov_raw        REAL NOT NULL,
    i_nov            REAL NOT NULL,
    i_pok            REAL NOT NULL,
    i_total          REAL NOT NULL,
    zone             TEXT NOT NULL,
    alert_cnt_48h    INTEGER NOT NULL,
    risk_sum         REAL NOT NULL,
    opp_sum          REAL NOT NULL,
    attrib_delta     REAL NOT NULL,
    stale_api_cnt    INTEGER NOT NULL DEFAULT 0,
    updated_at       TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS mart_events_feed (
    calc_date        TEXT NOT NULL,
    cluster_id       INTEGER NOT NULL,
    event_date       TEXT NOT NULL,
    canonical_title  TEXT NOT NULL,
    score_s          INTEGER NOT NULL,
    tone             TEXT NOT NULL,
    impact_level     TEXT,
    departments_str  TEXT,
    status           TEXT NOT NULL,
    covered_by_ind   INTEGER NOT NULL,
    contrib_i        REAL NOT NULL,
    explanation      TEXT NOT NULL,
    needs_review     INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (calc_date, cluster_id)
);

CREATE TABLE IF NOT EXISTS mart_contributions (
    calc_date        TEXT NOT NULL,
    driver_type      TEXT NOT NULL CHECK (driver_type IN ('news', 'indicator')),
    driver_id        TEXT NOT NULL,
    driver_name      TEXT NOT NULL,
    contrib_i        REAL NOT NULL,
    abs_contrib      REAL NOT NULL,
    PRIMARY KEY (calc_date, driver_type, driver_id)
);

CREATE TABLE IF NOT EXISTS mart_indicators_status (
    calc_date        TEXT NOT NULL,
    indicator_code   TEXT NOT NULL,
    indicator_name   TEXT NOT NULL,
    value_display    TEXT NOT NULL,
    score_u          REAL NOT NULL,
    v_base           REAL NOT NULL,
    v_eff            REAL NOT NULL,
    age_hours        REAL NOT NULL,
    ttl_hours        INTEGER NOT NULL,
    is_stale         INTEGER NOT NULL,
    contrib_i        REAL NOT NULL,
    PRIMARY KEY (calc_date, indicator_code)
);

CREATE TABLE IF NOT EXISTS live_sync_log (
    sync_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    synced_at       TEXT NOT NULL DEFAULT (datetime('now')),
    news_fetched    INTEGER NOT NULL DEFAULT 0,
    news_relevant   INTEGER NOT NULL DEFAULT 0,
    api_ok          INTEGER NOT NULL DEFAULT 0,
    api_total       INTEGER NOT NULL DEFAULT 3,
    details_json    TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS sent_alerts (
    alert_key       TEXT PRIMARY KEY,
    sent_at         TEXT NOT NULL DEFAULT (datetime('now')),
    message_id      INTEGER
);
"""


class DBConnection:
    """Единая обёртка над SQLite и PostgreSQL (psycopg)."""

    def __init__(self, conn: Any, pg: bool):
        self._conn = conn
        self.pg = pg

    def _adapt_sql(self, sql: str) -> str:
        if self.pg:
            return sql.replace("?", "%s")
        return sql

    def execute(self, sql: str, params: Tuple[Any, ...] = ()) -> Any:
        cur = self._conn.cursor()
        cur.execute(self._adapt_sql(sql), params)
        return cur

    def fetchall(self, sql: str, params: Tuple[Any, ...] = ()) -> List[Dict[str, Any]]:
        cur = self.execute(sql, params)
        rows = cur.fetchall()
        if self.pg:
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, r)) for r in rows]
        return [dict(r) for r in rows]

    def fetchone(self, sql: str, params: Tuple[Any, ...] = ()) -> Optional[Dict[str, Any]]:
        cur = self.execute(sql, params)
        row = cur.fetchone()
        if row is None:
            return None
        if self.pg:
            cols = [d[0] for d in cur.description]
            return dict(zip(cols, row))
        return dict(row)

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()


@contextmanager
def get_db() -> Iterator[DBConnection]:
    if is_postgres():
        try:
            import psycopg  # type: ignore
            raw = psycopg.connect(DATABASE_URL)
        except ImportError:
            import psycopg2  # type: ignore
            raw = psycopg2.connect(DATABASE_URL)
        db = DBConnection(raw, pg=True)
        db.execute("SET search_path TO env_index, public")
    else:
        path = _sqlite_path_from_url(DATABASE_URL)
        raw = sqlite3.connect(path, check_same_thread=False)
        raw.row_factory = sqlite3.Row
        raw.execute("PRAGMA foreign_keys = ON")
        db = DBConnection(raw, pg=False)
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        raw.close()


def init_schema() -> None:
    if is_postgres():
        schema_path = BASE_DIR / "schema.sql"
        sql = schema_path.read_text(encoding="utf-8")
        with get_db() as db:
            cur = db._conn.cursor()
            cur.execute(sql)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS env_index.indicator_baselines (
                    indicator_code  VARCHAR(32) PRIMARY KEY,
                    source_name     VARCHAR(120) NOT NULL,
                    mean_90         DOUBLE PRECISION NOT NULL DEFAULT 0.0,
                    sigma_90        DOUBLE PRECISION NOT NULL DEFAULT 0.0,
                    age_hours       DOUBLE PRECISION NOT NULL DEFAULT 1.0,
                    value_text      TEXT
                )
            """)
    else:
        path = _sqlite_path_from_url(DATABASE_URL)
        conn = sqlite3.connect(path)
        conn.executescript(SQLITE_DDL)
        # Безопасная миграция существующей БД app.db
        for tbl in ("raw_articles", "event_clusters", "indicator_timeseries"):
            cols = [r[1] for r in conn.execute(f"PRAGMA table_info({tbl})").fetchall()]
            if "is_live" not in cols:
                conn.execute(f"ALTER TABLE {tbl} ADD COLUMN is_live INTEGER NOT NULL DEFAULT 0")
        conn.commit()
        conn.close()
