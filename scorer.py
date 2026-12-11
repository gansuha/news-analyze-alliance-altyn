"""
Автоматический скорер Уровня 1 (scorer.py) для «Альянс Алтын».
Использует rules_v1.yaml и index_engine.py (compute_relevance_r, has_negation_near, evaluate_event).
"""
from __future__ import annotations

import datetime
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from engine_service import build_engine_config, load_rules, tone_from_s
from index_engine import (
    DIRECT_COMPANY,
    HARD_STOP_THEMES,
    NEGATION_TERMS,
    REL_GROUPS,
    NewsEvent,
    compute_relevance_r,
    evaluate_event,
    has_negation_near,
)

# Префиксы абзацев-справок, которые необходимо отрезать до скоринга
REFERENCE_PARAGRAPH_PREFIXES = (
    "напомним",
    "ранее",
    "справка",
    "читайте также",
    "по теме",
)

UNCERTAINTY_TERMS = ("законопроект", "планиру", "ожидает", "прогноз", "могут ", "возможно")
TEMP_TERMS = ("временн", "частичн")
POSITIVE_DIR_TERMS = ("сниж", "отмен", "упрост", "субсид", "поддерж", "льгот", "открыт", "восстанов", "снят", "постро", "запуст", "рост золот", "рекорд", "максимум", "вырос")
NEGATIVE_DIR_TERMS = ("повыс", "увелич", "введ", "ввели", "ужесточ", "рост цен", "подорож", "дефицит", "закрыт", "перекры", "огранич", "отключ", "авари", "штраф", "отзыв", "приостанов", "санкц", "забастов", "протест", "митинг", "блокир", "сход", "лавин", "сель", "ополз", "землетрясен", "маловод", "вспыш")


@dataclass(frozen=True)
class TriggerRule:
    category: str          # econ | polit | soc | tech | nat
    keywords: Tuple[str, ...]
    base_score: int
    default_sign: int      # -1 | +1
    departments: Tuple[str, ...]
    label: str
    horizon: str = "обычный"
    can_invert_positive: bool = False
    is_indicator_bare_candidate: bool = False


