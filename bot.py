#!/usr/bin/env python3
"""Бот @iloyou4820bot: принимает email в Telegram и пишет его в Google Таблицу (лист «Задача 2»)."""

import json
import logging
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
OFFSET_FILE = BASE_DIR / "offset.txt"
FAILED_FILE = BASE_DIR / "failed_queue.jsonl"

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
GSHEET_URL = os.environ.get("GSHEET_WEBAPP_URL", "").strip()
GSHEET_KEY = os.environ.get("GSHEET_ADMIN_KEY", "").strip()

if not (BOT_TOKEN and GSHEET_URL and GSHEET_KEY):
    raise SystemExit("Missing BOT_TOKEN, GSHEET_WEBAPP_URL or GSHEET_ADMIN_KEY env vars")

API_BASE = f"https://api.telegram.org/bot{BOT_TOKEN}"
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("iloyou-bot")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


NO_REDIRECT_OPENER = urllib.request.build_opener(NoRedirect)


def tg_call(method: str, payload: dict | None = None, timeout: int = 60) -> dict:
    data = json.dumps(payload or {}).encode("utf-8")
    req = urllib.request.Request(
        f"{API_BASE}/{method}",
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    if not body.get("ok"):
        raise RuntimeError(f"Telegram API {method} error: {body}")
    return body["result"]


def gs_append_once(email: str, sender: str, raw: str) -> dict:
    payload = json.dumps({
        "key": GSHEET_KEY,
        "email": email,
        "sender": sender,
        "raw": raw,
    }).encode("utf-8")

    req = urllib.request.Request(
        GSHEET_URL,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        resp = NO_REDIRECT_OPENER.open(req, timeout=35)
        status = resp.status
        location = resp.headers.get("Location")
        body = resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        status = e.code
        location = e.headers.get("Location")
        body = e.read().decode("utf-8")

    # Google Apps Script answers POST with 302 to a result URL; the result itself is fetched by GET.
    if status in (301, 302, 303, 307, 308) and location:
        with urllib.request.urlopen(urllib.request.Request(location, method="GET"), timeout=35) as r2:
            body = r2.read().decode("utf-8")

    result = json.loads(body)
    if not result.get("ok"):
        raise RuntimeError(f"Sheet write failed: {result}")
    return result


def gs_append(email: str, sender: str, raw: str) -> dict:
    last_err = None
    for attempt in range(3):
        try:
            return gs_append_once(email, sender, raw)
        except Exception as err:
            last_err = err
            log.warning("Sheet write attempt %s failed: %s", attempt + 1, err)
            if attempt < 2:
                time.sleep(2 * (attempt + 1))
    raise last_err


def save_failed(item: dict) -> None:
    with FAILED_FILE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(item, ensure_ascii=False) + "\n")


def flush_failed() -> None:
    if not FAILED_FILE.exists():
        return
    lines = [ln for ln in FAILED_FILE.read_text(encoding="utf-8").splitlines() if ln.strip()]
    remaining = []
    for ln in lines:
        item = json.loads(ln)
        try:
            gs_append_once(item["email"], item["sender"], item["raw"])
            log.info("Re-sent buffered item: %s", item["email"])
        except Exception as err:
            log.warning("Still cannot flush item: %s", err)
            remaining.append(ln)
    if remaining:
        FAILED_FILE.write_text("\n".join(remaining) + "\n", encoding="utf-8")
    else:
        FAILED_FILE.unlink(missing_ok=True)


def read_offset() -> int | None:
    if OFFSET_FILE.exists():
        return int(OFFSET_FILE.read_text().strip())
    return None


def write_offset(offset: int) -> None:
    tmp = OFFSET_FILE.with_suffix(".tmp")
    tmp.write_text(str(offset))
    tmp.replace(OFFSET_FILE)


def sender_label(from_user: dict) -> str:
    uname = from_user.get("username")
    name = " ".join(filter(None, [from_user.get("first_name"), from_user.get("last_name")])).strip()
    parts = []
    if uname:
        parts.append("@" + uname)
    if name:
        parts.append(name)
    parts.append(f"id={from_user.get('id')}")
    return " · ".join(parts)


def handle_message(msg: dict) -> None:
    chat_id = msg["chat"]["id"]
    text = (msg.get("text") or "").strip()
    from_user = msg.get("from") or {}
    sender = sender_label(from_user)

    if not text:
        tg_call("sendMessage", {
            "chat_id": chat_id,
            "text": "Мне нужен текст с email-адресом. Пришли, пожалуйста, email обычным сообщением.",
        })
        return

    if text.startswith("/"):
        if text.split()[0].split("@")[0] in ("/start", "/help"):
            tg_call("sendMessage", {
                "chat_id": chat_id,
                "text": "Привет! Отправь мне любой email-адрес сообщением в этот чат, и я сразу запишу его в Google Таблицу на лист «Задача 2». Отвечу сообщением, когда запись попадёт в таблицу.",
            })
        else:
            tg_call("sendMessage", {
                "chat_id": chat_id,
                "text": "Я принимаю email-адреса. Просто отправь email обычным текстовым сообщением, и я сохраню его в таблицу.",
            })
        return

    flush_failed()

    found = list(dict.fromkeys(EMAIL_RE.findall(text)))
    items = found if found else [text]

    saved = []
    failed = []
    for item in items:
        try:
            res = gs_append(item, sender, text)
            saved.append(item)
            log.info("Saved to sheet row %s: %s from %s", res.get("row"), item, sender)
        except Exception as err:
            log.error("Failed to save %r: %s", item, err)
            save_failed({"email": item, "sender": sender, "raw": text})
            failed.append(item)

    reply_parts = []
    if saved:
        reply_parts.append("Готово, записал в Google Таблицу (лист «Задача 2»):\n" + "\n".join(saved))
    if failed:
        reply_parts.append("Эти записи сейчас не удалось передать в таблицу, я сохранил их в локальный резерв и повторю автоматически:\n" + "\n".join(failed))

    tg_call("sendMessage", {
        "chat_id": chat_id,
        "text": "\n\n".join(reply_parts),
        "reply_to_message_id": msg["message_id"],
    })


def main() -> None:
    me = tg_call("getMe", timeout=15)
    log.info("Bot started: @%s (id=%s)", me.get("username"), me.get("id"))

    offset = read_offset()
    if offset is None:
        # Skip stale updates queued before the very first launch.
        res = tg_call("getUpdates", {"offset": -1, "limit": 1, "timeout": 0}, timeout=15)
        if res:
            offset = res[-1]["update_id"] + 1
        else:
            offset = 0
        write_offset(offset)

    while True:
        try:
            updates = tg_call("getUpdates", {
                "offset": offset,
                "limit": 50,
                "timeout": 45,
                "allowed_updates": ["message"],
            }, timeout=60)
            for upd in updates:
                offset = upd["update_id"] + 1
                write_offset(offset)
                if "message" in upd:
                    try:
                        handle_message(upd["message"])
                    except Exception as err:
                        log.exception("Error handling message: %s", err)
        except Exception as err:
            log.warning("Polling error: %s (retry in 5s)", err)
            time.sleep(5)


if __name__ == "__main__":
    main()
