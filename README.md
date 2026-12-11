# Blueprint: Система расчёта индекса влияния внешней среды I(t) · «Альянс Алтын»

Этот комплект переводит концепцию из `Concept_AllianceAltyn_v2.xlsx` напрямую в рабочий продакшн-контур.

## Состав архива
1. **`schema.sql`** — полная DDL-схема PostgreSQL 16:
   - Слой сбора (`raw_articles`, `indicator_timeseries`)
   - Слой NLP и кластеров (`event_clusters`, `cluster_articles`)
   - Версионируемая оценка (`event_scores`) и обратная связь (`analyst_feedback`)
   - 4 витрины для **Power BI DirectQuery** (`mart_index_daily`, `mart_events_feed`, `mart_contributions`, `mart_indicators_status`)
2. **`rules_v1.yaml`** — единый версионируемый конфиг правил (веса, `K`, `T½`, `σ_min`, `TTL`, биграммы, жёсткие стоп-темы, окно отрицаний).
3. **`index_engine.py`** — автономный Python-движок Уровня 1 и Уровня 2 + 8 обязательных CI-автотестов.

## Быстрый старт (локально)
```bash
# 1. Прогон автотестов ядра (не требует внешних библиотек)
python3 index_engine.py

# 2. Разворачивание схемы в PostgreSQL 16
psql -U postgres -d alliance_altyn -f schema.sql
```

## Подключение Power BI
1. В Power BI Desktop: **Получить данные → База данных PostgreSQL**.
2. Режим подключения: **DirectQuery** (обход лимита 8 обновлений/сут).
3. Выбрать 4 таблицы витрин `env_index.mart_*` и представление `env_index.v_pbi_latest_kpi`.
4. Настроить связь `mart_index_daily[calc_date] → mart_events_feed[calc_date]` и `mart_contributions[calc_date]`.
5. Для кнопки «Оценка неверна» и мгновенных алертов `|s| ≥ 4` поднять лёгкий FastAPI/Telegram-сервис, пишущий в `env_index.analyst_feedback`.
