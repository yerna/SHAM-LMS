"""Адаптер Telegram Bot API (TG-04).

* TelegramAdapter — реальный Bot API (sendMessage, setWebhook) с повтором и ограничением частоты.
* FakeTelegramAdapter — ТЕСТОВЫЙ РЕЖИМ: сообщения записываются в telegram_outbound и видны в портале.
"""
import time

import httpx
from sqlalchemy.orm import Session

from .. import clock
from ..config import get_settings
from ..models import TelegramOutbound


class TelegramUnavailable(Exception):
    pass


class FakeTelegramAdapter:
    mode = "fake"

    def __init__(self, db: Session):
        self.db = db

    def send(self, chat_id: int, text: str):
        self.db.add(TelegramOutbound(chat_id=chat_id, text=text, created_at=clock.now(), mode="fake"))
        self.db.flush()


class TelegramAdapter:
    mode = "telegram"
    _last_sent = 0.0

    def __init__(self, db: Session):
        self.db = db
        self.token = get_settings().telegram_bot_token

    def _call(self, method: str, payload: dict, attempts: int = 3):
        for i in range(attempts):
            wait = 0.05 - (time.time() - TelegramAdapter._last_sent)  # ≤ ~20 сообщений/с
            if wait > 0:
                time.sleep(wait)
            try:
                r = httpx.post(f"https://api.telegram.org/bot{self.token}/{method}", json=payload, timeout=15)
            except httpx.HTTPError:
                time.sleep(2 ** i)
                continue
            TelegramAdapter._last_sent = time.time()
            if r.status_code == 429:
                time.sleep(int(r.json().get("parameters", {}).get("retry_after", 2 ** i)))
                continue
            if r.status_code >= 500:
                time.sleep(2 ** i)
                continue
            return r.json()
        raise TelegramUnavailable(method)

    def send(self, chat_id: int, text: str):
        self._call("sendMessage", {"chat_id": chat_id, "text": text, "disable_web_page_preview": True})
        self.db.add(TelegramOutbound(chat_id=chat_id, text=text, created_at=clock.now(), mode="telegram"))

    def set_webhook(self, url: str):
        s = get_settings()
        return self._call("setWebhook", {"url": url, "secret_token": s.telegram_webhook_secret,
                                         "allowed_updates": ["message", "channel_post"]})


def get_adapter(db: Session):
    s = get_settings()
    if s.telegram_mode == "telegram" and s.telegram_bot_token:
        return TelegramAdapter(db)
    return FakeTelegramAdapter(db)
