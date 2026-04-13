from __future__ import annotations

from datetime import datetime
import logging
from pathlib import Path

import requests

from rans.core.interfaces import Notifier

logger = logging.getLogger(__name__)


class TelegramNotifier(Notifier):
    def __init__(
        self,
        bot_token: str,
        chat_id: str,
        fallback_file: Path | None = None,
    ) -> None:
        self.url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
        self.chat_id = chat_id
        self.fallback_file = fallback_file

    def alert(self, message: str) -> None:
        payload = {
            "chat_id": self.chat_id,
            "text": message,
            "parse_mode": "Markdown",
            "disable_web_page_preview": True,
        }
        try:
            r = requests.post(self.url, json=payload, timeout=10)
            r.raise_for_status()
        except Exception as exc:
            logger.exception("Telegram alert failed: %s", exc)
            self._write_fallback(message)

    def ping(self) -> bool:
        """Send a test message. Returns True if Telegram is reachable."""
        try:
            r = requests.post(self.url, json={
                "chat_id": self.chat_id,
                "text": "RANS2025: startup ping — Telegram delivery confirmed.",
            }, timeout=10)
            r.raise_for_status()
            return True
        except Exception as exc:
            logger.warning("Telegram ping failed — alerts will use fallback log: %s", exc)
            return False

    def _write_fallback(self, message: str) -> None:
        if self.fallback_file is None:
            return
        try:
            self.fallback_file.parent.mkdir(parents=True, exist_ok=True)
            ts = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
            with self.fallback_file.open("a", encoding="utf-8") as fh:
                fh.write(f"[{ts}] {message}\n")
        except Exception as exc:
            logger.error("Failed to write alert to fallback log %s: %s", self.fallback_file, exc)


class NullNotifier(Notifier):
    def alert(self, message: str) -> None:
        logger.info("Notifier disabled: %s", message)
