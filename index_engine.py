"""
Ядро расчёта индекса влияния внешней среды I(t) · «Альянс Алтын»
Полностью автономный детерминированный модуль (Level 1 фильтрация + Level 2 математика + CI-автотесты).
Совместим с Concept_AllianceAltyn_v2.xlsx с точностью до 1e-6.
"""
from __future__ import annotations

import datetime
import math
import re
import statistics
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple


# ---------------------------------------------------------------------------
# 1. Модели данных
# ---------------------------------------------------------------------------
@dataclass
class EngineConfig:
    alpha: float = 0.60
    k_sat: float = 9.0
    r_thresh: float = 0.30
    max_window_days: int = 90
    long_horizon_t_half: int = 14
    cat_weights: Dict[str, float] = field(default_factory=lambda: {
        "econ": 0.25, "polit": 0.25, "soc": 0.20, "tech": 0.15, "nat": 0.15
    })
    cat_t_half: Dict[str, int] = field(default_factory=lambda: {
        "econ": 10, "polit": 21, "soc": 7, "tech": 3, "nat": 3
    })
    src_trust: Dict[str, float] = field(default_factory=lambda: {
        "Официальный": 1.00, "СМИ": 0.90, "Агрегатор": 0.60
    })


@dataclass
class NewsEvent:
    event_date: datetime.date
    title: str
    source_type: str
    R: float
    cats: Dict[str, int]  # keys: econ, polit, soc, tech, nat
    sign: int             # -1, 0, +1
    n_sources: int = 1
    covered_by_indicator: bool = False
    horizon: str = "обычный"  # "обычный" | "долгосрочный"
    resolved_date: Optional[datetime.date] = None


@dataclass
class IndicatorSnapshot:
    code: str
    name: str
    mode: str             # "zscore" | "tariff_step" | "rule"
    v_base: float
    age_hours: float
    ttl_hours: float
    direction: float = 0.0
    x_cur: float = 0.0
    mean_90: float = 0.0
    sigma_90: float = 0.0
    sigma_min: float = 0.0
    rule_u: float = 0.0
    history: Optional[List[float]] = None


# ---------------------------------------------------------------------------
# 2. Уровень 1: детерминированный фильтр релевантности и отрицаний
# ---------------------------------------------------------------------------
DIRECT_COMPANY = ("альянс алтын", "джеруй", "жеруй")
HARD_STOP_THEMES = (
    "спорт", "полумарафон", "спартакиад", "чемпионат", "турнир",
    "борьб", "футбол", "шоу-бизнес", "ресторан", "избиени", "краж", "дтп"
)
NEGATION_TERMS = ("опроверг", "не планируется", "не будет", "отменен", "отменён", "снят")

REL_GROUPS = {
    "geo": (0.4, ("талас", "кара-буура", "бакай-ата", "тоо-ашуу", "отмок", "бишкек — талас", "ала-бел")),
    "ind": (0.4, ("добыча золот", "добычу золот", "цена золот", "цены на золот", "экспорт золот",
                  "золоторуд", "недропользован", "недра", "рудник", "гкпэн", "хвостохранилищ", "цианид", "горнодобывающ")),
    "chn": (0.3, ("отключения электроэнергии", "отключения света", "дефицит электроэнергии",
                  "маловодье", "курс сома", "гсм", "дизел", "пошлины еаэс", "землетрясен", "перевал", "тариф")),
    "glb": (0.3, ("цены на золот", "ставка фрс", "санкции на технику")),
}


def compute_relevance_r(text: str) -> float:
    low = text.lower()
    if any(t in low for t in DIRECT_COMPANY):
        return 1.0
    if any(st in low for st in HARD_STOP_THEMES):
        return 0.0  # жёсткий сброс — защищает от "Талас + спартакиада + золото"
    score = 0.0
    for _, (w, terms) in REL_GROUPS.items():
        if any(t in low for t in terms):
            score += w
    return min(1.0, round(score, 4))


def has_negation_near(text: str, trigger: str, window: int = 4) -> bool:
    tokens = re.findall(r"[а-яёa-z0-9-]+", text.lower())
    trig_tok = trigger.lower().split()[0]
    for i, tok in enumerate(tokens):
        if trig_tok in tok:
            left = max(0, i - window)
            right = min(len(tokens), i + window + 1)
            span = " ".join(tokens[left:right])
            if any(neg in span for neg in NEGATION_TERMS):
                return True
    return False


