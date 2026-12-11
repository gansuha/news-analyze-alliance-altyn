"""
Живые сборщики данных (collectors.py) для Live-режима «Альянс Алтын».
Использует только лёгкие зависимости: httpx, feedparser, trafilatura, xml.etree.ElementTree.
Таймаут 7 сек на источник, отказоустойчивость через логирование и TTL.
"""
from __future__ import annotations

import datetime
import email.utils
import hashlib
import html
import re
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional, Set, Tuple

import feedparser
import httpx
import trafilatura

from index_engine import compute_relevance_r

TIMEOUT_SEC = 7.0
USER_AGENT = "Mozilla/5.0 (compatible; AllianceAltynIndexBot/1.0)"

GOOGLE_NEWS_QUERIES = [
    'Джеруй OR "Альянс Алтын"',
    '"перевал Тоо-Ашуу" OR Отмок',
    '"добыча золота" Кыргызстан',
    '"отключения электроэнергии" Кыргызстан',
    'ГСМ OR дизель Кыргызстан',
]

KG_MEDIA_FEEDS = [
    ("Economist.kg", "https://economist.kg/feed/"),
    ("Kaktus.media", "https://kaktus.media/?rss=1"),
    ("24.kg", "https://24.kg/rss/"),
]

OFFICIAL_DOMAINS = ("gov.kg", "egov.kg", "nbkr.kg", "mchs.gov.kg", "minenergo", "mtd.gov.kg")
SOURCE_PRIORITY = {"Официальный": 3, "СМИ": 2, "Агрегатор": 1}


def _strip_html(raw: str) -> str:
    txt = html.unescape(raw or "")
    txt = re.sub(r"<[^>]+>", " ", txt)
    return re.sub(r"\s+", " ", txt).strip()


def _infer_source_type(url: str, source_name: str) -> str:
    low = f"{url} {source_name}".lower()
    if any(dom in low for dom in OFFICIAL_DOMAINS):
        return "Официальный"
    if any(agg in low for agg in ("news.google", "zen.yandex", "dzen.ru", "t.me", "telegram")):
        return "Агрегатор"
    return "СМИ"


def _parse_entry_dt(entry: Any) -> datetime.datetime:
    if getattr(entry, "published_parsed", None):
        tt = entry.published_parsed
        return datetime.datetime(tt.tm_year, tt.tm_mon, tt.tm_mday, tt.tm_hour, tt.tm_min, tt.tm_sec, tzinfo=datetime.timezone.utc)
    if getattr(entry, "published", None):
        try:
            dt = email.utils.parsedate_to_datetime(entry.published)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.timezone.utc)
            return dt.astimezone(datetime.timezone.utc)
        except Exception:
            pass
    return datetime.datetime.now(datetime.timezone.utc)


def _shingles(text: str) -> Set[str]:
    tokens = re.findall(r"[а-яёa-z0-9]{3,}", (text or "").lower())
    grams = set(tokens)
    for i in range(len(tokens) - 1):
        grams.add(f"{tokens[i]}_{tokens[i+1]}")
    return grams


def jaccard_similarity(a: str, b: str) -> float:
    sa = _shingles(a)
    sb = _shingles(b)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


