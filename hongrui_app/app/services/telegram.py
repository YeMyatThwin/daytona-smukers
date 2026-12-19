"""Telegram Bot API transport: send, and long-poll for updates."""
import logging
import threading
import time

import httpx

from app.config import env

log = logging.getLogger(__name__)
logging.getLogger("httpx").setLevel(logging.WARNING)  # its INFO lines contain the bot token


class Telegram:
    def __init__(self):
        self.token = env("TELEGRAM_BOT_TOKEN")
        self.http = httpx.Client(timeout=40)

    def call(self, method: str, files=None, **data) -> dict | None:
        """Returns the result, or None on any failure. Never logs the URL (it holds the token)."""
        if not self.token:
            return None
        url = f"https://api.telegram.org/bot{self.token}/{method}"
        for _ in range(3):
            try:
                r = self.http.post(url, data=data, files=files) if files else self.http.post(url, json=data)
                body = r.json()
            except (httpx.HTTPError, ValueError) as e:
                log.warning("Telegram %s failed: %s", method, type(e).__name__)
                return None
            if body.get("ok"):
                return body
            if r.status_code != 429:
                log.warning("Telegram %s refused: %s", method, body.get("description"))
                return None
            time.sleep(min(30, body.get("parameters", {}).get("retry_after", 1)))
        return None

    def send(self, chat_id: int | None, text: str, buttons: list[tuple[str, str]] | None = None) -> bool:
        if not chat_id:
            return False
        data = {"chat_id": chat_id, "text": text}
        if buttons:
            data["reply_markup"] = {"inline_keyboard": [[{"text": t, "callback_data": d}] for t, d in buttons]}
        time.sleep(0.04)  # stay under ~30 messages a second
        return self.call("sendMessage", **data) is not None

    def send_voice(self, chat_id: int, ogg: bytes) -> bool:
        return self.call("sendVoice", files={"voice": ("alert.ogg", ogg, "audio/ogg")}, chat_id=chat_id) is not None

    def poll(self, handle, stop: threading.Event) -> None:
        offset = 0
        while not stop.is_set():
            r = self.call("getUpdates", offset=offset, timeout=25, allowed_updates=["message", "callback_query"])
            if r is None:
                stop.wait(5)
                continue
            for u in r["result"]:
                offset = u["update_id"] + 1
                try:
                    handle(u)
                except Exception:
                    log.exception("Could not handle a Telegram update")