# Полный словарь триггеров по листу «4 Правила» и 18 подразделениям
TRIGGER_RULES: List[TriggerRule] = [
    # Экономический
    TriggerRule(
        category="econ",
        keywords=("налог", "роялти", "ндпи"),
        base_score=4,
        default_sign=-1,
        departments=("Финансы и экономика", "Руководство компании"),
        label="налоги/роялти для недропользователей",
        can_invert_positive=True,
    ),
    TriggerRule(
        category="econ",
        keywords=("пошлин", "еаэс", "таможен"),
        base_score=3,
        default_sign=-1,
        departments=("Закупки и логистика", "Дирекция по тех. состоянию активов"),
        label="пошлины/правила ЕАЭС",
        can_invert_positive=True,
    ),
    TriggerRule(
        category="econ",
        keywords=("дизел", "гсм", "топлив", "цианид", "реагент", "взрывчат"),
        base_score=3,
        default_sign=-1,
        departments=("Закупки и логистика", "Золотоизвлекательная фабрика (ЗИФ)", "Рудник (карьер и подземная добыча)"),
        label="ГСМ/дизель/реагенты",
        can_invert_positive=True,
        is_indicator_bare_candidate=True,
    ),
    TriggerRule(
        category="econ",
        keywords=("учетная ставка", "учётная ставка", "ставка нбкр", "кредит", "инфляц"),
        base_score=2,
        default_sign=-1,
        departments=("Финансы и экономика",),
        label="ставка НБКР/инфляция",
        can_invert_positive=True,
    ),
    TriggerRule(
        category="econ",
        keywords=("цена золот", "цены на золот", "золото на бирже", "lbma", "курс доллар", "курс сома", "usd/kgs", "золот"),
        base_score=3,
        default_sign=1,
        departments=("Финансы и экономика", "Руководство компании"),
        label="цена золота / курс валют",
        is_indicator_bare_candidate=True,
    ),
    # Политический
    TriggerRule(
        category="polit",
        keywords=("отзыв лиценз", "приостановк", "лиценз", "проверк", "гкпэн"),
        base_score=4,
        default_sign=-1,
        departments=("Руководство компании", "Связи с государством и общественностью (GR/PR)"),
        label="лицензии и проверки ГКПЭН",
    ),
    TriggerRule(
        category="polit",
        keywords=("закон о недр", "недропользован", "недра"),
        base_score=4,
        default_sign=-1,
        departments=("Руководство компании", "Связи с государством и общественностью (GR/PR)", "Финансы и экономика"),
        label="законодательство о недрах",
        can_invert_positive=True,
    ),
    TriggerRule(
        category="polit",
        keywords=("санкц", "ограничения ввоза техник", "импорт техник"),
        base_score=4,
        default_sign=-1,
        departments=("Закупки и логистика", "Управление по ИТ и АСУ", "Дирекция по тех. состоянию активов"),
        label="санкции и ограничения ввоза техники",
    ),
    TriggerRule(
        category="polit",
        keywords=("назначен", "форум инвестор", "министр", "кабмин"),
        base_score=2,
        default_sign=1,
        departments=("Связи с государством и общественностью (GR/PR)", "Руководство компании"),
        label="госполитика / назначения",
    ),
    # Социальный
    TriggerRule(
        category="soc",
        keywords=("митинг", "протест", "перекрытие дорог", "блокир"),
        base_score=4,
        default_sign=-1,
        departments=("Связи с государством и общественностью (GR/PR)", "Служба безопасности", "Руководство компании"),
        label="протесты/перекрытие дорог",
    ),
    TriggerRule(
        category="soc",
        keywords=("эколог", "хвостохранилищ", "юнеско"),
        base_score=3,
        default_sign=-1,
        departments=("Связи с государством и общественностью (GR/PR)", "Экология"),
        label="экологические требования/протесты",
    ),
    TriggerRule(
        category="soc",
        keywords=("забастовк", "профсоюз", "отток кадр"),
        base_score=3,
        default_sign=-1,
        departments=("Управление персоналом (HR)", "Охрана труда и промбезопасность"),
        label="забастовки/кадровые риски",
    ),
    TriggerRule(
        category="soc",
        keywords=("соцпроект", "учебный центр", "колледж", "помощь регион", "поддержал"),
        base_score=2,
        default_sign=1,
        departments=("Управление персоналом (HR)", "Связи с государством и общественностью (GR/PR)"),
        label="соцпроекты и местный найм",
    ),
    # Технологический
    TriggerRule(
        category="tech",
        keywords=("веерные отключения", "отключения электроэнергии", "отключения света", "дефицит электроэнергии", "энергодефицит"),
        base_score=4,
        default_sign=-1,
        departments=("Энергетика и ГЭС", "Золотоизвлекательная фабрика (ЗИФ)", "Рудник (карьер и подземная добыча)", "Руководство компании"),
        label="дефицит/отключения электроэнергии",
        horizon="долгосрочный",
    ),
    TriggerRule(
        category="tech",
        keywords=("перевал", "тоо-ашуу", "отмок", "ала-бел", "трасса бишкек"),
        base_score=4,
        default_sign=-1,
        departments=("Закупки и логистика", "Вахтовый посёлок и АХЧ", "Охрана труда и промбезопасность"),
        label="состояние перевалов и трассы",
        can_invert_positive=True,
    ),
    TriggerRule(
        category="tech",
        keywords=("кибератак", "взлом", "сбой связ"),
        base_score=3,
        default_sign=-1,
        departments=("Управление по ИТ и АСУ", "Служба безопасности"),
        label="кибератака/связь",
    ),
    TriggerRule(
        category="tech",
        keywords=("новая технолог", "строительство лэп", "автоматизац", "малая гэс"),
        base_score=2,
        default_sign=1,
        departments=("Управление дата-аналитики и инноваций", "Золотоизвлекательная фабрика (ЗИФ)", "Энергетика и ГЭС"),
        label="технологии и энергоинфраструктура",
    ),
    # Природный
    TriggerRule(
        category="nat",
        keywords=("землетрясен", "магнитуд"),
        base_score=3,
        default_sign=-1,
        departments=("Геотехническая служба", "Охрана труда и промбезопасность", "Рудник (карьер и подземная добыча)"),
        label="сейсмика",
        is_indicator_bare_candidate=True,
    ),
    TriggerRule(
        category="nat",
        keywords=("сель", "ополз", "паводок", "лавин", "снегопад", "штормовое предупреждение", "мороз"),
        base_score=3,
        default_sign=-1,
        departments=("Геотехническая служба", "Закупки и логистика", "Вахтовый посёлок и АХЧ", "Охрана труда и промбезопасность"),
        label="стихийные явления и погода",
        is_indicator_bare_candidate=True,
    ),
    TriggerRule(
        category="nat",
        keywords=("маловод", "эпидем", "вспышк"),
        base_score=3,
        default_sign=-1,
        departments=("Энергетика и ГЭС", "Медицинская служба", "Управление персоналом (HR)"),
        label="маловодье / эпидемиология",
    ),
]


