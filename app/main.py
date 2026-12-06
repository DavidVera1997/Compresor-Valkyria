from __future__ import annotations

import asyncio
import html
import io
import logging
import re
import shlex
import shutil
import time
import uuid
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import AsyncGenerator, Optional

import aiofiles
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ParseMode
from aiogram.filters import Command
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaVideo,
    Message,
)

from .compressor import (
    MB,
    CompressError,
    MediaInfo,
    Track,
    available_memory_mb,
    compress,
    free_disk_mb,
    probe,
)
from . import exchange_rate
from .config import Settings, load_settings
from .logs import setup_logging
from .monetization import (
    FREE_MAX_INPUT_MB,
    FREE_WEEKLY_COMPRESSIONS,
    PLAN_FREE,
    PaymentsDB,
)
from .purchases import PurchaseFlow

COMMANDS = (
    "start",
    "help",
    "ping",
    "status",
    "id",
    "clear",
    "logs",
    "getcode",
    "setcode",
)

VIDEO_EXTENSIONS = {
    ".mp4",
    ".m4v",
    ".mkv",
    ".mov",
    ".avi",
    ".webm",
    ".flv",
    ".wmv",
    ".mpg",
    ".mpeg",
    ".ts",
    ".mts",
    ".m2ts",
    ".3gp",
    ".ogv",
}

# Límite de subida de la Bot API (también con servidor local).
TELEGRAM_UPLOAD_LIMIT_MB = 2000

# Telegram recorta los nombres de archivo a 60 caracteres (extensión incluida).
TELEGRAM_FILENAME_LIMIT = 60

SELECTION_TIMEOUT = 600  # segundos para elegir pistas antes de usar los valores por defecto.

SELECTION_PAGE_SIZE = 6  # pistas por página en el panel de selección.

# Teclado vacío: quita el botón de cancelar al terminar o fallar.
EMPTY_MARKUP = InlineKeyboardMarkup(inline_keyboard=[])

# Segundos entre ediciones del mensaje de estado. Telegram limita las ediciones
# por minuto, así que conviene no bajar de ~9 s.
STATUS_INTERVAL = 9.0

class UserError(RuntimeError):
    """Problema que se puede explicar directamente al usuario."""


class SelectionCancelled(Exception):
    """El usuario canceló la selección de pistas."""


class JobCancelled(Exception):
    """El usuario canceló el trabajo desde el mensaje de estado."""


def human_size(num: int) -> str:
    # Unidades decimales (1 MB = 1.000.000 B): así los tamaños coinciden con
    # los que muestra Telegram y con los MB de los planes.
    value = float(num)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1000 or unit == "TB":
            return f"{value:.2f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1000
    return f"{value:.2f} TB"


def human_duration(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}h {minutes:02d}m {secs:02d}s"
    if minutes:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


def progress_bar(percent: Optional[float], width: int = 12) -> str:
    if percent is None:
        return "░" * width
    pct = max(0.0, min(100.0, percent))
    filled = int(round(pct / 100 * width))
    if 0 < pct < 100:
        filled = min(width - 1, max(1, filled))
    return "█" * filled + "░" * (width - filled)


class RateMeter:
    """Estima el tiempo restante con el ritmo medio desde que empezó la fase."""

    def __init__(self) -> None:
        self.started = time.monotonic()

    def remaining(self, done: float, total: float) -> Optional[float]:
        if done <= 0 or total <= 0 or done >= total:
            return None
        elapsed = time.monotonic() - self.started
        if elapsed <= 0:
            return None
        rate = done / elapsed
        if rate <= 0:
            return None
        return (total - done) / rate


def safe_filename(name: str) -> str:
    raw = Path(name or "").name.strip()
    raw = re.sub(r"[^\w.\-() ]+", "_", raw, flags=re.UNICODE)
    raw = raw.replace("..", "_").strip(" .")
    if not raw:
        return "video.mp4"
    # Telegram corta los nombres largos: conservamos siempre la extensión.
    suffix = Path(raw).suffix
    if suffix and len(suffix) <= 6:
        stem = raw[: -len(suffix)]
        budget = TELEGRAM_FILENAME_LIMIT - len(suffix)
        return f"{stem[:budget].rstrip(' ._-') or 'video'}{suffix}"
    return raw[:TELEGRAM_FILENAME_LIMIT] or "video.mp4"


def safe_stem(name: str) -> str:
    """Nombre base sin la extensión de vídeo (los títulos no son rutas)."""
    stem = Path(name or "").name.strip()
    suffix = Path(stem).suffix.lower()
    if suffix in VIDEO_EXTENSIONS:
        stem = stem[: -len(suffix)]
    stem = re.sub(r"[^\w.\-() ]+", "_", stem, flags=re.UNICODE).strip(" .")
    return stem[:120] or "video"


def caption_title(caption: Optional[str]) -> str:
    """Título visible del vídeo: primera línea útil del pie de foto.

    Telegram recorta el nombre de los archivos a 60 caracteres y algunos
    canales añaden promociones al nombre original, así que el pie de foto es
    la fuente más fiable del título que ve el usuario.
    """
    for line in (caption or "").splitlines():
        line = line.strip()
        # Ignora líneas vacías o que solo tienen emojis/enlaces decorativos.
        if not line or not re.search(r"\w", line):
            continue
        # Quita etiquetas técnicas tipo [1080p], [Aud Latino] o [Multi Sub].
        cleaned = re.sub(r"\s*\[[^\]]*\]", "", line).strip()
        return cleaned or line
    return ""


def output_filename(base: str) -> str:
    """Nombre del MP4 final, con «_comprimido» y dentro del límite de Telegram."""
    suffix = "_comprimido.mp4"
    stem = safe_stem(base)
    budget = TELEGRAM_FILENAME_LIMIT - len(suffix)
    if len(stem) > budget:
        cut = stem[:budget]
        space = cut.rfind(" ")
        if space >= budget // 2:
            cut = cut[:space]
        stem = cut.rstrip(" ._-") or "video"
    return f"{stem}{suffix}"


def final_caption(
    *,
    title: str = "",
    input_size: int,
    final_size: int,
    reduction: float,
    encode_elapsed: float,
    audio_line: str,
    subtitle_line: str,
    note: str = "",
) -> str:
    """Pie del vídeo: título arriba (fuera de la cita) y resumen en cita."""
    quote = [
        f"🎬 Antes: {human_size(input_size)}",
        f"📦 Después: {human_size(final_size)} (−{reduction:.1f}%)",
        audio_line,
        subtitle_line,
        f"⏱ Compresión en: {human_duration(encode_elapsed)}",
    ]
    if note:
        quote += ["", f"⚠️ {html.escape(note)}"]
    body = "<blockquote>" + "\n".join(quote) + "</blockquote>"
    clean_title = " ".join((title or "").split())
    return f"<b>{html.escape(clean_title)}</b>\n\n{body}" if clean_title else body


