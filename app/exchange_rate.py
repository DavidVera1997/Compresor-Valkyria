"""Tasa USD → CUP del canal de la tasa representativa (misma que el otro bot).

Sin tasa, el usuario que paga en CUP tendría que buscarla por su cuenta y
mandaría una cantidad equivocada. Se lee de la **vista web pública** del canal
(``t.me/s/<canal>``); un bot no puede leer el historial de un canal aunque sea
admin. Como red de seguridad, si el bot recibe un post del canal (es admin) o
alguien le reenvía el mensaje de la tasa, también se guarda.

La última tasa buena se guarda en ``data/exchange_rate.json`` para sobrevivir
a un reinicio. Si no hay tasa no se inventa ninguna: se muestra el importe en
USD y se avisa en el registro.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import html as html_lib
import json
import logging
import os
import re
import time
import urllib.request
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

ENABLED = os.environ.get("EXCHANGE_RATE_ENABLED", "1").strip().lower() not in (
    "0",
    "false",
    "no",
    "off",
    "",
)
CHANNEL = (
    os.environ.get("EXCHANGE_RATE_CHANNEL", "@exchange_seguro_criptos_Cuba").strip()
    or "@exchange_seguro_criptos_Cuba"
)
MAX_AGE_HOURS = float(os.environ.get("EXCHANGE_RATE_MAX_AGE_HOURS", "26"))
# Un refresco al día a la hora de Cuba (8:00 por defecto). La zona horaria
# viene de tzdata; si falta, se usa UTC-5 fijo.
TIMEZONE = os.environ.get("EXCHANGE_RATE_TIMEZONE", "America/Havana")
REFRESH_HOUR = int(os.environ.get("EXCHANGE_RATE_HOUR", "8")) % 24

_CACHE_FILE = (
    Path(os.environ.get("DATA_DIR", str(Path(__file__).resolve().parent.parent / "data")))
    / "exchange_rate.json"
)

_RATE_RE = re.compile(
    r"(\d[\d.,]*)\s*([A-Z]{2,6})\s*=\s*(\d[\d.,]*)\s*CUP", re.IGNORECASE
)
_MARKER_RE = re.compile(r"TASA\s+REPRESENTATIVA", re.IGNORECASE)
_WIDGET_RE = re.compile(
    r'<div class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', re.S
)
_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

_SNAPSHOT: dict = {"rates": {}, "date": None, "fetched_at": 0.0}
_LOCK: Optional[asyncio.Lock] = None

# La caché se lee ya al importar: así la tasa está disponible en cuanto
# arranca el bot, sin esperar al refresco en segundo plano.


def _lock() -> asyncio.Lock:
    global _LOCK
    if _LOCK is None:
        _LOCK = asyncio.Lock()
    return _LOCK


def _rate_number(raw: str) -> float:
    """Interpreta "730", "1.250" o "730.5" (el último decimal solo si no son 3 dígitos)."""
    text = re.sub(r"[^\d.,]", "", raw or "")
    if not text:
        return 0.0
    match = re.search(r"[.,](\d+)$", text)
    if match and len(match.group(1)) != 3:
        miles = text[: match.start()].replace(".", "").replace(",", "")
        try:
            return float(f"{miles}.{match.group(1)}")
        except ValueError:
            return 0.0
    try:
        return float(text.replace(".", "").replace(",", ""))
    except ValueError:
        return 0.0


def parse_rates(text: str) -> dict[str, float]:
    """Extrae ``{"USD": 730.0, "EUR": 840.0}`` del mensaje de la tasa."""
    if not text or not _MARKER_RE.search(text):
        return {}
    rates: dict[str, float] = {}
    for _amount, code, value in _RATE_RE.findall(text):
        number = _rate_number(value)
        if number >= 1:
            rates[code.upper()] = number
    return rates


def parse_date(text: str) -> Optional[str]:
    match = re.search(r"(\d{4})-(\d{2})-(\d{2})", text or "")
    return match.group(0) if match else None


def _load_cache() -> None:
    try:
        data = json.loads(_CACHE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if isinstance(data, dict) and data.get("rates"):
        _SNAPSHOT.update(
            rates=data["rates"],
            date=data.get("date"),
            fetched_at=float(data.get("fetched_at") or 0.0),
        )
        logger.info(
            "Tasa cargada de la caché: 1 USD = %s CUP (%s)",
            _SNAPSHOT["rates"].get("USD"),
            _SNAPSHOT.get("date") or "sin fecha",
        )


def _save_cache() -> None:
    try:
        _CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        _CACHE_FILE.write_text(
            json.dumps(_SNAPSHOT, ensure_ascii=False), encoding="utf-8"
        )
    except OSError:
        logger.debug("No se pudo guardar la tasa en la caché", exc_info=True)


def usd_rate() -> Optional[float]:
    value = _SNAPSHOT.get("rates", {}).get("USD")
    return float(value) if value else None


def rate_age_hours() -> Optional[float]:
    fetched = _SNAPSHOT.get("fetched_at")
    if not fetched:
        return None
    return (time.time() - float(fetched)) / 3600


def is_stale() -> bool:
    age = rate_age_hours()
    return age is None or age > MAX_AGE_HOURS


def to_cup(amount_cents: int) -> Optional[int]:
    rate = usd_rate()
    if not rate:
        return None
    return int(round(amount_cents / 100 * rate))


def format_cup(amount: int) -> str:
    """Cantidad plana (sin separador de miles): se pega en la app del banco."""
    return str(int(amount))


def rate_line() -> str:
    rate = usd_rate()
    if not rate:
        return ""
    line = f"💱 <b>1 USD = {int(rate)} CUP</b>"
    if _SNAPSHOT.get("date"):
        line += f" <i>(tasa del {_SNAPSHOT['date']})</i>"
    return line


def _load_on_import() -> None:
    if ENABLED:
        _load_cache()


_load_on_import()


def _channel_name() -> str:
    name = (CHANNEL or "").strip().lstrip("@")
    for prefix in ("https://t.me/", "http://t.me/", "t.me/"):
        if name.lower().startswith(prefix):
            name = name[len(prefix):]
    return name.strip("/")


def channel_name() -> str:
    return _channel_name()


def channel_url() -> str:
    return f"https://t.me/s/{_channel_name()}"


def _html_to_text(fragment: str) -> str:
    text = re.sub(r"<br\s*/?>", "\n", fragment)
    text = re.sub(r"</p>", "\n", text)
    text = re.sub(r"<[^>]+>", "", text)
    return html_lib.unescape(text).strip()


def fetch_public_messages(timeout: float = 15.0) -> list[str]:
    """Lee la vista web del canal (de más nuevo a más viejo)."""
    request = urllib.request.Request(
        channel_url(),
        headers={
            "User-Agent": _UA,
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "es,en;q=0.8",
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        page = response.read().decode("utf-8", "replace")
    return [_html_to_text(fragment) for fragment in _WIDGET_RE.findall(page)]


def store_from_text(text: str, source: str = "") -> bool:
    """Guarda la tasa de un texto con el formato del canal."""
    rates = parse_rates(text or "")
    if not rates or "USD" not in rates:
        return False
    _SNAPSHOT["rates"] = rates
    _SNAPSHOT["date"] = parse_date(text or "")
    _SNAPSHOT["fetched_at"] = time.time()
    _save_cache()
    logger.info(
        "Tasa guardada (%s): 1 USD = %s CUP (%s)",
        source or "manual",
        rates["USD"],
        _SNAPSHOT["date"] or "sin fecha",
    )
    return True


def set_manual_rate(value: float) -> bool:
    """Fija la tasa a mano (el canal no responde o hay un valor mejor)."""
    try:
        rate = float(value)
    except (TypeError, ValueError):
        return False
    if rate < 1:
        return False
    _SNAPSHOT["rates"] = {**_SNAPSHOT.get("rates", {}), "USD": rate}
    _SNAPSHOT["date"] = time.strftime("%Y-%m-%d", time.localtime())
    _SNAPSHOT["fetched_at"] = time.time()
    _save_cache()
    logger.info("Tasa fijada a mano: 1 USD = %s CUP", rate)
    return True


def _local_now() -> dt.datetime:
    try:
        from zoneinfo import ZoneInfo

        return dt.datetime.now(ZoneInfo(TIMEZONE))
    except Exception:
        return dt.datetime.now(dt.timezone(dt.timedelta(hours=-5)))


def next_refresh_seconds() -> float:
    """Segundos hasta el próximo refresco (hoy o mañana a REFRESH_HOUR)."""
    now = _local_now()
    target = now.replace(
        hour=REFRESH_HOUR, minute=0, second=0, microsecond=0
    )
    if target <= now:
        target += dt.timedelta(days=1)
    return max(60.0, (target - now).total_seconds())


def next_refresh_label() -> str:
    now = _local_now()
    target = now.replace(
        hour=REFRESH_HOUR, minute=0, second=0, microsecond=0
    )
    if target <= now:
        target += dt.timedelta(days=1)
    return target.strftime("%d/%m %H:%M") + f" ({TIMEZONE})"


async def refresh(force: bool = False) -> bool:
    """Relee el canal. Nunca lanza: sin tasa se sigue en USD."""
    if not ENABLED or not _channel_name():
        return False
    async with _lock():
        age = rate_age_hours()
        if not force and age is not None and age <= MAX_AGE_HOURS:
            return True
        try:
            messages = await asyncio.to_thread(fetch_public_messages)
        except Exception:
            logger.warning(
                "No se pudo leer la tasa en %s", channel_url(), exc_info=True
            )
            return False
        for text in messages:
            if store_from_text(text, source=f"web:{_channel_name()}"):
                return True
        logger.warning("La vista web de %s no trae la tasa", channel_url())
        return False


async def ensure_fresh() -> bool:
    """Relee la tasa si está vieja; ``True`` si hay tasa utilizable."""
    if not ENABLED:
        return False
    age = rate_age_hours()
    if usd_rate() and age is not None and age <= MAX_AGE_HOURS:
        return True
    await refresh(force=True)
    return usd_rate() is not None


async def _loop() -> None:
    while True:
        try:
            # Al arrancar se lee de una vez y luego una vez al día.
            await refresh(force=True)
        except Exception:
            logger.debug("Fallo refrescando la tasa", exc_info=True)
        await asyncio.sleep(next_refresh_seconds())


def start() -> Optional[asyncio.Task]:
    """Carga la caché y arranca el refresco periódico."""
    if not ENABLED:
        logger.info("Tipo de cambio: desactivado")
        return None
    logger.info(
        "Tipo de cambio: canal %s, refresco diario a las %02d:00 (%s), "
        "edad máxima %.0f h",
        channel_url(),
        REFRESH_HOUR,
        TIMEZONE,
        MAX_AGE_HOURS,
    )
    return asyncio.create_task(_loop(), name="exchange-rate")
