-- ============================================================================
-- PostgreSQL 16 Schema: Система расчёта индекса внешней среды I(t)
-- Заказчик: «Альянс Алтын» | Контракт ядра и витрин для Power BI (DirectQuery)
-- ============================================================================

CREATE SCHEMA IF NOT EXISTS env_index;
SET search_path TO env_index, public;

-- 1. Слой сырых данных (Collectors)
CREATE TABLE IF NOT EXISTS raw_articles (
    article_id      BIGSERIAL PRIMARY KEY,
    url_hash        CHAR(64) NOT NULL UNIQUE,
    source_name     VARCHAR(120) NOT NULL,
    source_type     VARCHAR(32) NOT NULL CHECK (source_type IN ('Официальный', 'СМИ', 'Агрегатор')),
    lang            VARCHAR(8) NOT NULL DEFAULT 'ru',
    published_at    TIMESTAMPTZ NOT NULL,
    fetched_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    url             TEXT NOT NULL,
    title           TEXT NOT NULL,
    lead_text       TEXT,
    body_text       TEXT
);
CREATE INDEX IF NOT EXISTS idx_raw_articles_pub ON raw_articles (published_at DESC);

CREATE TABLE IF NOT EXISTS indicator_timeseries (
    obs_id          BIGSERIAL PRIMARY KEY,
    indicator_code  VARCHAR(32) NOT NULL CHECK (
                        indicator_code IN ('gold_usd', 'diesel_kgs', 'usd_kgs', 'tariff_ee', 'weather_pass', 'seismic_150km')
                    ),
    observed_date   DATE NOT NULL,
    observed_at     TIMESTAMPTZ NOT NULL,
    value_num       DOUBLE PRECISION,
    value_text      TEXT,
    rule_u          DOUBLE PRECISION, -- заполняется для rule-based метрик (погода, сейсмика)
    fetched_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    ttl_hours       INTEGER NOT NULL,
    UNIQUE (indicator_code, observed_date)
);
CREATE INDEX IF NOT EXISTS idx_ind_ts_lookup ON indicator_timeseries (indicator_code, observed_date DESC);

-- 2. Слой NLP и кластеризации (окно 72 ч, RU+KG)
CREATE TABLE IF NOT EXISTS event_clusters (
    cluster_id          BIGSERIAL PRIMARY KEY,
    first_seen_at       TIMESTAMPTZ NOT NULL,
    event_date          DATE NOT NULL,
    canonical_title     TEXT NOT NULL,
    primary_source      VARCHAR(120) NOT NULL,
    max_source_type     VARCHAR(32) NOT NULL,
    source_count        INTEGER NOT NULL DEFAULT 1,
    status              VARCHAR(16) NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'resolved', 'retracted')),
    resolved_date       DATE,
    resolves_cluster_id BIGINT REFERENCES event_clusters(cluster_id),
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS cluster_articles (
    cluster_id  BIGINT NOT NULL REFERENCES event_clusters(cluster_id) ON DELETE CASCADE,
    article_id  BIGINT NOT NULL REFERENCES raw_articles(article_id) ON DELETE CASCADE,
    similarity  DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (cluster_id, article_id)
);

-- 3. Слой оценки Уровня 1 (версионируется через rules_version)
CREATE TABLE IF NOT EXISTS event_scores (
    score_id             BIGSERIAL PRIMARY KEY,
    cluster_id           BIGINT NOT NULL REFERENCES event_clusters(cluster_id) ON DELETE CASCADE,
    rules_version        VARCHAR(32) NOT NULL,
    relevance_r          DOUBLE PRECISION NOT NULL CHECK (relevance_r BETWEEN 0 AND 1),
    cat_econ             SMALLINT NOT NULL DEFAULT 0 CHECK (cat_econ BETWEEN 0 AND 5),
    cat_polit            SMALLINT NOT NULL DEFAULT 0 CHECK (cat_polit BETWEEN 0 AND 5),
    cat_soc              SMALLINT NOT NULL DEFAULT 0 CHECK (cat_soc BETWEEN 0 AND 5),
    cat_tech             SMALLINT NOT NULL DEFAULT 0 CHECK (cat_tech BETWEEN 0 AND 5),
    cat_nat              SMALLINT NOT NULL DEFAULT 0 CHECK (cat_nat BETWEEN 0 AND 5),
    sign_val             SMALLINT NOT NULL DEFAULT 0 CHECK (sign_val IN (-1, 0, 1)),
    score_s              SMALLINT NOT NULL DEFAULT 0 CHECK (score_s BETWEEN -5 AND 5),
    tone                 VARCHAR(16) NOT NULL,
    horizon              VARCHAR(16) NOT NULL DEFAULT 'обычный' CHECK (horizon IN ('обычный', 'долгосрочный')),
    covered_by_indicator BOOLEAN NOT NULL DEFAULT FALSE,
    departments          TEXT[] NOT NULL DEFAULT '{}',
    explanation          TEXT NOT NULL,
    llm_second_opinion_s SMALLINT,
    needs_review         BOOLEAN NOT NULL DEFAULT FALSE,
    scored_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (cluster_id, rules_version)
);