# ---------------------------------------------------------------------------
# 3. Уровень 2: расчёт индекса I(t), защита σ_min, TTL и точные вклады
# ---------------------------------------------------------------------------
def evaluate_event(ev: NewsEvent, as_of: datetime.date, cfg: EngineConfig) -> Dict[str, float]:
    c_vals = [ev.cats[k] for k in ("econ", "polit", "soc", "tech", "nat")]
    w_vals = [cfg.cat_weights[k] for k in ("econ", "polit", "soc", "tech", "nat")]
    t_vals = [cfg.cat_t_half[k] for k in ("econ", "polit", "soc", "tech", "nat")]

    if ev.R < cfg.r_thresh:
        s = 0
    else:
        ge4 = sum(1 for v in c_vals if v >= 4)
        s = ev.sign * min(5, max(c_vals) + (1 if ge4 >= 2 else 0))

    q = cfg.src_trust.get(ev.source_type, 0.60)
    m = min(1.30, 1.0 + 0.15 * math.log(max(1, ev.n_sources)))
    sum_c = sum(c_vals)
    W = 0.0 if sum_c == 0 else 5.0 * sum(c * w for c, w in zip(c_vals, w_vals)) / sum_c

    if sum_c == 0:
        t_half = None
    elif ev.horizon == "долгосрочный":
        t_half = cfg.long_horizon_t_half
    else:
        mx = max(c_vals)
        t_half = max(t for c, t in zip(c_vals, t_vals) if c == mx)

    g_s = (1 if s > 0 else (-1 if s < 0 else 0)) * (abs(s) ** 1.5) / math.sqrt(5.0)
    age = (as_of - ev.event_date).days
    is_resolved = ev.resolved_date is not None and as_of >= ev.resolved_date

    if t_half is None or age < 0 or age > 4 * t_half or age > cfg.max_window_days or is_resolved:
        decay = 0.0
    else:
        decay = 2.0 ** (-age / t_half)

    c_val = 0.0 if ev.covered_by_indicator else g_s * q * m * W * decay
    return {"s": s, "q": q, "m": m, "W": W, "t_half": t_half or 0, "age": age, "decay": decay, "c": c_val}


def evaluate_indicators(
    inds: List[IndicatorSnapshot],
    cfg: EngineConfig,
    stat_mode: str = "classic",
) -> Tuple[float, List[Dict]]:
    fresh_weight_sum = sum(ind.v_base for ind in inds if ind.age_hours <= ind.ttl_hours)
    results = []
    i_pok = 0.0

    for ind in inds:
        is_stale = ind.age_hours > ind.ttl_hours
        v_eff = 0.0 if (is_stale or fresh_weight_sum == 0) else ind.v_base / fresh_weight_sum
        center = ind.mean_90
        sigma_eff = max(ind.sigma_90, ind.sigma_min)
        z = 0.0

        if ind.mode == "zscore":
            if stat_mode == "robust" and ind.history:
                center = statistics.median(ind.history)
                mad = statistics.median([abs(x - center) for x in ind.history])
                sigma_eff = max(1.4826 * mad, ind.sigma_min)
            z = (ind.x_cur - center) / sigma_eff if sigma_eff > 0 else 0.0
            u = max(-5.0, min(5.0, 2.0 * ind.direction * z))
        elif ind.mode == "tariff_step":
            pct = (ind.x_cur - ind.mean_90) / ind.mean_90 if ind.mean_90 > 0 else 0.0
            u = max(-5.0, min(5.0, ind.direction * (pct / 0.05)))
        else:
            u = max(-5.0, min(5.0, ind.rule_u))

        contrib_i = (1.0 - cfg.alpha) * v_eff * u
        i_pok += v_eff * u
        results.append({
            "code": ind.code, "name": ind.name, "u": u,
            "v_eff": v_eff, "is_stale": is_stale, "contrib_i": contrib_i,
            "center": center, "sigma_eff": sigma_eff, "z": z, "stat_mode": stat_mode,
        })

    return i_pok, results