def cancel_markup(job_id: str) -> InlineKeyboardMarkup:
    """Botón de cancelar del mensaje de estado del trabajo."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✖️ Cancelar", callback_data=f"abort:{job_id}"
                )
            ]
        ]
    )


def track_button_label(track: Track, limit: int = 30) -> str:
    """Solo el idioma o título de la pista; vacío si no trae nombre."""
    name = track.label
    if name == "Pista sin idioma":
        return ""
    if len(name) > limit:
        name = name[: limit - 1].rstrip() + "…"
    return name


def track_button_text(track: Track, prefix: str, selected: bool) -> str:
    """Texto del botón: marca de selección, número e idioma si lo hay."""
    label = track_button_label(track)
    text = ("✅ " if selected else "") + prefix
    return f"{text} · {label}" if label else text


def chunked(items: list, size: int) -> list[list]:
    return [items[index : index + size] for index in range(0, len(items), size)]


def page_count(total: int) -> int:
    return max(1, (total + SELECTION_PAGE_SIZE - 1) // SELECTION_PAGE_SIZE)


def page_bounds(total: int, page: int) -> tuple[int, int]:
    """Página válida y posición inicial de la lista para esa página."""
    page = max(0, min(page, page_count(total) - 1))
    return page, page * SELECTION_PAGE_SIZE


def selection_summary(
    info: MediaInfo,
    audio_index: Optional[int],
    subtitle_index: Optional[int],
) -> str:
    """Resumen de las pistas elegidas, con el que cierra el panel."""
    audio = next((t for t in info.audio if t.index == audio_index), None)
    subtitle = next((t for t in info.subtitles if t.index == subtitle_index), None)
    return (
        "✅ <b>Pistas seleccionadas</b>\n\n"
        f"🎧 Audio: {html.escape(audio.label) if audio else 'Sin audio'}\n"
        f"💬 Subtítulos: {html.escape(subtitle.label) if subtitle else 'Desactivados'}"
    )


class StatusEditor:
    """Edita el mensaje de estado con límite de frecuencia para no saturar Telegram."""

    def __init__(
        self,
        bot: Bot,
        chat_id: int,
        message_id: int,
        interval: float = STATUS_INTERVAL,
        header: str = "",
    ):
        self.bot = bot
        self.chat_id = chat_id
        self.message_id = message_id
        self.interval = interval
        self.header = header
        self._last = 0.0
        self._closed = False

    def close(self) -> None:
        """Los avisos ya encolados no deben pisar el mensaje final."""
        self._closed = True

    async def set(self, text: str, force: bool = False) -> None:
        if self._closed:
            return
        now = time.monotonic()
        if not force and now - self._last < self.interval:
            return
        self._last = now
        if self.header:
            text = f"{self.header}\n\n{text}"
        try:
            await self.bot.edit_message_text(
                chat_id=self.chat_id, message_id=self.message_id, text=text
            )
        except Exception:
            # El mensaje pudo borrarse o Telegram limitó la edición: no es crítico.
            pass


class ProgressInputFile(FSInputFile):
    """FSInputFile que avisa del progreso mientras la Bot API sube el archivo."""

    def __init__(self, path: Path, total: int, on_progress, cancel=None) -> None:
        super().__init__(path, filename=Path(path).name, chunk_size=1024 * 1024)
        self.total = total
        self.sent = 0
        self.on_progress = on_progress
        self.cancel = cancel

    async def read(self, bot: Bot) -> AsyncGenerator[bytes, None]:
        async with aiofiles.open(self.path, "rb") as handle:
            while chunk := await handle.read(self.chunk_size):
                if self.cancel is not None and self.cancel():
                    raise JobCancelled()
                self.sent += len(chunk)
                self.on_progress(self.sent, self.total)
                yield chunk


@dataclass
class Job:
    id: str
    chat_id: int
    message_id: int
    status_id: int
    user_id: int
    file_id: str
    file_name: str
    size: int
    title: str = ""
    audio_index: Optional[int] = None
    subtitle_index: Optional[int] = None
    target_size_mb: Optional[int] = None
    cancelled: bool = False
    process: Optional[asyncio.subprocess.Process] = None
    quota_charged: bool = False
    sent_ok: bool = False
    selection_message_id: int = 0


@dataclass
class SelectionState:
    job: Job
    info: MediaInfo
    future: asyncio.Future
    message_id: int = 0
    audio_index: Optional[int] = None
    subtitle_index: Optional[int] = None
    target_size_mb: Optional[int] = None
    step: str = "audio"
    audio_page: int = 0
    subtitle_page: int = 0
    done: bool = False


class CompressorBot:
    def __init__(self, settings: Settings, log: logging.Logger):
        self.settings = settings
        self.log = log

        if settings.bot_api_url:
            session = AiohttpSession(
                api=TelegramAPIServer.from_base(settings.bot_api_url, is_local=True),
                timeout=300,
            )
        else:
            session = AiohttpSession(timeout=300)
        self.bot = Bot(
            token=settings.bot_token,
            session=session,
            default=DefaultBotProperties(parse_mode=ParseMode.HTML),
        )
        self.dp = Dispatcher()
        self.queue: asyncio.Queue[Job] = asyncio.Queue()
        self.pending_ids: set[str] = set()
        self.selections: dict[str, SelectionState] = {}
        self.jobs: dict[str, Job] = {}
        self.current: Optional[Job] = None
        self.custom_args = ""
        self.started_at = time.time()
        self._worker_task: Optional[asyncio.Task] = None
        self._heartbeat_task: Optional[asyncio.Task] = None
        self._rate_task: Optional[asyncio.Task] = None
        self.purchases_enabled = settings.purchases_enabled
        self.payments_db = PaymentsDB(settings.data_dir / "payments.db")
        # Las compras se registran antes que el catch-all de mensajes: si no,
        # el comprobante (foto) caería en el aviso de «envíame un vídeo».
        self.purchases = PurchaseFlow(self)
        self._register_handlers()

    # ------------------------------------------------------------------ setup

    def is_owner(self, user_id: int) -> bool:
        return not self.settings.owners or user_id in self.settings.owners

    def is_admin(self, user_id: int) -> bool:
        return user_id in self.settings.owners

    def input_limit_mb(self, user_id: int) -> int:
        """Tope de entrada: el propietario puede usar el máximo del bot."""
        if self.is_admin(user_id):
            return self.settings.max_input_mb
        return self.payments_db.max_input_mb(
            user_id, self.settings.max_input_mb
        )

    def _register_handlers(self) -> None:
        self.dp.message.register(self.on_command, Command(*COMMANDS))
        self.dp.message.register(self.on_message)
        self.dp.callback_query.register(
            self.on_callback, F.data.startswith("sel:")
        )
        self.dp.callback_query.register(
            self.on_abort, F.data.startswith("abort")
        )

    async def _require_owner(self, message: Message) -> bool:
        if self.is_owner(message.from_user.id if message.from_user else 0):
            return True
        await message.reply("⛔ Este comando es solo para el propietario del bot.")
        return False

    # --------------------------------------------------------------- commands

    async def on_command(self, message: Message) -> None:
        if message.chat.type != "private":
            return
        raw = (message.text or "").strip()
        head, _, rest = raw.partition(" ")
        command = head.split("@", 1)[0].lstrip("/").lower()
        args = rest.strip()

        handlers = {
            "start": self.cmd_start,
            "help": self.cmd_help,
            "ping": self.cmd_ping,
            "status": self.cmd_status,
            "id": self.cmd_id,
            "clear": self.cmd_clear,
            "logs": self.cmd_logs,
            "getcode": self.cmd_getcode,
            "setcode": self.cmd_setcode,
        }
        handler = handlers.get(command)
        if handler is None:
            return
        try:
            await handler(message, args)
        except Exception:
            self.log.exception("Error ejecutando el comando /%s", command)
            await message.reply(
                "❌ Ocurrió un error inesperado. Revisa /logs si eres el propietario."
            )

    def welcome_text(
        self,
        first_name: Optional[str] = None,
        max_input_mb: Optional[int] = None,
        owner: bool = False,
        plan_id: str = PLAN_FREE,
    ) -> str:
        settings = self.settings
        limit_mb = max_input_mb or settings.max_input_mb
        name = (first_name or "").strip()
        greeting = (
            f"👋 ¡Hola {html.escape(name)}! "
            "¡Bienvenido a <b>Compresor Valkyria</b>!"
            if name
            else "👋 ¡Bienvenido a <b>Compresor Valkyria</b>!"
        )
        owner_note = ""
        if not settings.owners:
            owner_note = (
                "\n\n⚠️ <b>El bot está abierto a cualquier usuario.</b> "
                "Configura <code>OWNER</code> con tu ID (lo ves con /id) para restringirlo."
            )
        if owner:
            plan_line = "• Tú no tienes límites de compresiones."
        elif plan_id == PLAN_FREE:
            plan_line = (
                f"• Plan gratis: <b>{FREE_WEEKLY_COMPRESSIONS} vídeo por semana</b> "
                f"de hasta <b>{FREE_MAX_INPUT_MB} MB</b>."
            )
        else:
            plan_line = (
                f"• Tu plan permite vídeos de hasta <b>{limit_mb} MB</b>."
            )
        return (
            f"{greeting}\n\n"
            "Soy un bot de Telegram para comprimir videos reduciendo su peso "
            "hasta en un <b>90%</b>, para que puedas descargarlo rápido y "
            "ahorrar datos móviles.\n\n"
            "<blockquote>📹 Envíame un vídeo y te lo devuelvo comprimido y "
            "reproducible en Telegram.</blockquote>\n\n"
            f"{plan_line}\n"
            "• ¿Necesitas más? Pulsa <b>💎 COMPRAR PLAN</b> para ver los planes.\n\n"
            "❤️ Hecho por: @Proyecto_Valkyria\n"
            "🤖 Más bots: @Valkyrias_Bots"
            f"{owner_note}"
        )

    async def cmd_start(self, message: Message, args: str) -> None:
        user_id = message.from_user.id if message.from_user else 0
        self.payments_db.get_or_create_user(
            user_id,
            message.from_user.first_name or "" if message.from_user else "",
            message.from_user.username or "" if message.from_user else "",
        )
        limit_mb = self.input_limit_mb(user_id)
        await message.reply(
            self.welcome_text(
                message.from_user.first_name if message.from_user else None,
                limit_mb,
                owner=self.is_owner(user_id),
                plan_id=self.payments_db.active_plan(user_id),
            ),
            reply_markup=self.purchases.welcome_markup(user_id),
        )

    async def cmd_help(self, message: Message, args: str) -> None:
        if not await self._require_owner(message):
            return
        settings = self.settings
        await message.reply(
            "📖 <b>Ayuda</b>\n\n"
            "<b>Uso</b>\n"
            "1. Envía el vídeo como vídeo o como archivo.\n"
            "2. Elige primero el audio y después los subtítulos.\n"
            "3. Pulsa <b>Comprimir</b> y espera el resultado.\n\n"
            "<b>Calidad</b>\n"
            f"Siempre automática con x264 CRF {settings.crf}: la mejor calidad "
            "con un peso razonable. No hay que elegir tamaño.\n\n"
            "<b>Comandos</b>\n"
            "/start — Inicio\n"
            "/help — Esta ayuda\n"
            "/ping — Comprobar latencia\n"
            "/status — Cola y recursos libres\n"
            "/id — Ver tu ID de Telegram\n"
            "/plans — Ver y comprar planes\n"
            "/myplan — Tu plan y compresiones disponibles\n"
            "/tasa — Ver o fijar la tasa USD→CUP (propietario)\n"
            "/clear — Vaciar la cola (propietario)\n"
            "/logs — Últimas líneas del registro (propietario)\n"
            "/getcode — Ver ajustes de FFMPEG (propietario)\n"
            "/setcode … — Ajustes FFMPEG personalizados (propietario)\n"
            "/setcode reset — Volver a los ajustes automáticos\n\n"
            "<b>Calidad actual</b>\n"
            f"x264 CRF {settings.crf} · preset {settings.preset} · "
            f"máximo {settings.max_width}×{settings.max_height} · audio {settings.audio_bitrate}\n\n"
            "<b>Notas</b>\n"
            "• Los subtítulos de texto (SRT, ASS, WebVTT…) se incrustan en el MP4. "
            "Los subtítulos de imagen (PGS/DVD) no son compatibles con MP4 y se omiten.\n"
            "• El audio AAC se copia sin recodificar para no perder calidad.\n"
            "• El máximo por archivo depende de tu plan (ver /myplan).",
        )

    async def cmd_ping(self, message: Message, args: str) -> None:
        started = time.monotonic()
        reply = await message.reply("🏓 Calculando latencia…")
        elapsed_ms = (time.monotonic() - started) * 1000
        uptime = human_duration(time.time() - self.started_at)
        await reply.edit_text(
            f"🏓 <b>Pong</b> — {elapsed_ms:.0f} ms\n⏱️ Activo desde hace {uptime}"
        )

    async def cmd_status(self, message: Message, args: str) -> None:
        current = "—"
        if self.current is not None:
            current = html.escape(self.current.file_name)
        api = "local" if self.settings.bot_api_url else "nube de Telegram"
        await message.reply(
            "📊 <b>Estado</b>\n\n"
            f"⏳ En cola: <b>{self.queue.qsize()}</b>\n"
            f"🎬 Procesando: <b>{current}</b>\n"
            f"🧠 Memoria libre: {available_memory_mb()} MB\n"
            f"💾 Disco libre: {free_disk_mb(self.settings.data_dir)} MB\n"
            f"🌐 Bot API: {api}\n\n"
            f"⚙️ Calidad: x264 CRF {self.settings.crf} · {self.settings.preset} · "
            f"hasta {self.settings.max_width}×{self.settings.max_height}",
        )

    async def cmd_id(self, message: Message, args: str) -> None:
        user_id = message.from_user.id if message.from_user else 0
        role = "propietario" if self.is_owner(user_id) else "usuario"
        await message.reply(
            f"🆔 Tu ID: <code>{user_id}</code>\n"
            f"💬 ID del chat: <code>{message.chat.id}</code>\n"
            f"👤 Rol: {role}",
        )

    async def cmd_clear(self, message: Message, args: str) -> None:
        if not await self._require_owner(message):
            return
        removed = 0
        while True:
            try:
                job = self.queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            self.pending_ids.discard(job.file_id)
            self.queue.task_done()
            removed += 1
            try:
                await self.bot.edit_message_text(
                    chat_id=job.chat_id,
                    message_id=job.status_id,
                    text="🚫 Cancelado: la cola fue vaciada.",
                )
            except Exception:
                pass
        await message.reply(f"🧹 Cola vaciada. Trabajos cancelados: {removed}")

    async def cmd_logs(self, message: Message, args: str) -> None:
        if not await self._require_owner(message):
            return
        log_file = self.settings.log_file
        if not log_file.exists():
            await message.reply("ℹ️ Todavía no hay registro en disco.")
            return
        lines: deque[str] = deque(maxlen=120)
        with log_file.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                lines.append(line.rstrip())
        payload = ("\n".join(lines) or "(registro vacío)").encode("utf-8")
        await self.bot.send_document(
            chat_id=message.chat.id,
            document=BufferedInputFile(payload, filename="ultimas_lineas.log.txt"),
            caption=f"📜 Últimas {len(lines)} líneas del registro",
            reply_to_message_id=message.message_id,
        )

    async def cmd_getcode(self, message: Message, args: str) -> None:
        if not await self._require_owner(message):
            return
        if self.custom_args:
            await message.reply(
                "⚙️ <b>Ajustes FFMPEG personalizados</b>\n"
                f"<code>{html.escape(self.custom_args)}</code>",
            )
            return
        await message.reply(
            "⚙️ <b>Ajustes automáticos</b>\n\n"
            "• Códec: libx264 (H.264), 8 bits, yuv420p\n"
            f"• CRF: {self.settings.crf}, preset: {self.settings.preset}\n"
            f"• Resolución máxima: {self.settings.max_width}×{self.settings.max_height}\n"
            f"• Audio: se copia si es AAC; si no, AAC {self.settings.audio_bitrate}\n"

            "• Subtítulos de texto: mov_text dentro del MP4\n"
            f"• Hilos: {self.settings.encode_threads} (límite para evitar OOM)\n"
            "• MP4 con faststart para reproducción inmediata\n\n"
            "Usa <code>/setcode …</code> para reemplazarlos o /setcode reset para volver.",
        )

    async def cmd_setcode(self, message: Message, args: str) -> None:
        if not await self._require_owner(message):
            return
        if not args or args.lower() in {"reset", "default"}:
            if not args:
                await message.reply(
                    "Uso: <code>/setcode -crf 26 -preset veryfast …</code>\n"
                    "Para volver a los ajustes automáticos: <code>/setcode reset</code>",
                )
                return
            self.custom_args = ""
            await message.reply("✅ Ajustes FFMPEG personalizados borrados.")
            return
        try:
            parts = shlex.split(args)
        except ValueError as exc:
            await message.reply(f"⚠️ Ajustes inválidos: {html.escape(str(exc))}")
            return
        if "-i" in parts:
            await message.reply("⚠️ No incluyas otra entrada <code>-i</code>.")
            return
        self.custom_args = args[:1500]
        self.log.info("Ajustes FFMPEG personalizados: %s", self.custom_args)
        await message.reply(
            "✅ <b>Ajustes FFMPEG aplicados</b>\n"
            f"<code>{html.escape(self.custom_args)}</code>",
        )

    # ----------------------------------------------------------------- media

    async def on_message(self, message: Message) -> None:
        if message.chat.type != "private":
            return
        if (message.text or "").strip().startswith("/"):
            return

        video = message.video
        document = message.document
        if video is None and document is None:
            await message.reply(
                "📹 Envíame un vídeo (como vídeo o como archivo) y lo comprimiré."
            )
            return

        mime = str(
            (video.mime_type if video is not None else document.mime_type) or ""
        )
        is_video = video is not None or mime.startswith("video/")
        if not is_video:
            await message.reply(
                "⚠️ Ese archivo no parece un vídeo. Envíame un vídeo o un archivo de vídeo."
            )
            return

        user_id = message.from_user.id if message.from_user else 0
        first_name = message.from_user.first_name or "" if message.from_user else ""
        username = message.from_user.username or "" if message.from_user else ""
        self.payments_db.get_or_create_user(user_id, first_name, username)

        if not self.is_owner(user_id):
            remaining = self.payments_db.remaining_compressions(user_id)
            if remaining <= 0:
                await message.reply(
                    "🚫 <b>Has agotado tus compresiones</b>\n\n"
                    "Tu plan no tiene compresiones disponibles ahora mismo.\n"
                    "Usa /myplan para ver tu estado o /plans para ampliarlo.",
                    reply_markup=self.purchases.welcome_markup(user_id),
                )
                return

        media = video if video is not None else document
        file_size = int(getattr(media, "file_size", 0) or 0)
        file_id = str(getattr(media, "file_id", "") or "")

        limit_mb = self.input_limit_mb(user_id)
        if file_size > limit_mb * MB:
            limit_note = (
                "" if self.is_admin(user_id) else " de tu plan"
            )
            await message.reply(
                f"⚠️ El vídeo pesa {human_size(file_size)} y el máximo"
                f"{limit_note} es {limit_mb} MB."
            )
            return

        if file_id and file_id in self.pending_ids:
            await message.reply("ℹ️ Ese vídeo ya está en la cola.")
            return

        if self.queue.qsize() >= self.settings.max_queue:
            await message.reply(
                "⏳ La cola está llena. Inténtalo de nuevo cuando termine algún trabajo."
            )
            return

        filename = "video.mp4"
        if video is not None and video.file_name:
            filename = video.file_name
        elif document is not None and document.file_name:
            filename = document.file_name
        title = caption_title(message.caption)

        position = self.queue.qsize() + (1 if self.current else 0) + 1
        job = Job(
            id=uuid.uuid4().hex[:8],
            chat_id=message.chat.id,
            message_id=message.message_id,
            status_id=0,
            user_id=user_id,
            file_id=file_id,
            file_name=safe_filename(filename),
            size=file_size,
            title=title,
        )
        status = await message.reply(
            f"📥 En cola… posición {position}",
            reply_markup=cancel_markup(job.id),
        )
        job.status_id = status.message_id
        if not self.is_owner(user_id):
            # La cuota se reserva al encolar (si no, se podrían encolar varios
            # vídeos con una sola compresión). Se devuelve si no se envía.
            self.payments_db.consume_compression(user_id)
            job.quota_charged = True
        if file_id:
            self.pending_ids.add(file_id)
        self.jobs[job.id] = job
        await self.queue.put(job)
        self.log.info(
            "Trabajo %s en cola: %s (%s) de %s",
            job.id,
            job.file_name,
            human_size(job.size),
            job.user_id,
        )

    # ------------------------------------------------------------- selections

    def _selection_text(self, state: SelectionState) -> str:
        info = state.info
        audio_total = len(info.audio)
        audio_page, audio_start = page_bounds(audio_total, state.audio_page)
        audio_lines: list[str] = []
        for offset, track in enumerate(
            info.audio[audio_start : audio_start + SELECTION_PAGE_SIZE]
        ):
            marker = " ✅" if track.index == state.audio_index else ""
            audio_lines.append(
                f"{audio_start + offset + 1}. {html.escape(track.label)}{marker}"
            )
        audio_block = "\n".join(audio_lines) if audio_lines else "Sin pistas de audio."
        audio_track = next(
            (t for t in info.audio if t.index == state.audio_index), None
        )
        audio_pick = (
            html.escape(audio_track.label) if audio_track is not None else "Sin audio"
        )

        if state.step == "audio":
            pages = page_count(audio_total)
            header = "🎧 <b>Elige el audio"
            if pages > 1:
                header += f" · página {audio_page + 1}/{pages}"
            header += "</b>"
            return (
                "🎛️ <b>Configura la compresión · 1/2</b>\n\n"
                f"{header}\n{audio_block}\n\n"
                "Después elegirás los subtítulos."
            )

        subtitle_total = len(info.text_subtitles)
        subtitle_page, subtitle_start = page_bounds(
            subtitle_total, state.subtitle_page
        )
        subtitle_lines: list[str] = []
        for offset, track in enumerate(
            info.text_subtitles[
                subtitle_start : subtitle_start + SELECTION_PAGE_SIZE
            ]
        ):
            marker = " ✅" if track.index == state.subtitle_index else ""
            subtitle_lines.append(
                f"{subtitle_start + offset + 1}. "
                f"{html.escape(track.label)}{marker}"
            )
        if subtitle_lines:
            subtitle_block = "\n".join(subtitle_lines)
        else:
            subtitle_block = "Este vídeo no tiene subtítulos de texto."

        extra = ""
        if info.bitmap_subtitles:
            extra = (
                f"\nℹ️ {len(info.bitmap_subtitles)} subtítulo(s) de imagen "
                "(PGS/DVD) no se pueden incrustar en MP4 y se omitirán."
            )

        pages = page_count(subtitle_total)
        header = "💬 <b>Elige los subtítulos"
        if pages > 1:
            header += f" · página {subtitle_page + 1}/{pages}"
        header += "</b>"

        return (
            "🎛️ <b>Configura la compresión · 2/2</b>\n\n"
            f"✅ <b>Audio:</b> {audio_pick}\n\n"
            f"{header}\n{subtitle_block}"
            f"{extra}\n\n"
            "Cuando termines, pulsa <b>Comprimir</b>."
        )

    def _selection_buttons(self, state: SelectionState) -> InlineKeyboardMarkup:
        job = state.job
        info = state.info
        rows: list[list[InlineKeyboardButton]] = []
        cancel = InlineKeyboardButton(
            text="❌ Cancelar", callback_data=f"sel:x:{job.id}"
        )

        if state.step == "audio":
            total = len(info.audio)
            page, start = page_bounds(total, state.audio_page)
            audio_buttons = [
                InlineKeyboardButton(
                    text=track_button_text(
                        track,
                        f"🎧 {start + offset + 1}",
                        track.index == state.audio_index,
                    ),
                    callback_data=f"sel:a:{job.id}:{track.index}",
                )
                for offset, track in enumerate(
                    info.audio[start : start + SELECTION_PAGE_SIZE]
                )
            ]
            rows.extend(chunked(audio_buttons, 2))
            pages = page_count(total)
            if pages > 1:
                rows.append(self._page_buttons(job.id, "a", page, pages))
            rows.append([cancel])
            return InlineKeyboardMarkup(inline_keyboard=rows)

        subtitle_buttons = [
            InlineKeyboardButton(
                text=("✅ " if state.subtitle_index is None else "")
                + "🚫 Sin subtítulos",
                callback_data=f"sel:s:{job.id}:off",
            )
        ]
        total = len(info.text_subtitles)
        page, start = page_bounds(total, state.subtitle_page)
        subtitle_buttons.extend(
            InlineKeyboardButton(
                text=track_button_text(
                    track,
                    f"💬 {start + offset + 1}",
                    track.index == state.subtitle_index,
                ),
                callback_data=f"sel:s:{job.id}:{track.index}",
            )
            for offset, track in enumerate(
                info.text_subtitles[start : start + SELECTION_PAGE_SIZE]
            )
        )
        rows.extend(chunked(subtitle_buttons, 2))
        pages = page_count(total)
        if pages > 1:
            rows.append(self._page_buttons(job.id, "s", page, pages))
        rows.append(
            [
                InlineKeyboardButton(
                    text="⬅️ Audio", callback_data=f"sel:b:{job.id}"
                ),
                InlineKeyboardButton(
                    text="✅ Comprimir", callback_data=f"sel:go:{job.id}"
                ),
            ]
        )
        rows.append([cancel])
        return InlineKeyboardMarkup(inline_keyboard=rows)

    @staticmethod
    def _page_buttons(
        job_id: str, section: str, page: int, pages: int
    ) -> list[InlineKeyboardButton]:
        return [
            InlineKeyboardButton(
                text="◀️",
                callback_data=f"sel:p:{job_id}:{section}:{max(0, page - 1)}",
            ),
            InlineKeyboardButton(
                text="▶️",
                callback_data=f"sel:p:{job_id}:{section}:{min(pages - 1, page + 1)}",
            ),
        ]

    async def _refresh_selection(
        self, state: SelectionState, final: bool = False, cancelled: bool = False
    ) -> None:
        if not state.message_id:
            return
        if cancelled:
            text = "❌ Compresión cancelada."
            markup = None
        elif final:
            text = selection_summary(
                state.info, state.audio_index, state.subtitle_index
            )
            markup = None
        else:
            text = self._selection_text(state)
            markup = self._selection_buttons(state)
        try:
            await self.bot.edit_message_text(
                chat_id=state.job.chat_id,
                message_id=state.message_id,
                text=text,
                reply_markup=markup,
            )
        except Exception:
            pass

    async def _ask_tracks(self, job: Job, info: MediaInfo, editor: StatusEditor) -> None:
        default_audio = next((t for t in info.audio if t.default), None)
        if len(info.audio) <= 1 and not info.text_subtitles:
            # Sin nada que elegir no se molesta al usuario con el panel.
            chosen_audio = default_audio or (info.audio[0] if info.audio else None)
            job.audio_index = chosen_audio.index if chosen_audio else None
            job.subtitle_index = None
            return
        state = SelectionState(
            job=job,
            info=info,
            future=asyncio.get_running_loop().create_future(),
            audio_index=(default_audio or info.audio[0]).index if info.audio else None,
            subtitle_index=None,
            target_size_mb=job.target_size_mb,
        )
        self.selections[job.id] = state
        try:
            message = await self.bot.send_message(
                chat_id=job.chat_id,
                text=self._selection_text(state),
                reply_markup=self._selection_buttons(state),
                reply_to_message_id=job.message_id,
            )
            state.message_id = message.message_id
            job.selection_message_id = message.message_id
            await editor.set("🎛️ Esperando que elijas el audio…", force=True)
            try:
                await asyncio.wait_for(state.future, timeout=SELECTION_TIMEOUT)
            except asyncio.TimeoutError:
                self.log.info("Selección %s agotada; usando valores por defecto", job.id)
                state.done = True
                await self._refresh_selection(state, final=True)
                if not state.future.done():
                    state.future.cancel()
                job.audio_index = state.audio_index
                job.subtitle_index = state.subtitle_index
                job.target_size_mb = state.target_size_mb
                await self.bot.send_message(
                    chat_id=job.chat_id,
                    text=(
                        "⏱️ No recibí tu selección. Uso el audio predeterminado "
                        "y dejo los subtítulos desactivados."
                    ),
                    reply_to_message_id=job.message_id,
                )
                return
            job.audio_index = state.audio_index
            job.subtitle_index = state.subtitle_index
            job.target_size_mb = state.target_size_mb
        except SelectionCancelled:
            raise
        finally:
            self.selections.pop(job.id, None)

    async def on_callback(self, callback: CallbackQuery) -> None:
        data = callback.data or ""
        parts = data.split(":")
        if len(parts) < 3:
            await callback.answer()
            return
        action, job_id = parts[1], parts[2]
        state = self.selections.get(job_id)
        if state is None:
            await callback.answer("Esta selección ya no está activa.", show_alert=True)
            return
        user_id = callback.from_user.id if callback.from_user else 0
        if not self.is_owner(user_id) and user_id != state.job.user_id:
            await callback.answer("No puedes cambiar esta selección.", show_alert=True)
            return
        if state.done:
            await callback.answer("Esta selección ya se envió.", show_alert=True)
            return

        try:
            if action == "a" and len(parts) >= 4:
                index = int(parts[3])
                if any(track.index == index for track in state.info.audio):
                    state.audio_index = index
                    state.step = "subtitle"
                    state.subtitle_page = 0
                await callback.answer("Audio elegido")
                await self._refresh_selection(state)
            elif action == "b":
                state.step = "audio"
                await callback.answer("Vuelve a elegir el audio")
                await self._refresh_selection(state)
            elif action == "p" and len(parts) >= 5:
                try:
                    page = max(0, int(parts[4]))
                except ValueError:
                    page = 0
                if parts[3] == "a":
                    page = min(page, page_count(len(state.info.audio)) - 1)
                    state.audio_page = page
                elif parts[3] == "s":
                    page = min(
                        page, page_count(len(state.info.text_subtitles)) - 1
                    )
                    state.subtitle_page = page
                else:
                    await callback.answer()
                    return
                await callback.answer(f"Página {page + 1}")
                await self._refresh_selection(state)
            elif action == "s" and len(parts) >= 4:
                if parts[3] == "off":
                    state.subtitle_index = None
                else:
                    index = int(parts[3])
                    if any(
                        track.index == index for track in state.info.text_subtitles
                    ):
                        state.subtitle_index = index
                await callback.answer("Subtítulos actualizados")
                await self._refresh_selection(state)
            elif action == "go":
                state.done = True
                await self._refresh_selection(state, final=True)
                if not state.future.done():
                    state.future.set_result(None)
                await callback.answer("Comprimiendo…")
            elif action == "x":
                state.done = True
                await self._refresh_selection(state, cancelled=True)
                if not state.future.done():
                    state.future.set_exception(SelectionCancelled())
                await callback.answer("Cancelado")
            else:
                await callback.answer()
        except Exception:
            self.log.exception("Error procesando la selección %s", job_id)
            await callback.answer(
                "No se pudo aplicar la selección.", show_alert=True
            )

    # ---------------------------------------------------------------- worker

    async def worker_loop(self) -> None:
        while True:
            job = await self.queue.get()
            self.current = job
            try:
                await self.process(job)
            except (SelectionCancelled, JobCancelled):
                self.log.info("Trabajo %s cancelado por el usuario", job.id)
                await self._edit_status(
                    job, "❌ <b>Cancelado</b>\n\nNo se envió ningún vídeo."
                )
            except asyncio.CancelledError:
                raise
            except UserError as exc:
                await self._edit_status(job, f"⚠️ {html.escape(str(exc))}")
                self.log.info("Trabajo %s rechazado: %s", job.id, exc)
            except CompressError as exc:
                await self._edit_status(
                    job,
                    "❌ No se pudo comprimir el vídeo.\n"
                    f"<i>{html.escape(str(exc)[:600])}</i>",
                )
                self.log.warning("Trabajo %s falló: %s", job.id, exc)
            except Exception:
                self.log.exception("Error inesperado en el trabajo %s", job.id)
                await self._edit_status(
                    job,
                    "❌ Error inesperado al procesar el vídeo. "
                    "El propietario puede revisar /logs.",
                )
            finally:
                if job.quota_charged and not job.sent_ok:
                    self.payments_db.refund_compression(job.user_id)
                self.current = None
                self.jobs.pop(job.id, None)
                self.pending_ids.discard(job.file_id)
                self.queue.task_done()

    async def _edit_status(self, job: Job, text: str) -> None:
        try:
            await self.bot.edit_message_text(
                chat_id=job.chat_id,
                message_id=job.status_id,
                text=text,
                reply_markup=EMPTY_MARKUP,
            )
        except Exception:
            pass

    def _find_job(self, job_id: str) -> Optional[Job]:
        if self.current is not None and self.current.id == job_id:
            return self.current
        return self.jobs.get(job_id)

    def _cancel_job(self, job: Job) -> None:
        """Marca el trabajo como cancelado y corta lo que esté corriendo."""
        job.cancelled = True
        process = job.process
        if process is not None and process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        state = self.selections.get(job.id)
        if state is not None and not state.future.done():
            state.future.set_exception(JobCancelled())
            asyncio.create_task(self._refresh_selection(state, cancelled=True))

    async def on_abort(self, callback: CallbackQuery) -> None:
        """Cancelar con doble confirmación: primero pregunta y luego cancela."""
        data = callback.data or ""
        parts = data.split(":")
        if len(parts) < 2:
            await callback.answer()
            return
        action, job_id = parts[0], parts[1]
        message = callback.message
        if message is None:
            await callback.answer(
                "No puedo responder a este botón.", show_alert=True
            )
            return
        job = self._find_job(job_id)
        if job is None or job.cancelled:
            await callback.answer("Ese trabajo ya no está activo.", show_alert=True)
            return
        user_id = callback.from_user.id if callback.from_user else 0
        if not self.is_owner(user_id) and user_id != job.user_id:
            await callback.answer("No puedes cancelar este trabajo.", show_alert=True)
            return
        if action == "abortno":
            await callback.answer("El trabajo sigue en marcha")
            try:
                await message.delete()
            except Exception:
                self.log.debug("No se pudo borrar la confirmación", exc_info=True)
            return
        if action == "abortok":
            await callback.answer("Cancelando…")
            self._cancel_job(job)
            await self._edit_status(
                job, "❌ <b>Cancelado</b>\n\nNo se envió ningún vídeo."
            )
            try:
                await message.delete()
            except Exception:
                self.log.debug("No se pudo borrar la confirmación", exc_info=True)
            return
        await callback.answer()
        try:
            await message.reply(
                f"⚠️ ¿Seguro que quieres cancelar el trabajo <b>{job.id}</b>? "
                "Se descartará lo que esté en curso.",
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text="✅ Sí, cancelar",
                                callback_data=f"abortok:{job.id}",
                            ),
                            InlineKeyboardButton(
                                text="↩️ No", callback_data=f"abortno:{job.id}"
                            ),
                        ]
                    ]
                ),
            )
        except Exception:
            self.log.debug("No se pudo pedir confirmación de cancelación", exc_info=True)

    async def _ensure_resources(self, input_size: int, cancel=None) -> None:
        # El servidor local guarda una copia y la salida se escribe aparte;
        # el vídeo original ya no se duplica en el directorio de trabajo.
        need_disk = int(input_size * 1.6 / MB) + 512
        deadline = time.monotonic() + 180
        while True:
            memory = available_memory_mb()
            disk = free_disk_mb(self.settings.jobs_dir)
            if memory >= self.settings.min_free_mem_mb and disk >= need_disk:
                return
            if cancel is not None and cancel():
                raise JobCancelled()
            if time.monotonic() >= deadline:
                raise UserError(
                    "No hay recursos libres suficientes ahora mismo "
                    f"(memoria libre {memory} MB, disco libre {disk} MB). "
                    "Espera a que terminen otros trabajos del servidor."
                )
            await asyncio.sleep(5)

    def _api_bot_dir(self) -> Optional[Path]:
        """Directorio del bot dentro del volumen del servidor local."""
        if not self.settings.bot_api_url:
            return None
        prefix = self.settings.bot_token.split(":", 1)[0] + ":"
        try:
            for child in self.settings.bot_api_dir.iterdir():
                if child.is_dir() and child.name.startswith(prefix):
                    return child
        except OSError:
            pass
        return None

    @staticmethod
    def _media_snapshot(base: Path) -> dict[str, int]:
        sizes: dict[str, int] = {}
        for sub in ("videos", "documents", "temp"):
            folder = base / sub
            try:
                for item in folder.iterdir():
                    if not item.is_file():
                        continue
                    try:
                        sizes[str(item)] = item.stat().st_size
                    except OSError:
                        continue
            except OSError:
                continue
        return sizes

    def _download_text(
        self,
        percent: float,
        done: int,
        total: int,
        meter: Optional[RateMeter] = None,
    ) -> str:
        text = (
            f"⬇️ Descargando… {percent:.0f}%\n"
            f"{progress_bar(percent)}\n"
            f"{human_size(done)}"
        )
        if total:
            text += f" / {human_size(total)}"
            eta = meter.remaining(done, total) if meter is not None else None
            if eta is not None and eta >= 1 and percent < 99:
                text += f" · quedan {human_duration(eta)}"
        return text

    async def _watch_api_download(
        self,
        total: int,
        editor: StatusEditor,
        stop: asyncio.Event,
        meter: RateMeter,
    ) -> None:
        """Sigue el archivo que el servidor local va escribiendo en disco.

        La Bot API no informa del progreso de `getFile`, pero en modo local el
        archivo crece en el volumen compartido mientras se descarga.
        """
        base = self._api_bot_dir()
        if base is None:
            return
        before = self._media_snapshot(base)
        while not stop.is_set():
            await asyncio.sleep(0.5)
            snapshot = self._media_snapshot(base)
            current = max(
                (
                    size
                    for path, size in snapshot.items()
                    if size > before.get(path, -1)
                ),
                default=0,
            )
            if current <= 0:
                continue
            percent = min(99.0, current / total * 100) if total else 0
            await editor.set(self._download_text(percent, current, total, meter))

    async def _await_or_cancel(self, task: asyncio.Task, job: Job):
        """Espera una tarea de red, pero la corta si el usuario cancela."""
        while True:
            done, _ = await asyncio.wait({task}, timeout=2)
            if done:
                return task.result()
            if job.cancelled:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                raise JobCancelled()

    async def _download(
        self, job: Job, fallback: Path, editor: StatusEditor
    ) -> Path:
        """Devuelve la ruta local del vídeo, mostrando progreso real."""
        total = job.size
        stop = asyncio.Event()
        meter = RateMeter()
        watcher = asyncio.create_task(
            self._watch_api_download(total, editor, stop, meter)
        )
        get_task = asyncio.create_task(self.bot.get_file(job.file_id))
        try:
            tg_file = await self._await_or_cancel(get_task, job)
        finally:
            stop.set()
            await asyncio.gather(watcher, return_exceptions=True)

        server_path = tg_file.file_path
        if not server_path:
            raise UserError("Telegram no devolvió la ruta del archivo.")
        total = int(tg_file.file_size or total or 0)

        if self.settings.bot_api_url:
            source = Path(server_path)
            if not source.exists() or source.stat().st_size == 0:
                raise UserError(
                    "No se encuentra el archivo en el volumen del servidor local "
                    "de la Bot API. Revisa que ambos contenedores compartan "
                    f"{self.settings.bot_api_dir}."
                )
            size = source.stat().st_size
            await editor.set(self._download_text(100, size, size), force=True)
            return source

        # Nube: sin servidor local no se pueden bajar más de 20 MB, pero se
        # mantiene el camino estándar.
        await self.bot.download_file(server_path, destination=fallback)
        if not fallback.exists() or fallback.stat().st_size == 0:
            raise UserError("No se pudo descargar el vídeo desde Telegram.")
        size = fallback.stat().st_size
        await editor.set(self._download_text(100, size, size), force=True)
        return fallback

    async def _delete_message(self, chat_id: int, message_id: int) -> None:
        if not message_id:
            return
        try:
            await self.bot.delete_message(chat_id=chat_id, message_id=message_id)
        except Exception:
            self.log.debug(
                "No se pudo borrar el mensaje %s", message_id, exc_info=True
            )

    async def _begin_compression(
        self, job: Job, info: MediaInfo, editor: StatusEditor
    ) -> StatusEditor:
        """Abre el mensaje de compresión con las pistas elegidas.

        El estado anterior («En cola», «Analizando»…) y el panel de selección
        se borran: todo el progreso va en este mensaje nuevo, que al final se
        convierte en el vídeo.
        """
        summary = selection_summary(info, job.audio_index, job.subtitle_index)
        editor.close()
        previous_status = job.status_id
        try:
            message = await self.bot.send_message(
                chat_id=job.chat_id,
                text=f"{summary}\n\n🗜️ Comprimiendo…",
                reply_markup=cancel_markup(job.id),
                reply_to_message_id=job.message_id,
            )
        except Exception:
            self.log.warning(
                "No se pudo abrir el mensaje de compresión", exc_info=True
            )
            return StatusEditor(
                self.bot, job.chat_id, previous_status, header=summary
            )
        job.status_id = message.message_id
        if job.selection_message_id:
            await self._delete_message(job.chat_id, job.selection_message_id)
            job.selection_message_id = 0
        await self._delete_message(job.chat_id, previous_status)
        return StatusEditor(
            self.bot, job.chat_id, job.status_id, header=summary
        )

    async def process(self, job: Job) -> None:
        editor = StatusEditor(self.bot, job.chat_id, job.status_id)
        workdir = self.settings.jobs_dir / f"job_{job.id}"
        workdir.mkdir(parents=True, exist_ok=True)

        suffix = Path(job.file_name).suffix.lower()
        if suffix not in VIDEO_EXTENSIONS:
            suffix = ".mp4"
        fallback = workdir / f"entrada{suffix}"
        output = workdir / output_filename(job.title or job.file_name)
        started = time.monotonic()

        try:
            if job.cancelled:
                raise JobCancelled()
            await self._ensure_resources(job.size, cancel=lambda: job.cancelled)
            await editor.set(
                self._download_text(0, 0, job.size), force=True
            )
            download_started = time.monotonic()
            source = await self._download(job, fallback, editor)
            download_elapsed = time.monotonic() - download_started
            if job.cancelled:
                raise JobCancelled()
            input_size = source.stat().st_size
            limit_mb = self.input_limit_mb(job.user_id)
            if input_size > limit_mb * MB:
                limit_note = (
                    "" if self.is_admin(job.user_id) else " de tu plan"
                )
                raise UserError(
                    f"El vídeo descargado pesa {human_size(input_size)} y el "
                    f"máximo{limit_note} es {limit_mb} MB."
                )

            await editor.set("🔍 Analizando pistas…", force=True)
            info = await probe(source)
            self.log.info(
                "Trabajo %s: contenedor=%s vídeo=%s/%s %sx%s duración=%s",
                job.id,
                info.format_name or "?",
                info.video_codec or "?",
                info.pix_fmt or "?",
                info.width,
                info.height,
                human_duration(info.duration),
            )
            await self._ask_tracks(job, info, editor)
            if job.cancelled:
                raise JobCancelled()

            editor = await self._begin_compression(job, info, editor)

            compress_meter = RateMeter()

            async def on_progress(percent: Optional[float], speed: Optional[str]) -> None:
                if percent is None:
                    await editor.set("🗜️ Comprimiendo…")
                    return
                text = f"🗜️ Comprimiendo… {percent:.0f}%\n{progress_bar(percent)}"
                details: list[str] = []
                # El porcentaje ya abarca las dos pasadas, así que se estima con él.
                eta = compress_meter.remaining(percent, 100)
                if eta is not None and eta >= 1 and percent < 100:
                    details.append(f"quedan {human_duration(eta)}")
                if speed:
                    details.append(speed)
                if details:
                    text += "\n" + " · ".join(details)
                await editor.set(text)

            try:
                result = await compress(
                    source,
                    output,
                    info,
                    self.settings,
                    custom_args=self.custom_args,
                    audio_index=job.audio_index,
                    subtitle_index=job.subtitle_index,
                    target_size_mb=job.target_size_mb,
                    progress=on_progress,
                    cancel=lambda: job.cancelled,
                )
            except CompressError:
                if job.cancelled:
                    raise JobCancelled() from None
                raise

            note = ""
            if output.stat().st_size >= input_size:
                chosen = source
                note = (
                    "El archivo no se pudo reducir más; se envía el original "
                    "para no empeorar la calidad."
                )
                output.unlink(missing_ok=True)
            else:
                chosen = output

            final_info = await probe(chosen)
            final_size = chosen.stat().st_size
            reduction = max(0.0, (1 - final_size / input_size) * 100) if input_size else 0.0

            if final_size > TELEGRAM_UPLOAD_LIMIT_MB * MB:
                raise UserError(
                    f"El resultado pesa {human_size(final_size)} y la Bot API solo "
                    "permite subir 2000 MB."
                )

            await editor.set("⬆️ Subiendo vídeo…", force=True)
            await self._upload(
                job,
                chosen,
                final_info,
                editor,
                input_size=input_size,
                final_size=final_size,
                reduction=reduction,
                encode_elapsed=result.elapsed,
                note=note,
                info_before=info,
            )
            job.sent_ok = True

            total_elapsed = time.monotonic() - started
            self.log.info(
                "Trabajo %s completado: %s → %s (%.1f%% menos) en %s "
                "(descarga %s, compresión %s)",
                job.id,
                human_size(input_size),
                human_size(final_size),
                reduction,
                human_duration(total_elapsed),
                human_duration(download_elapsed),
                human_duration(result.elapsed),
            )
        finally:
            editor.close()
            if job.selection_message_id:
                await self._delete_message(job.chat_id, job.selection_message_id)
            shutil.rmtree(workdir, ignore_errors=True)

    async def _upload(
        self,
        job: Job,
        path: Path,
        info: MediaInfo,
        editor: StatusEditor,
        *,
        input_size: int,
        final_size: int,
        reduction: float,
        encode_elapsed: float,
        note: str,
        info_before: Optional[MediaInfo] = None,
    ) -> None:
        source_info = info_before or info
        audio_track = next(
            (t for t in source_info.audio if t.index == job.audio_index), None
        )
        subtitle_track = next(
            (t for t in source_info.subtitles if t.index == job.subtitle_index), None
        )

        audio_line = (
            "🎧 Audio: sin audio"
            if audio_track is None
            else f"🎧 Audio: {html.escape(audio_track.label)}"
        )
        if subtitle_track is not None:
            subtitle_line = f"💬 Subtítulos: {html.escape(subtitle_track.label)}"
        elif source_info.bitmap_subtitles:
            subtitle_line = (
                f"💬 Subtítulos: omitidos "
                f"({len(source_info.bitmap_subtitles)} de imagen)"
            )
        else:
            subtitle_line = "💬 Subtítulos: desactivados"

        caption = final_caption(
            title=job.title or Path(job.file_name).stem,
            input_size=input_size,
            final_size=final_size,
            reduction=reduction,
            encode_elapsed=encode_elapsed,
            audio_line=audio_line,
            subtitle_line=subtitle_line,
            note=note,
        )

        upload_meter = RateMeter()

        def on_upload_progress(sent: int, total: int) -> None:
            percent = (sent / total * 100) if total else 0
            text = (
                f"⬆️ Subiendo vídeo… {percent:.0f}%\n"
                f"{progress_bar(percent)}\n"
                f"{human_size(sent)}"
                + (f" / {human_size(total)}" if total else "")
            )
            eta = upload_meter.remaining(sent, total)
            if eta is not None:
                text += f" · quedan {human_duration(eta)}"
            asyncio.get_running_loop().create_task(editor.set(text))
            if total and sent >= total:
                # Al subir el último byte no se admiten más avisos: el mensaje
                # se va a convertir en el vídeo final.
                editor.close()

        cancel = lambda: job.cancelled  # noqa: E731 - bandera simple del trabajo
        media = InputMediaVideo(
            media=ProgressInputFile(path, final_size, on_upload_progress, cancel),
            caption=caption,
            width=int(info.width or 0),
            height=int(info.height or 0),
            duration=int(info.duration or 0),
            supports_streaming=True,
        )
        try:
            # Se transforma el mensaje de estado en el vídeo final: sin mensajes
            # extra y sin dejar nada que borrar.
            await self.bot.edit_message_media(
                chat_id=job.chat_id,
                message_id=job.status_id,
                media=media,
                reply_markup=EMPTY_MARKUP,
                request_timeout=3600,
            )
            editor.close()
        except JobCancelled:
            editor.close()
            raise
        except Exception:
            self.log.warning(
                "No se pudo convertir el estado en vídeo; se envía aparte",
                exc_info=True,
            )
            if job.cancelled:
                raise JobCancelled() from None
            await self.bot.send_video(
                chat_id=job.chat_id,
                video=ProgressInputFile(path, final_size, on_upload_progress, cancel),
                caption=caption,
                reply_to_message_id=job.message_id,
                width=int(info.width or 0),
                height=int(info.height or 0),
                duration=int(info.duration or 0),
                supports_streaming=True,
                request_timeout=3600,
            )
            editor.close()
            try:
                await self.bot.delete_message(
                    chat_id=job.chat_id, message_id=job.status_id
                )
            except Exception:
                self.log.debug("No se pudo borrar el estado", exc_info=True)

    # ------------------------------------------------------------- lifecycle

    def _cleanup_stale_jobs(self) -> None:
        for child in self.settings.jobs_dir.iterdir():
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
            else:
                child.unlink(missing_ok=True)

    async def _heartbeat_loop(self) -> None:
        while True:
            try:
                self.settings.heartbeat_file.write_text(str(int(time.time())), encoding="ascii")
            except OSError:
                self.log.warning("No se pudo escribir el latido de salud")
            await asyncio.sleep(20)

    async def run(self) -> None:
        self.log.info(
            "Conectando con la Bot API (%s)…",
            self.settings.bot_api_url or "api.telegram.org",
        )
        me = await self.bot.get_me()
        self.log.info("Bot conectado como @%s (id=%s)", me.username, me.id)
        if not self.settings.owners:
            self.log.warning(
                "OWNER está vacío: cualquier usuario puede usar el bot. "
                "Configura tu ID (comando /id) para restringirlo."
            )

        self._cleanup_stale_jobs()
        self.settings.heartbeat_file.write_text(str(int(time.time())), encoding="ascii")
        self._worker_task = asyncio.create_task(self.worker_loop(), name="worker")
        self._heartbeat_task = asyncio.create_task(self._heartbeat_loop(), name="heartbeat")
        self._rate_task = exchange_rate.start()
        self.log.info(
            "Listo: CRF=%s preset=%s máximo=%sx%s hilos=%s entrada<=%s MB",
            self.settings.crf,
            self.settings.preset,
            self.settings.max_width,
            self.settings.max_height,
            self.settings.encode_threads,
            self.settings.max_input_mb,
        )
        try:
            await self.dp.start_polling(self.bot)
        finally:
            for task in (self._worker_task, self._heartbeat_task, self._rate_task):
                if task is not None:
                    task.cancel()
            await self.bot.session.close()


def main() -> None:
    settings = load_settings()
    log = setup_logging(settings)
    log.info("Arrancando Compresor Valkyria…")
    bot = CompressorBot(settings, log)
    try:
        asyncio.run(bot.run())
    except KeyboardInterrupt:
        log.info("Bot detenido por el usuario.")


if __name__ == "__main__":
    main()