def collect_rss_news(client: httpx.Client) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Этап A (RSS) + Этап B (выборочный полный текст через trafilatura) + дедупликация Жаккара >= 0.35."""
    feeds: List[Tuple[str, str]] = []
    for q in GOOGLE_NEWS_QUERIES:
        enc = urllib.parse.quote_plus(q)
        feeds.append((f"GoogleNews ({q[:24]}…)", f"https://news.google.com/rss/search?q={enc}&hl=ru&gl=KG&ceid=KG:ru"))
    feeds.extend(KG_MEDIA_FEEDS)

    raw_items: List[Dict[str, Any]] = []
    source_logs: List[Dict[str, Any]] = []

    for label, feed_url in feeds:
        try:
            resp = client.get(feed_url)
            resp.raise_for_status()
            parsed = feedparser.parse(resp.content)
            entries = getattr(parsed, "entries", []) or []
            if not entries and getattr(parsed, "bozo", False):
                source_logs.append({"source": label, "status": "error", "detail": "Invalid XML/RSS", "count": 0})
                continue

            count = 0
            for entry in entries[:15]:
                title = _strip_html(getattr(entry, "title", ""))
                if not title:
                    continue
                link = getattr(entry, "link", "") or feed_url
                lead = _strip_html(getattr(entry, "summary", "") or getattr(entry, "description", ""))
                pub_dt = _parse_entry_dt(entry)
                src_obj = getattr(entry, "source", None)
                src_name = getattr(src_obj, "title", None) or label.split(" (")[0]
                src_type = _infer_source_type(link, src_name)

                raw_items.append({
                    "title": title,
                    "lead_text": lead,
                    "body_text": "",
                    "url": link,
                    "url_hash": hashlib.sha256(link.encode("utf-8")).hexdigest(),
                    "source_name": src_name,
                    "source_type": src_type,
                    "published_at": pub_dt,
                })
                count += 1

            source_logs.append({"source": label, "status": "ok", "count": count})
        except Exception as exc:
            source_logs.append({"source": label, "status": "error", "detail": str(exc)[:120], "count": 0})

    # Этап B: выборочная докачка полного текста для R >= 0.15 или пустого lead_text
    for item in raw_items:
        probe = f"{item['title']} {item['lead_text']}".strip()
        if not item["lead_text"] or compute_relevance_r(probe) >= 0.15:
            try:
                if "news.google.com" not in item["url"]:
                    r_art = client.get(item["url"])
                    if r_art.status_code == 200 and r_art.text:
                        extracted = trafilatura.extract(r_art.text, include_comments=False, include_tables=False)
                        if extracted:
                            item["body_text"] = extracted[:3000]
            except Exception:
                pass  # Тихо откатываемся на title + lead_text

    # Лёгкая дедупликация в окне 72 ч по Жаккару >= 0.35
    clusters: List[Dict[str, Any]] = []
    for item in sorted(raw_items, key=lambda x: x["published_at"], reverse=True):
        text_sig = f"{item['title']} {item['lead_text']}"
        matched_cluster = None
        for cl in clusters:
            delta_h = abs((cl["published_at"] - item["published_at"]).total_seconds()) / 3600.0
            if delta_h <= 72.0 and jaccard_similarity(text_sig, f"{cl['title']} {cl['lead_text']}") >= 0.35:
                matched_cluster = cl
                break

        if matched_cluster is None:
            clusters.append({
                **item,
                "sources": {item["source_name"]},
                "n_sources": 1,
            })
        else:
            if item["source_name"] not in matched_cluster["sources"]:
                matched_cluster["sources"].add(item["source_name"])
                matched_cluster["n_sources"] = len(matched_cluster["sources"])
            if SOURCE_PRIORITY.get(item["source_type"], 1) > SOURCE_PRIORITY.get(matched_cluster["source_type"], 1):
                matched_cluster["source_type"] = item["source_type"]
                matched_cluster["source_name"] = item["source_name"]
            if len(item["body_text"]) > len(matched_cluster["body_text"]):
                matched_cluster["body_text"] = item["body_text"]

    return clusters, source_logs


def fetch_nbkr_usd(client: httpx.Client) -> Dict[str, Any]:
    url = "https://www.nbkr.kg/XML/daily.xml"
    try:
        resp = client.get(url)
        resp.raise_for_status()
        root = ET.fromstring(resp.content)
        for cur in root.findall(".//Currency"):
            if cur.attrib.get("ISOCode") == "USD":
                val_el = cur.find("Value")
                if val_el is not None and val_el.text:
                    val = float(val_el.text.strip().replace(",", "."))
                    return {"code": "usd_kgs", "status": "ok", "value_num": val, "value_text": f"{val:.2f} сом"}
        return {"code": "usd_kgs", "status": "error", "detail": "USD tag not found"}
    except Exception as exc:
        return {"code": "usd_kgs", "status": "error", "detail": str(exc)[:120]}


def fetch_open_meteo_passes(client: httpx.Client) -> Dict[str, Any]:
    passes = [
        ("Тоо-Ашуу", 42.34, 73.81),
        ("Отмок", 42.29, 73.13),
    ]
    try:
        worst_u = 0.0
        worst_desc = "ясно"
        for name, lat, lon in passes:
            url = (
                f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}"
                "&hourly=snowfall,wind_gusts_10m,temperature_2m&forecast_days=2"
            )
            resp = client.get(url)
            resp.raise_for_status()
            hourly = resp.json().get("hourly", {})
            snow_sum = sum(x for x in (hourly.get("snowfall") or [])[:48] if x is not None)
            max_gust_ms = max((x for x in (hourly.get("wind_gusts_10m") or [])[:48] if x is not None), default=0.0) / 3.6
            min_temp = min((x for x in (hourly.get("temperature_2m") or [])[:48] if x is not None), default=0.0)

            if snow_sum >= 45 or max_gust_ms >= 24:
                u = -5.0
            elif snow_sum >= 30 or max_gust_ms >= 20 or min_temp <= -25:
                u = -4.0
            elif snow_sum >= 10 or max_gust_ms >= 15 or min_temp <= -18:
                u = -2.0
            elif snow_sum >= 2 or max_gust_ms >= 10 or min_temp <= -10:
                u = -1.0
            else:
                u = 0.0

            if u <= worst_u:
                worst_u = u
                worst_desc = f"{name}: снег {snow_sum:.1f}см, ветер {max_gust_ms:.0f}м/с, {min_temp:.0f}°C"

        return {"code": "weather_pass", "status": "ok", "rule_u": worst_u, "value_text": worst_desc}
    except Exception as exc:
        return {"code": "weather_pass", "status": "error", "detail": str(exc)[:120]}


def fetch_usgs_seismic(client: httpx.Client) -> Dict[str, Any]:
    start_dt = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=72)).strftime("%Y-%m-%dT%H:%M:%S")
    url = (
        "https://earthquake.usgs.gov/fdsnws/event/1/query"
        f"?format=geojson&latitude=42.54&longitude=72.73&maxradiuskm=150&minmagnitude=4.0&starttime={start_dt}"
    )
    try:
        resp = client.get(url)
        resp.raise_for_status()
        features = resp.json().get("features", [])
        if not features:
            return {"code": "seismic_150km", "status": "ok", "rule_u": 0.0, "value_text": "нет M≥4,0 (72 ч)"}
        max_mag = max(float(f.get("properties", {}).get("mag") or 0.0) for f in features)
        if max_mag >= 5.5:
            u = -5.0
        elif max_mag >= 5.0:
            u = -4.0
        elif max_mag >= 4.5:
            u = -2.0
        else:
            u = -1.0
        return {"code": "seismic_150km", "status": "ok", "rule_u": u, "value_text": f"M{max_mag:.1f} ({len(features)} соб.)"}
    except Exception as exc:
        return {"code": "seismic_150km", "status": "error", "detail": str(exc)[:120]}


def collect_all_live() -> Dict[str, Any]:
    """Запускает полный живой сбор RSS + 3 открытых API с таймаутом 7 сек на источник."""
    with httpx.Client(timeout=TIMEOUT_SEC, follow_redirects=True, headers={"User-Agent": USER_AGENT}) as client:
        news_clusters, rss_logs = collect_rss_news(client)
        api_results = [
            fetch_nbkr_usd(client),
            fetch_open_meteo_passes(client),
            fetch_usgs_seismic(client),
        ]
    return {
        "fetched_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "news_clusters": news_clusters,
        "rss_logs": rss_logs,
        "api_results": api_results,
    }