def compute_index(
    events: List[NewsEvent],
    indicators: List[IndicatorSnapshot],
    as_of: datetime.date,
    cfg: Optional[EngineConfig] = None,
    stat_mode: str = "classic",
) -> Dict:
    cfg = cfg or EngineConfig()
    ev_rows = [evaluate_event(e, as_of, cfg) for e in events]
    S = sum(r["c"] for r in ev_rows)
    i_nov = 5.0 * math.tanh(S / cfg.k_sat)

    for r in ev_rows:
        if S == 0:
            r["contrib_i"] = cfg.alpha * 5.0 * r["c"] / cfg.k_sat
        else:
            r["contrib_i"] = cfg.alpha * (i_nov / S) * r["c"]

    i_pok, ind_rows = evaluate_indicators(indicators, cfg, stat_mode=stat_mode)
    i_total = cfg.alpha * i_nov + (1.0 - cfg.alpha) * i_pok

    if i_total >= 1.0:
        zone = "Благоприятно"
    elif i_total > -1.0:
        zone = "Спокойно"
    elif i_total > -2.5:
        zone = "Внимание"
    else:
        zone = "Нужна оценка специалистов"

    attrib_sum = sum(r["contrib_i"] for r in ev_rows) + sum(ir["contrib_i"] for ir in ind_rows)
    attrib_delta = round(attrib_sum - i_total, 8)
    alert_48h = sum(1 for r in ev_rows if abs(r["s"]) >= 4 and 0 <= r["age"] <= 2 and r["decay"] > 0)

    return {
        "date": as_of,
        "S": S,
        "i_nov": i_nov,
        "i_pok": i_pok,
        "i_total": i_total,
        "zone": zone,
        "alert_48h": alert_48h,
        "attrib_delta": attrib_delta,
        "events": ev_rows,
        "indicators": ind_rows,
    }


# ---------------------------------------------------------------------------
# 4. Обязательные CI-автотесты из листа «7 Проверка»
# ---------------------------------------------------------------------------
def run_ci_tests() -> None:
    cfg = EngineConfig()
    d0 = datetime.date(2026, 12, 9)

    # Тест 1: спорт + слово «золото» → R = 0
    assert compute_relevance_r("Спортсмен из Кыргызстана выиграл золото на полумарафоне в КНР") == 0.0

    # Тест 2: география + спорт + слово «золото» → всё равно R = 0 (жёсткая стоп-тема!)
    assert compute_relevance_r("В Таласе прошла спартакиада по борьбе, разыграли золото") == 0.0

    # Тест 3: прямое упоминание компании перекрывает стоп-тему
    assert compute_relevance_r("Альянс Алтын поддержала футбольный турнир в Таласе") == 1.0

    # Тест 4: окно отрицания ловит опровержение
    assert has_negation_near("Минэнерго опровергло слухи о веерных отключениях электроэнергии", "отключения") is True
    assert has_negation_near("В Кыргызстане ввели веерные отключения электроэнергии", "отключения") is False

    # Тест 5: через T½ вклад падает ровно вдвое; после resolved_date = 0
    ev = NewsEvent(datetime.date(2026, 12, 6), "Ограничение на перевале", "Официальный",
                   0.7, {"econ": 0, "polit": 0, "soc": 0, "tech": 3, "nat": 0}, -1,
                   resolved_date=datetime.date(2026, 12, 10))
    r_day0 = evaluate_event(ev, datetime.date(2026, 12, 6), cfg)
    r_day3 = evaluate_event(ev, datetime.date(2026, 12, 9), cfg)
    r_res  = evaluate_event(ev, datetime.date(2026, 12, 10), cfg)
    assert math.isclose(r_day3["decay"], r_day0["decay"] / 2.0, rel_tol=1e-9)
    assert r_res["c"] == 0.0

    # Тест 6: тариф с σ=0 не падает (шаговое правило Δ%)
    inds_zero_sig = [
        IndicatorSnapshot("tariff_ee", "Тариф", "tariff_step", 1.0, 24, 2160, direction=-1.0, x_cur=2.464, mean_90=2.24, sigma_90=0.0)
    ]
    i_pok_t, _ = evaluate_indicators(inds_zero_sig, cfg)
    assert math.isclose(i_pok_t, -2.0, rel_tol=1e-6)  # +10% тариф → u = -2.0

    # Тест 7: TTL-протухание API автоматически перенормирует веса на сумму 1.0
    inds_ttl = [
        IndicatorSnapshot("gold_usd", "Золото", "zscore", 0.40, 10, 96, direction=1.0, x_cur=3900, mean_90=4100, sigma_90=120, sigma_min=25),
        IndicatorSnapshot("weather_pass", "Погода", "rule", 0.60, 12, 6, rule_u=-4.0),  # устарел (12 ч > 6 ч)!
    ]
    _, ind_res = evaluate_indicators(inds_ttl, cfg)
    assert ind_res[1]["is_stale"] is True and ind_res[1]["v_eff"] == 0.0
    assert math.isclose(ind_res[0]["v_eff"], 1.0, rel_tol=1e-9)

    # Тест 8: точная декомпозиция вкладов (attrib_delta == 0) на полном примере
    out = compute_index([ev], inds_ttl, d0, cfg)
    assert out["attrib_delta"] == 0.0

    print("ALL 8 CI TESTS PASSED SUCCESSFULLY!")


if __name__ == "__main__":
    run_ci_tests()
