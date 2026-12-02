"""Notificaciones. Telegram ahora; otros canales con la misma interfaz (send)."""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Protocol


class Notifier(Protocol):
    def send(self, text: str) -> bool: ...


class Null:
    def __init__(self) -> None:
        self.sent: list[str] = []

    def send(self, text: str) -> bool:
        self.sent.append(text)
        return False


class Telegram:
    """Solo envía mensajes. El token nunca se escribe en el log."""

    def __init__(self, token: str, chat_id: str) -> None:
        self._token = token
        self.chat_id = chat_id

    def send(self, text: str) -> bool:
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{self._token}/sendMessage",
            data=json.dumps({"chat_id": self.chat_id, "text": text[:4000], "disable_web_page_preview": True}).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as res:
                return res.status == 200
        except (urllib.error.URLError, OSError) as e:
            code = getattr(e, "code", None)
            print(f"[atalaya] Telegram no ha aceptado el mensaje ({code or type(e).__name__})")
            return False


def from_env(enabled: bool = True) -> Notifier:
    token = os.environ.get("ATALAYA_TELEGRAM_TOKEN", "").strip()
    chat = os.environ.get("ATALAYA_TELEGRAM_CHAT", "").strip()
    if enabled and token and chat:
        return Telegram(token, chat)
    return Null()
