from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent

load_dotenv(BASE_DIR / ".env")

MB = 1024 * 1024


def _get_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise SystemExit(f"La variable {name} debe ser un número entero.") from exc


def _get_float(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise SystemExit(f"La variable {name} debe ser un número.") from exc


def _get_str(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def _parse_sizes(raw: str) -> tuple[int, ...]:
    sizes: list[int] = []
    for chunk in raw.replace(",", " ").split():
        try:
            value = int(chunk)
        except ValueError as exc:
            raise SystemExit(f"SIZE_OPTIONS contiene un valor inválido: {chunk!r}") from exc
        if not 10 <= value <= 2000:
            raise SystemExit("SIZE_OPTIONS admite tamaños entre 10 y 2000 MB.")
        if value not in sizes:
            sizes.append(value)
    return tuple(sizes) or (240, 480, 700)


def _parse_owners(raw: str) -> frozenset[int]:
    owners: set[int] = set()
    for chunk in raw.replace(",", " ").split():
        try:
            owners.add(int(chunk))
        except ValueError as exc:
            raise SystemExit(f"OWNER contiene un ID inválido: {chunk!r}") from exc
    return frozenset(owners)


@dataclass(frozen=True)
class Settings:
    bot_token: str
    bot_api_url: str
    bot_api_dir: Path
    owners: frozenset[int]
    data_dir: Path
    crf: int
    preset: str
    max_width: int
    max_height: int
    audio_bitrate: str
    size_options: tuple[int, ...]
    max_input_mb: int
    max_queue: int
    encode_threads: int
    min_free_mem_mb: int
    min_free_disk_mb: int
    log_level: str
    log_max_mb: int
    log_backups: int
    purchases_enabled: bool = True

    @property
    def jobs_dir(self) -> Path:
        return self.data_dir / "jobs"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def log_file(self) -> Path:
        return self.logs_dir / "bot.log"

    @property
    def heartbeat_file(self) -> Path:
        return self.data_dir / "heartbeat"

    @property
    def max_input_bytes(self) -> int:
        return self.max_input_mb * MB


def load_settings() -> Settings:
    token = _get_str("BOT_TOKEN")
    if not token:
        raise SystemExit(
            "Falta BOT_TOKEN. Copia .env.example a .env y pega el token de @BotFather."
        )

    preset = _get_str("PRESET", "veryfast")
    allowed_presets = {
        "ultrafast",
        "superfast",
        "veryfast",
        "faster",
        "fast",
        "medium",
        "slow",
        "slower",
        "veryslow",
    }
    if preset not in allowed_presets:
        raise SystemExit(
            f"PRESET inválido: {preset}. Valores permitidos: {', '.join(sorted(allowed_presets))}"
        )

    crf = _get_int("CRF", 24)
    if not 0 <= crf <= 51:
        raise SystemExit("CRF debe estar entre 0 y 51 (23-28 es lo habitual).")

    max_input_mb = _get_int("MAX_INPUT_MB", 4096)
    if not 1 <= max_input_mb <= 4096:
        raise SystemExit(
            "MAX_INPUT_MB debe estar entre 1 y 4096: 4 GB es el máximo que "
            "puede subir un usuario con Telegram Premium."
        )

    settings = Settings(
        bot_token=token,
        # Vacío = api.telegram.org. Con servidor local: http://telegram-bot-api:8081
        bot_api_url=_get_str("BOT_API_URL").rstrip("/"),
        # Ruta del volumen del servidor local, montada también en el bot.
        bot_api_dir=Path(
            _get_str("BOT_API_DIR", "/var/lib/telegram-bot-api")
        ).resolve(),
        owners=_parse_owners(_get_str("OWNER")),
        data_dir=Path(_get_str("DATA_DIR", str(BASE_DIR / "data"))).resolve(),
        crf=crf,
        preset=preset,
        max_width=_get_int("MAX_WIDTH", 1920),
        max_height=_get_int("MAX_HEIGHT", 1080),
        audio_bitrate=_get_str("AUDIO_BITRATE", "160k"),
        size_options=_parse_sizes(_get_str("SIZE_OPTIONS", "240,480,700")),
        max_input_mb=max_input_mb,
        max_queue=_get_int("MAX_QUEUE", 8),
        encode_threads=max(1, _get_int("ENCODE_THREADS", 2)),
        min_free_mem_mb=_get_int("MIN_FREE_MEM_MB", 250),
        min_free_disk_mb=_get_int("MIN_FREE_DISK_MB", 512),
        log_level=_get_str("LOG_LEVEL", "INFO").upper(),
        log_max_mb=_get_int("LOG_MAX_MB", 5),
        log_backups=_get_int("LOG_BACKUPS", 3),
        purchases_enabled=_get_str("PURCHASES_ENABLED", "1").strip().lower()
        not in ("0", "false", "no", "off"),
    )

    for directory in (settings.data_dir, settings.jobs_dir, settings.logs_dir):
        directory.mkdir(parents=True, exist_ok=True)

    return settings