-- 4. Контур обратной связи аналитиков (кнопка «Оценка неверна»)
CREATE TABLE IF NOT EXISTS analyst_feedback (
    feedback_id      BIGSERIAL PRIMARY KEY,
    cluster_id       BIGINT NOT NULL REFERENCES event_clusters(cluster_id),
    analyst_login    VARCHAR(64) NOT NULL,
    expected_rel     BOOLEAN NOT NULL,
    expected_s       SMALLINT NOT NULL CHECK (expected_s BETWEEN -5 AND 5),
    expected_depts   TEXT[],
    comment          TEXT,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 5. Материализуемые витрины для Power BI (DirectQuery) и Веб-интерфейса
CREATE TABLE IF NOT EXISTS mart_index_daily (
    calc_date        DATE PRIMARY KEY,
    rules_version    VARCHAR(32) NOT NULL,
    s_nov_raw        DOUBLE PRECISION NOT NULL,
    i_nov            DOUBLE PRECISION NOT NULL,
    i_pok            DOUBLE PRECISION NOT NULL,
    i_total          DOUBLE PRECISION NOT NULL,
    zone             VARCHAR(40) NOT NULL,
    alert_cnt_48h    INTEGER NOT NULL,
    risk_sum         DOUBLE PRECISION NOT NULL,
    opp_sum          DOUBLE PRECISION NOT NULL,
    attrib_delta     DOUBLE PRECISION NOT NULL, -- контроль = 0.000000
    stale_api_cnt    INTEGER NOT NULL DEFAULT 0,
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS mart_events_feed (
    calc_date        DATE NOT NULL,
    cluster_id       BIGINT NOT NULL,
    event_date       DATE NOT NULL,
    canonical_title  TEXT NOT NULL,
    score_s          SMALLINT NOT NULL,
    tone             VARCHAR(16) NOT NULL,
    impact_level     VARCHAR(40),
    departments_str  TEXT,
    status           VARCHAR(16) NOT NULL,
    covered_by_ind   BOOLEAN NOT NULL,
    contrib_i        DOUBLE PRECISION NOT NULL,
    explanation      TEXT NOT NULL,
    needs_review     BOOLEAN NOT NULL DEFAULT FALSE,
    PRIMARY KEY (calc_date, cluster_id)
);

CREATE TABLE IF NOT EXISTS mart_contributions (
    calc_date        DATE NOT NULL,
    driver_type      VARCHAR(16) NOT NULL CHECK (driver_type IN ('news', 'indicator')),
    driver_id        VARCHAR(64) NOT NULL,
    driver_name      TEXT NOT NULL,
    contrib_i        DOUBLE PRECISION NOT NULL,
    abs_contrib      DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (calc_date, driver_type, driver_id)
);

CREATE TABLE IF NOT EXISTS mart_indicators_status (
    calc_date        DATE NOT NULL,
    indicator_code   VARCHAR(32) NOT NULL,
    indicator_name   TEXT NOT NULL,
    value_display    TEXT NOT NULL,
    score_u          DOUBLE PRECISION NOT NULL,
    v_base           DOUBLE PRECISION NOT NULL,
    v_eff            DOUBLE PRECISION NOT NULL,
    age_hours        DOUBLE PRECISION NOT NULL,
    ttl_hours        INTEGER NOT NULL,
    is_stale         BOOLEAN NOT NULL,
    contrib_i        DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (calc_date, indicator_code)
);

-- Удобное представление для Power BI: последний актуальный срез
CREATE OR REPLACE VIEW v_pbi_latest_kpi AS
SELECT * FROM mart_index_daily
ORDER BY calc_date DESC
LIMIT 1;