def clean_article_context(title: str, lead_text: str = "", body_text: str = "") -> str:
    """
    Объединяет title + lead_text и первые 2–3 абзаца body_text,
    предварительно вырезая абзацы-справки («Напомним», «Ранее», «Справка», «Читайте также», «По теме»).
    """
    parts: List[str] = []
    for chunk in (title, lead_text):
        t = re.sub(r"<[^>]+>", " ", chunk or "").strip()
        if t:
            parts.append(t)

    if body_text:
        clean_body = re.sub(r"<[^>]+>", " ", body_text)
        raw_paragraphs = [p.strip() for p in re.split(r"[\r\n]+", clean_body) if p.strip()]
        kept_paragraphs: List[str] = []
        for p in raw_paragraphs:
            norm_p = re.sub(r"^[\s«\"'—–-]+", "", p.lower())
            if any(norm_p.startswith(pref) for pref in REFERENCE_PARAGRAPH_PREFIXES):
                continue
            kept_paragraphs.append(p)
            if len(kept_paragraphs) >= 3:
                break
        parts.extend(kept_paragraphs)

    return " ".join(parts).strip()


def _detect_covered_by_indicator(low: str, matched_rules: List[TriggerRule]) -> bool:
    """
    Возвращает True только для голых замеров API (метеопрогноз 48 ч, спот золота, курс, АЗС, факт землетрясения)
    без управленческих решений или последствий.
    """
    decision_markers = (
        "введено", "закрыт", "перекры", "минтранс", "кабмин", "субсид",
        "отключ", "запрет", "пошлин", "налог", "разруш", "поврежд", "эвакуац",
    )
    if any(dm in low for dm in decision_markers):
        return False

    bare_weather = ("ожидает" in low or "прогноз" in low or "предупрежден" in low) and any(
        w in low for w in ("лавин", "снегопад", "шторм", "ветер", "мороз")
    )
    bare_market = any(w in low for w in ("спот", "lbma", "бирж", "нбкр", "азс")) and any(
        w in low for w in ("цена", "курс", "стоимость")
    )
    bare_seismic = ("землетрясен" in low or "магнитуд" in low) and "жертв" not in low

    return bool(matched_rules) and any(r.is_indicator_bare_candidate for r in matched_rules) and (
        bare_weather or bare_market or bare_seismic
    )


