"""
Двусторонние живые Telegram-алерты (telegram_bot.py) напрямую через httpx + Bot API.
Без сторонних bot-фреймворков. При отсутствии токена работает в режиме превью.
"""
from __future__ import annotations

import asyncio
import datetime
import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx

from db import get_db
from engine_service import compute_live_dashboard, recalculate_all_marts

BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"


def _load_env_file() -> Dict[str, str]:
    data: Dict[str, str] = {}
    if ENV_PATH.exists():
        for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            data[k.strip()] = v.strip().strip('"').strip("'")
    return data


def get_telegram_credentials() -> Tuple[str, str]:
    env_file = _load_env_file()
    token = os.getenv("TELEGRAM_BOT_TOKEN") or env_file.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.getenv("TELEGRAM_CHAT_ID") or env_file.get("TELEGRAM_CHAT_ID", "")
    return token.strip(), chat_id.strip()


def save_telegram_config(token: str, chat_id: str) -> Dict[str, Any]:
    token = token.strip()
    chat_id = chat_id.strip()
    env_data = _load_env_file()
    env_data["TELEGRAM_BOT_TOKEN"] = token
    env_data["TELEGRAM_CHAT_ID"] = chat_id
    lines = [f"{k}={v}" for k, v in env_data.items()]
    ENV_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.environ["TELEGRAM_BOT_TOKEN"] = token
    os.environ["TELEGRAM_CHAT_ID"] = chat_id

    if not token:
        return {"ok": False, "configured": False, "detail": "Токен пуст"}

    try:
        with httpx.Client(timeout=7.0) as client:
            r = client.get(f"https://api.telegram.org/bot{token}/getMe")
            js = r.json()
            if js.get("ok"):
                return {
                    "ok": True,
                    "configured": bool(token and chat_id),
                    "bot_username": js["result"].get("username"),
                    "bot_name": js["result"].get("first_name"),
                }
            return {"ok": False, "configured": False, "detail": js.get("description", "Ошибка getMe")}
    except Exception as exc:
        return {"ok": False, "configured": False, "detail": str(exc)[:120]}


def build_event_keyboard(cluster_id: int) -> Dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {"text": "✅ Подтвердить", "callback_data": f"ack:{cluster_id}"},
                {"text": "🟢 Закрыть (resolved)", "callback_data": f"resolve:{cluster_id}"},
            ],
            [
                {"text": "⚠️ Это шум (s=0)", "callback_data": f"noise:{cluster_id}"},
            ],
        ]
    }


def format_event_alert(ev: Dict[str, Any], i_total: float, zone: str) -> str:
    s_val = int(ev.get("score_s") or 0)
    depts = ev.get("departments_str") or ", ".join(ev.get("departments") or []) or "Общее"
    return (
        f"🚨 <b>Алерт индекса I(t) · Альянс Алтын</b>\n"
        f"<b>Событие #{ev['cluster_id']}:</b> {ev['canonical_title']}\n"
        f"• Дата: {ev['event_date']} | Сила: <b>{s_val:+d}</b> ({ev.get('tone', '')})\n"
        f"• Подразделения: {depts}\n"
        f"• Текущий индекс: <b>{i_total:+.2f}</b> ({zone})"
    )


def _already_sent(alert_key: str) -> bool:
    with get_db() as db:
        row = db.fetchone("SELECT alert_key FROM sent_alerts WHERE alert_key = ?", (alert_key,))
        return row is not None


def _mark_sent(alert_key: str, message_id: Optional[int]) -> None:
    with get_db() as db:
        db.execute(
            "INSERT OR REPLACE INTO sent_alerts (alert_key, sent_at, message_id) VALUES (?, datetime('now'), ?)",
            (alert_key, message_id),
        )


def _send_tg_message(token: str, chat_id: str, text: str, reply_markup: Optional[Dict[str, Any]] = None) -> Optional[int]:
    payload: Dict[str, Any] = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    with httpx.Client(timeout=7.0) as client:
        r = client.post(f"https://api.telegram.org/bot{token}/sendMessage", json=payload)
        js = r.json()
        if js.get("ok"):
            return int(js["result"]["message_id"])
    return None


