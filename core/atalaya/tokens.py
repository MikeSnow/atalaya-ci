"""Caducidad de los tokens de GitHub (fine-grained). GitHub la devuelve en la cabecera
`github-authentication-token-expiration` de cualquier respuesta hecha con el token.

La comprobación diaria mira ATALAYA_PUBLISH_TOKEN (el que publica Releases y datos): si caduca en 30 días o menos
lo pone en el resumen y avisa por Telegram los días 30, 14, 7, 3, 2, 1 y 0 (y cada día una vez caducado).
"""
from __future__ import annotations

import time
import urllib.error
import urllib.request

WARN_DAYS = {30, 14, 7, 3, 2, 1, 0}
_FORMATS = ("%Y-%m-%d %H:%M:%S UTC", "%Y-%m-%d %H:%M:%S %z", "%Y-%m-%dT%H:%M:%SZ")


def parse_expiration(value: str) -> float | None:
    import calendar
    import datetime
    value = value.strip()
    for fmt in _FORMATS:
        try:
            if "%z" in fmt:
                return datetime.datetime.strptime(value, fmt).timestamp()
            return float(calendar.timegm(time.strptime(value, fmt)))
        except ValueError:
            continue
    return None


def expiration(token: str, api: str = "https://api.github.com") -> float | None:
    """Fecha de caducidad (epoch) o None si no caduca / no se sabe. Nunca muestra el token."""
    req = urllib.request.Request(api + "/rate_limit", headers={
        "Authorization": f"Bearer {token}", "User-Agent": "atalaya", "Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            header = r.headers.get("github-authentication-token-expiration")
    except (urllib.error.URLError, OSError):
        return None
    return parse_expiration(header) if header else None


def days_left(exp: float, now: float | None = None) -> int:
    return int((exp - (now or time.time())) // 86400)


def message(name: str, label: str, days: int) -> str:
    if days < 0:
        return f"⛔ {label}: el token {name} ha caducado. Renuévalo (tools/publish_token_setup.py)."
    when = "hoy" if days == 0 else f"en {days} {'día' if days == 1 else 'días'}"
    return f"🔑 {label}: el token {name} caduca {when}. Renuévalo antes (tools/publish_token_setup.py)."


def check(tokens: dict[str, str], label: str, notifier=None, now: float | None = None,
          lookup=expiration) -> list[str]:
    """Mensajes de los tokens que caducan pronto; avisa por Telegram los días señalados."""
    out = []
    for name, token in tokens.items():
        if not token:
            continue
        exp = lookup(token)
        if exp is None:
            continue
        days = days_left(exp, now)
        if days > 30:
            continue
        text = message(name, label, days)
        out.append(text)
        if notifier is not None and (days in WARN_DAYS or days < 0):
            notifier.send(text)
    return out