def score_article(
    title: str,
    lead_text: str = "",
    body_text: str = "",
    source_type: str = "СМИ",
    n_sources: int = 1,
    event_date: Optional[datetime.date] = None,
) -> Dict[str, Any]:
    """Полный скоринг новости Уровня 1 с использованием rules_v1.yaml и index_engine.py."""
    rules = load_rules()
    cfg = build_engine_config(rules)
    cleaned_text = clean_article_context(title, lead_text, body_text)
    low = cleaned_text.lower()

    r_val = compute_relevance_r(cleaned_text)
    passed = r_val >= cfg.r_thresh

    direct_matched = [t for t in DIRECT_COMPANY if t in low]
    stop_matched = [t for t in HARD_STOP_THEMES if t in low]
    hard_stop_triggered = len(stop_matched) > 0 and len(direct_matched) == 0

    groups_matched: Dict[str, List[str]] = {}
    for g_name, (_, terms) in REL_GROUPS.items():
        hits = [t for t in terms if t in low]
        if hits:
            groups_matched[g_name] = hits

    third_party_entities = rules.get("relevance", {}).get("third_party_entities", [])
    third_party_hits = [e for e in third_party_entities if e in low]
    third_party_neutralized = len(third_party_hits) > 0 and len(direct_matched) == 0

    cats = {"econ": 0, "polit": 0, "soc": 0, "tech": 0, "nat": 0}
    matched_rules: List[TriggerRule] = []
    depts_set: List[str] = []
    horizon = "обычный"

    negation_detected = False
    neg_trigger_used: Optional[str] = None
    neg_terms_present = [nt for nt in NEGATION_TERMS if nt in low]

    if passed:
        for rule in TRIGGER_RULES:
            hit_kw = next((kw for kw in rule.keywords if kw in low), None)
            if not hit_kw:
                continue
            matched_rules.append(rule)
            if rule.horizon == "долгосрочный":
                horizon = "долгосрочный"
            for d in rule.departments:
                if d not in depts_set:
                    depts_set.append(d)

            score_cat = rule.base_score
            # Модификаторы из «4 Правила»
            if direct_matched or any(g in low for g in ("талас", "тоо-ашуу", "отмок")):
                score_cat = min(5, score_cat + 1)
            if any(u in low for u in UNCERTAINTY_TERMS):
                score_cat = max(1, score_cat - 1)
            if any(t in low for t in TEMP_TERMS):
                score_cat = max(1, score_cat - 1)

            cats[rule.category] = max(cats[rule.category], score_cat)

            if has_negation_near(cleaned_text, hit_kw):
                negation_detected = True
                neg_trigger_used = hit_kw

        # Если сработало отрицание рядом с триггером — обнуляем ложный риск
        if negation_detected:
            sign = 0
        elif third_party_neutralized:
            sign = 0
        elif not matched_rules:
            sign = 0
        else:
            # Определение знака по матрице «объект × направление»
            has_pos = any(p in low for p in POSITIVE_DIR_TERMS)
            has_neg = any(n in low for n in NEGATIVE_DIR_TERMS)
            pos_votes = 0
            neg_votes = 0
            for mr in matched_rules:
                if mr.can_invert_positive and has_pos and not has_neg:
                    pos_votes += 1
                elif mr.default_sign > 0 and not has_neg:
                    pos_votes += 1
                elif mr.default_sign < 0:
                    neg_votes += 1
                else:
                    pos_votes += 1 if mr.default_sign > 0 else 0
            if pos_votes > neg_votes:
                sign = 1
            elif neg_votes > 0:
                sign = -1
            else:
                sign = 1 if has_pos else 0
    else:
        sign = 0

    covered = _detect_covered_by_indicator(low, matched_rules) if passed else False

    ev_date = event_date or datetime.date.today()
    ev_obj = NewsEvent(
        event_date=ev_date,
        title=title,
        source_type=source_type,
        R=r_val,
        cats=cats,
        sign=sign,
        n_sources=n_sources,
        covered_by_indicator=covered,
        horizon=horizon,
    )
    ev_eval = evaluate_event(ev_obj, ev_date, cfg)
    s_val = int(ev_eval["s"])
    tone = tone_from_s(s_val)

    if abs(s_val) >= 4 and "Руководство компании" not in depts_set:
        depts_set.append("Руководство компании")

    # Формирование понятного объяснения
    reasons: List[str] = []
    if direct_matched:
        reasons.append(f"Прямое упоминание ({', '.join(direct_matched)}) → R = 1.00.")
    elif hard_stop_triggered:
        reasons.append(f"Сработала стоп-тема ({', '.join(stop_matched)}) → R = 0.00.")
    elif groups_matched:
        grp_str = "; ".join(f"{k}: {', '.join(v)}" for k, v in groups_matched.items())
        reasons.append(f"Совпадения ({grp_str}) → R = {r_val:.2f}.")
    else:
        reasons.append("Релевантных признаков не найдено → R = 0.00.")

    if not passed:
        reasons.append("Порог 0.30 не пройден (шум).")
    elif negation_detected:
        reasons.append(f"Обнаружено отрицание рядом с «{neg_trigger_used}» → s = 0.")
    elif third_party_neutralized:
        reasons.append(f"Сторонняя компания ({', '.join(third_party_hits)}) → знак нейтрализован (s = 0).")
    elif matched_rules:
        reasons.append(f"Триггеры: {', '.join(r.label for r in matched_rules)}; итог s = {s_val:+d} ({tone}).")
    else:
        reasons.append("Триггеры риска/возможности не сработали → s = 0.")

    if covered:
        reasons.append("Учтено внешним показателем (covered_by_indicator = True).")

    return {
        "title": title,
        "cleaned_text": cleaned_text,
        "R": r_val,
        "passed_threshold": passed,
        "threshold": cfg.r_thresh,
        "cats": cats,
        "sign": sign,
        "s": s_val,
        "tone": tone,
        "horizon": horizon,
        "covered_by_indicator": covered,
        "departments": depts_set,
        "direct_company_matched": direct_matched,
        "hard_stop_triggered": hard_stop_triggered,
        "hard_stop_terms": stop_matched,
        "matched_groups": groups_matched,
        "negation_detected": negation_detected,
        "negation_terms": neg_terms_present,
        "negation_trigger": neg_trigger_used,
        "third_party_neutralized": third_party_neutralized,
        "matched_triggers": [r.label for r in matched_rules],
        "explanation": " ".join(reasons),
    }