def dispatch_alerts_for_dashboard(dash: Dict[str, Any], events: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Отправляет алерты по 4 триггерам, не допуская повторного спама через sent_alerts."""
    token, chat_id = get_telegram_credentials()
    if not token or not chat_id:
        return []

    sent_now: List[Dict[str, Any]] = []
    i_total = float(dash.get("i_total") or 0.0)
    zone = str(dash.get("zone") or "")
    calc_date = str(dash.get("calc_date") or "")

    # 1. События |s| >= 4
    for ev in events:
        if ev.get("status") == "active" and abs(int(ev.get("score_s") or 0)) >= 4:
            key = f"event:{ev['cluster_id']}:{ev['event_date']}"
            if not _already_sent(key):
                msg_id = _send_tg_message(
                    token, chat_id,
                    format_event_alert(ev, i_total, zone),
                    build_event_keyboard(int(ev["cluster_id"])),
                )
                _mark_sent(key, msg_id)
                sent_now.append({"key": key, "message_id": msg_id})

    # 2. Переход I(t) <= -2.5
    if i_total <= -2.5:
        key = f"zone_critical:{calc_date}"
        if not _already_sent(key):
            txt = f"🔴 <b>Критическая зона I(t) = {i_total:+.2f}</b>\nЗона: «{zone}». Требуется оценка специалистов."
            msg_id = _send_tg_message(token, chat_id, txt)
            _mark_sent(key, msg_id)
            sent_now.append({"key": key, "message_id": msg_id})

    # 3. Каскадные риски
    for cas in dash.get("compound_risks") or []:
        key = f"cascade:{cas['id']}:{calc_date}"
        if not _already_sent(key):
            txt = (
                f"⚡ <b>Каскадный риск ({cas['severity']}): {cas['title']}</b>\n"
                + "\n".join(f"• {t}" for t in cas["triggers"])
                + f"\n<b>Действие:</b> {cas['action']}"
            )
            msg_id = _send_tg_message(token, chat_id, txt)
            _mark_sent(key, msg_id)
            sent_now.append({"key": key, "message_id": msg_id})

    # 4. Опережающий сигнал датчика (early_warning)
    for chk in dash.get("sensor_cross_checks") or []:
        if chk.get("status") == "early_warning":
            key = f"early:{chk['indicator_code']}:{calc_date}"
            if not _already_sent(key):
                txt = f"📡 <b>Опережающий сигнал: {chk['sensor']}</b>\n{chk['message']} ({chk['sensor_value']})"
                msg_id = _send_tg_message(token, chat_id, txt)
                _mark_sent(key, msg_id)
                sent_now.append({"key": key, "message_id": msg_id})

    return sent_now


def get_telegram_status(preview_event: Optional[Dict[str, Any]], i_total: float, zone: str) -> Dict[str, Any]:
    token, chat_id = get_telegram_credentials()
    configured = bool(token and chat_id)
    with get_db() as db:
        cnt_row = db.fetchone("SELECT COUNT(*) AS cnt FROM sent_alerts")
        sent_count = int(cnt_row["cnt"]) if cnt_row else 0

    preview_html = (
        format_event_alert(preview_event, i_total, zone)
        if preview_event
        else f"ℹ️ Активных событий |s| ≥ 4 сейчас нет. Текущий индекс I(t) = {i_total:+.2f} ({zone})."
    )
    return {
        "configured": configured,
        "has_token": bool(token),
        "chat_id_masked": (chat_id[:3] + "…" + chat_id[-3:]) if len(chat_id) > 6 else chat_id,
        "sent_count": sent_count,
        "preview_html": preview_html,
        "buttons": ["✅ Подтвердить", "🟢 Закрыть (resolved)", "⚠️ Это шум (s=0)"],
    }


def send_test_alert(ev: Optional[Dict[str, Any]], i_total: float, zone: str) -> Dict[str, Any]:
    token, chat_id = get_telegram_credentials()
    if not token or not chat_id:
        return {"ok": False, "detail": "Сначала укажите TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID"}
    if not ev:
        msg_id = _send_tg_message(token, chat_id, f"🧪 Тестовый сигнал I(t) = {i_total:+.2f} ({zone})")
        return {"ok": msg_id is not None, "message_id": msg_id}
    msg_id = _send_tg_message(
        token,
        chat_id,
        format_event_alert(ev, i_total, zone),
        build_event_keyboard(int(ev["cluster_id"])),
    )
    return {"ok": msg_id is not None, "message_id": msg_id}


def _recalc_for_cluster(cluster_id: int) -> float:
    with get_db() as db:
        row = db.fetchone("SELECT is_live FROM event_clusters WHERE cluster_id = ?", (cluster_id,))
        if row and row.get("is_live") == 1:
            d = compute_live_dashboard(db)
            return float(d["i_total"])
        recalculate_all_marts(db)
        kpi = db.fetchone("SELECT i_total FROM mart_index_daily ORDER BY calc_date DESC LIMIT 1")
        return float(kpi["i_total"]) if kpi else 0.0


async def _handle_callback_query(client: httpx.AsyncClient, token: str, cb: Dict[str, Any]) -> None:
    cb_id = cb["id"]
    data = cb.get("data", "")
    msg = cb.get("message") or {}
    chat_id = msg.get("chat", {}).get("id")
    message_id = msg.get("message_id")
    orig_text = msg.get("text") or ""

    if ":" not in data:
        return
    action, cid_str = data.split(":", 1)
    try:
        cluster_id = int(cid_str)
    except ValueError:
        return

    note = ""
    if action == "resolve":
        today_str = datetime.date.today().isoformat()
        with get_db() as db:
            db.execute(
                "UPDATE event_clusters SET status = 'resolved', resolved_date = ? WHERE cluster_id = ?",
                (today_str, cluster_id),
            )
        new_i = _recalc_for_cluster(cluster_id)
        note = f"\n\n✅ Закрыто аналитиком · новый I(t) = {new_i:+.2f}"
        ans = "Событие переведено в resolved"
    elif action == "noise":
        with get_db() as db:
            db.execute(
                """
                INSERT INTO analyst_feedback (cluster_id, analyst_login, expected_rel, expected_s, expected_depts, comment)
                VALUES (?, 'telegram_bot', 0, 0, '[]', 'Помечено как шум из Telegram')
                """,
                (cluster_id,),
            )
            db.execute(
                "UPDATE event_scores SET relevance_r = 0.0, sign_val = 0, score_s = 0, tone = 'Нейтрально' WHERE cluster_id = ?",
                (cluster_id,),
            )
        new_i = _recalc_for_cluster(cluster_id)
        note = f"\n\n⚠️ Помечено как шум (s=0) · новый I(t) = {new_i:+.2f}"
        ans = "Оценка обнулена (шум)"
    elif action == "ack":
        note = "\n\n✅ Подтверждено аналитиком"
        ans = "Алерт подтверждён"
    else:
        return

    await client.post(
        f"https://api.telegram.org/bot{token}/answerCallbackQuery",
        json={"callback_query_id": cb_id, "text": ans},
    )
    if chat_id and message_id:
        await client.post(
            f"https://api.telegram.org/bot{token}/editMessageText",
            json={
                "chat_id": chat_id,
                "message_id": message_id,
                "text": orig_text + note,
            },
        )


async def telegram_polling_loop() -> None:
    """Фоновый long-polling обработчик inline-кнопок Telegram."""
    offset = 0
    while True:
        token, _ = get_telegram_credentials()
        if not token:
            await asyncio.sleep(10)
            continue
        try:
            async with httpx.AsyncClient(timeout=35.0) as client:
                r = await client.get(
                    f"https://api.telegram.org/bot{token}/getUpdates",
                    params={"timeout": 25, "offset": offset, "allowed_updates": json.dumps(["callback_query"])},
                )
                js = r.json()
                if js.get("ok"):
                    for upd in js.get("result", []):
                        offset = max(offset, int(upd["update_id"]) + 1)
                        if "callback_query" in upd:
                            await _handle_callback_query(client, token, upd["callback_query"])
        except asyncio.CancelledError:
            raise
        except Exception:
            await asyncio.sleep(5)
