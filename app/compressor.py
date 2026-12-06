from __future__ import annotations

import asyncio
import json
import os
import shlex
import shutil
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable, Optional, Sequence

import psutil

MB = 1024 * 1024

# Subtítulos de texto que FFMPEG puede convertir a mov_text (MP4).
TEXT_SUB_CODECS = {
    "ass",
    "ssa",
    "subrip",
    "srt",
    "mov_text",
    "webvtt",
    "text",
    "microdvd",
    "subviewer",
    "subviewer1",
    "sami",
    "jacosub",
    "mpl2",
    "pjs",
    "realtext",
    "stl",
    "vplayer",
}

# Subtítulos de imagen: no se pueden incrustar en MP4 sin quemarlos en el vídeo.
BITMAP_SUB_CODECS = {
    "hdmv_pgs_subtitle",
    "dvd_subtitle",
    "dvb_subtitle",
    "xsub",
    "dvb_teletext",
}

LANGUAGE_NAMES = {
    "spa": "Español",
    "eng": "Inglés",
    "por": "Portugués",
    "fra": "Francés",
    "deu": "Alemán",
    "ita": "Italiano",
    "jpn": "Japonés",
    "kor": "Coreano",
    "rus": "Ruso",
    "chi": "Chino",
    "zho": "Chino",
    "ara": "Árabe",
    "hin": "Hindi",
    "nld": "Neerlandés",
    "pol": "Polaco",
    "tur": "Turco",
    "swe": "Sueco",
    "ukr": "Ucraniano",
    "ron": "Rumano",
    "ell": "Griego",
    "heb": "Hebreo",
    "tha": "Tailandés",
    "vie": "Vietnamita",
    "ind": "Indonesio",
    "ces": "Checo",
    "dan": "Danés",
    "fin": "Finlandés",
    "nor": "Noruego",
    "und": "",
}


# Títulos de pista que son propaganda del canal, no un nombre útil.
JUNK_TITLE_MARKERS = (
    "únete al",
    "unete al",
    "t.me/",
    "telegram",
    "http://",
    "https://",
    "www.",
)


def clean_track_title(title: str) -> str:
    """Descarta títulos de pista que solo promocionan el canal de origen."""
    title = " ".join(title.split())
    if not title:
        return ""
    lowered = title.lower()
    if "@" in title or any(marker in lowered for marker in JUNK_TITLE_MARKERS):
        return ""
    return title


class CompressError(RuntimeError):
    """Error controlado durante el análisis o la codificación."""


@dataclass(frozen=True)
class Track:
    index: int
    codec: str
    language: str = ""
    title: str = ""
    channels: int = 0
    bitrate: int = 0  # bits por segundo, 0 si FFprobe no lo informa
    default: bool = False

    @property
    def language_name(self) -> str:
        return LANGUAGE_NAMES.get(self.language.lower(), self.language.upper())

    @property
    def label(self) -> str:
        name = clean_track_title(self.title) or self.language_name
        return name or "Pista sin idioma"

    @property
    def is_text_subtitle(self) -> bool:
        return self.codec in TEXT_SUB_CODECS


@dataclass(frozen=True)
class MediaInfo:
    duration: float
    width: int
    height: int
    size: int
    audio: tuple[Track, ...] = ()
    subtitles: tuple[Track, ...] = ()
    format_name: str = ""
    video_codec: str = ""
    pix_fmt: str = ""

    @property
    def text_subtitles(self) -> tuple[Track, ...]:
        return tuple(track for track in self.subtitles if track.is_text_subtitle)

    @property
    def bitmap_subtitles(self) -> tuple[Track, ...]:
        return tuple(track for track in self.subtitles if not track.is_text_subtitle)


@dataclass
class CompressResult:
    output_size: int
    elapsed: float


def _child_setup() -> None:
    """Baja la prioridad del ffmpeg y hace que el OOM killer lo elija antes que al bot."""
    try:
        os.nice(10)
    except OSError:
        pass
    try:
        with open("/proc/self/oom_score_adj", "w", encoding="ascii") as handle:
            handle.write("600")
    except OSError:
        pass


def _cgroup_available_mb() -> Optional[int]:
    """Memoria disponible dentro del contenedor, sin contar la caché de disco."""
    try:
        limit_raw = Path("/sys/fs/cgroup/memory.max").read_text().strip()
        if limit_raw == "max":
            return None
        limit = int(limit_raw)
        anon = 0
        stats_path = Path("/sys/fs/cgroup/memory.stat")
        if stats_path.exists():
            for line in stats_path.read_text().splitlines():
                key, _, value = line.partition(" ")
                if key == "anon":
                    anon = int(value)
                    break
        else:
            anon = int(Path("/sys/fs/cgroup/memory.current").read_text().strip())
        return max(0, (limit - anon) // MB)
    except (OSError, ValueError):
        pass
    return None


def available_memory_mb() -> int:
    candidates = [int(psutil.virtual_memory().available // MB)]
    cgroup_free = _cgroup_available_mb()
    if cgroup_free is not None:
        candidates.append(cgroup_free)
    return min(candidates)


def free_disk_mb(path: Path) -> int:
    return int(shutil.disk_usage(path).free // MB)


async def _run(cmd: Sequence[str], timeout: float = 120.0) -> tuple[int, bytes, bytes]:
    process = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()
        raise CompressError("El análisis del archivo tardó demasiado.") from None
    return process.returncode or 0, out, err


def _stream_tags(stream: dict) -> tuple[str, str]:
    tags = stream.get("tags") or {}
    language = str(tags.get("language") or "").strip()
    title = str(tags.get("title") or "").strip()
    return language, title


def _rotation_degrees(stream: dict) -> int:
    for side_data in stream.get("side_data_list") or []:
        if "rotation" in side_data:
            try:
                return int(side_data["rotation"])
            except (TypeError, ValueError):
                pass
    try:
        return int((stream.get("tags") or {}).get("rotate") or 0)
    except (TypeError, ValueError):
        return 0


async def probe(path: Path) -> MediaInfo:
    code, out, err = await _run(
        [
            "ffprobe",
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(path),
        ]
    )
    if code != 0:
        detail = err.decode("utf-8", "replace").strip().splitlines()
        raise CompressError(
            "No se pudo leer el vídeo. " + (detail[-1] if detail else "")
        )

    try:
        data = json.loads(out.decode("utf-8", "replace"))
    except json.JSONDecodeError as exc:
        raise CompressError("FFprobe devolvió información inválida.") from exc

    streams = data.get("streams") or []
    video = next(
        (
            stream
            for stream in streams
            if stream.get("codec_type") == "video"
            and not (stream.get("disposition") or {}).get("attached_pic")
        ),
        None,
    )
    if video is None:
        raise CompressError("El archivo no contiene ninguna pista de vídeo.")

    width = int(video.get("width") or 0)
    height = int(video.get("height") or 0)
    if abs(_rotation_degrees(video)) % 180 == 90:
        width, height = height, width

    audio: list[Track] = []
    subtitles: list[Track] = []
    for stream in streams:
        kind = stream.get("codec_type")
        if kind == "audio":
            language, title = _stream_tags(stream)
            audio.append(
                Track(
                    index=int(stream.get("index", 0)),
                    codec=str(stream.get("codec_name") or "desconocido"),
                    language=language,
                    title=title,
                    channels=int(stream.get("channels") or 0),
                    bitrate=int(stream.get("bit_rate") or 0),
                    default=bool((stream.get("disposition") or {}).get("default")),
                )
            )
        elif kind == "subtitle":
            language, title = _stream_tags(stream)
            subtitles.append(
                Track(
                    index=int(stream.get("index", 0)),
                    codec=str(stream.get("codec_name") or "desconocido"),
                    language=language,
                    title=title,
                    default=bool((stream.get("disposition") or {}).get("default")),
                )
            )

    duration_raw = (data.get("format") or {}).get("duration") or video.get("duration")
    try:
        duration = float(duration_raw or 0)
    except (TypeError, ValueError):
        duration = 0.0

    try:
        size = int((data.get("format") or {}).get("size") or path.stat().st_size)
    except (TypeError, ValueError, OSError):
        size = path.stat().st_size

    return MediaInfo(
        duration=duration,
        width=width,
        height=height,
        size=size,
        audio=tuple(audio),
        subtitles=tuple(subtitles),
        format_name=str((data.get("format") or {}).get("format_name") or ""),
        video_codec=str(video.get("codec_name") or ""),
        pix_fmt=str(video.get("pix_fmt") or ""),
    )


def _target_audio_kbps(
    track: Optional[Track], target_mb: int, duration: float
) -> int:
    """Parte del tamaño objetivo que se reserva para el audio (~8 %)."""
    if track is None or duration <= 0:
        return 0
    total_kbps = target_mb * MB * 8 / duration / 1000
    budget = int(total_kbps * 0.08)
    if track.channels >= 6:
        return max(128, min(budget, 256))
    return max(64, min(budget, 128))


def _target_video_kbps(target_mb: int, duration: float, audio_kbps: int) -> int:
    total_kbps = target_mb * MB * 8 / duration / 1000
    # ~3 % de margen para el contenedor y los índices del MP4.
    return max(120, int((total_kbps - audio_kbps) * 0.97))


def _target_resolution(
    max_width: int, max_height: int, video_kbps: int
) -> tuple[int, int]:
    """Baja la resolución cuando el objetivo de bitrate es muy ajustado.

    A menos bits disponibles, más conviene reducir píxeles: así el vídeo se ve
    mejor y pesa lo mismo.
    """
    if video_kbps >= 900:
        cap_w, cap_h = 1920, 1080
    elif video_kbps >= 450:
        cap_w, cap_h = 1280, 720
    else:
        cap_w, cap_h = 854, 480
    return min(max_width, cap_w), min(max_height, cap_h)


def build_command(
    src: Path,
    dst: Path,
    info: MediaInfo,
    settings,
    custom_args: str = "",
    audio_index: Optional[int] = None,
    subtitle_index: Optional[int] = None,
    *,
    target_size_mb: Optional[int] = None,
    pass_number: int = 0,
    passlog: Optional[Path] = None,
) -> list[str]:
    threads = max(1, settings.encode_threads)
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-progress",
        "pipe:1",
        "-nostats",
        "-i",
        str(src),
    ]

    if custom_args:
        cmd.extend(shlex.split(custom_args))
        if "-threads" not in cmd:
            cmd.extend(["-threads", str(threads)])
        cmd.extend(["-y", str(dst)])
        return cmd

    audio_track = next((t for t in info.audio if t.index == audio_index), None)

    # Modo tamaño objetivo: 2 pasadas con bitrate calculado para no pasarse.
    video_kbps: Optional[int] = None
    target_audio_kbps = 0
    max_width, max_height = settings.max_width, settings.max_height
    if target_size_mb and pass_number and info.duration > 0:
        target_audio_kbps = _target_audio_kbps(
            audio_track, target_size_mb, info.duration
        )
        video_kbps = _target_video_kbps(
            target_size_mb, info.duration, target_audio_kbps
        )
        max_width, max_height = _target_resolution(
            max_width, max_height, video_kbps
        )

    cmd.extend(["-map", "0:v:0"])

    # En la primera pasada solo se analiza el vídeo: no se muxea audio ni subs.
    if pass_number != 1:
        # Pista de audio elegida. Si no hay audio en el archivo, se omite.
        if audio_track is not None:
            cmd.extend(["-map", f"0:{audio_track.index}"])
            source_kbps = audio_track.bitrate // 1000
            if target_audio_kbps:
                # Copiar solo si el audio original cabe en el presupuesto.
                if audio_track.codec == "aac" and 0 < source_kbps <= target_audio_kbps * 1.25:
                    cmd.extend(["-c:a", "copy"])
                else:
                    cmd.extend(["-c:a", "aac", "-b:a", f"{target_audio_kbps}k"])
            elif audio_track.codec == "aac":
                # Copiar AAC preserva calidad y ahorra tiempo.
                cmd.extend(["-c:a", "copy"])
            else:
                bitrate = settings.audio_bitrate
                if audio_track.channels >= 6:
                    bitrate = "320k"
                elif audio_track.channels == 2 and bitrate.endswith("k"):
                    bitrate = max(bitrate, "160k", key=lambda value: int(value[:-1]))
                if audio_track.bitrate and bitrate.endswith("k"):
                    # No gastar más bits que el audio original.
                    kbps = min(
                        int(bitrate[:-1]), max(64, audio_track.bitrate // 1000)
                    )
                    bitrate = f"{kbps}k"
                cmd.extend(["-c:a", "aac", "-b:a", bitrate])
        else:
            cmd.append("-an")

        # Subtítulos de texto elegidos, convertidos a mov_text para MP4.
        subtitle_track = next(
            (
                t
                for t in info.subtitles
                if t.index == subtitle_index and t.is_text_subtitle
            ),
            None,
        )
        if subtitle_track is not None:
            cmd.extend(["-map", f"0:{subtitle_track.index}", "-c:s", "mov_text"])
            language = subtitle_track.language.lower()
            if language and language != "und":
                cmd.extend(["-metadata:s:s:0", f"language={language}"])
            if subtitle_track.title:
                cmd.extend(["-metadata:s:s:0", f"title={subtitle_track.title}"])
        else:
            cmd.append("-sn")

    needs_scale = (
        info.width > max_width
        or info.height > max_height
        or info.width % 2
        or info.height % 2
    )
    if needs_scale:
        cmd.extend(
            [
                "-vf",
                (
                    f"scale='min({max_width},iw)':'min({max_height},ih)'"
                    ":force_original_aspect_ratio=decrease:force_divisible_by=2"
                ),
            ]
        )

    cmd.extend(
        [
            "-map_metadata",
            "0",
            "-c:v",
            "libx264",
            "-preset",
            settings.preset,
            "-pix_fmt",
            "yuv420p",
        ]
    )
    if video_kbps is not None and passlog is not None:
        cmd.extend(
            [
                "-b:v",
                f"{video_kbps}k",
                "-maxrate",
                f"{int(video_kbps * 1.2)}k",
                "-bufsize",
                f"{int(video_kbps * 2)}k",
                "-pass",
                str(pass_number),
                "-passlogfile",
                str(passlog),
            ]
        )
    else:
        cmd.extend(["-crf", str(settings.crf)])
    cmd.extend(
        [
            "-max_muxing_queue_size",
            "1024",
            "-threads",
            str(threads),
            "-filter_threads",
            "1",
        ]
    )
    if pass_number == 1:
        cmd.extend(["-an", "-sn", "-f", "null", "-"])
    else:
        cmd.extend(["-movflags", "+faststart", "-y", str(dst)])
    return cmd


ProgressCallback = Callable[[Optional[float], Optional[str]], Awaitable[None]]


async def compress(
    src: Path,
    dst: Path,
    info: MediaInfo,
    settings,
    custom_args: str = "",
    audio_index: Optional[int] = None,
    subtitle_index: Optional[int] = None,
    target_size_mb: Optional[int] = None,
    progress: Optional[ProgressCallback] = None,
    cancel: Optional[Callable[[], bool]] = None,
) -> CompressResult:
    started = time.monotonic()
    two_pass = bool(target_size_mb and info.duration > 0 and not custom_args)
    passlog = dst.with_name(dst.stem + "_2pass") if two_pass else None
    try:
        if passlog is not None and target_size_mb is not None:
            await _encode_pass(
                src, dst, info, settings, audio_index, subtitle_index,
                target_size_mb=target_size_mb, pass_number=1, passlog=passlog,
                progress=progress, base=0.0, span=50.0, cancel=cancel,
            )
            await _encode_pass(
                src, dst, info, settings, audio_index, subtitle_index,
                target_size_mb=target_size_mb, pass_number=2, passlog=passlog,
                progress=progress, base=50.0, span=50.0, cancel=cancel,
            )
        else:
            await _encode_pass(
                src, dst, info, settings, audio_index, subtitle_index,
                progress=progress, base=0.0, span=100.0, cancel=cancel,
            )
    finally:
        if passlog is not None:
            for leftover in passlog.parent.glob(passlog.name + "*"):
                leftover.unlink(missing_ok=True)
    if not dst.exists() or dst.stat().st_size == 0:
        raise CompressError("FFMPEG terminó sin generar el archivo comprimido.")
    if progress is not None:
        # Cierra la barra al 100 % aunque la última línea de progreso llegue antes.
        await progress(100.0, None)

    return CompressResult(output_size=dst.stat().st_size, elapsed=time.monotonic() - started)


async def _kill_on_cancel(
    process: asyncio.subprocess.Process, cancel: Callable[[], bool]
) -> None:
    """Mata FFMPEG en cuanto el trabajo se cancela."""
    while process.returncode is None:
        if cancel():
            try:
                process.kill()
            except ProcessLookupError:
                pass
            return
        await asyncio.sleep(1)


async def _encode_pass(
    src: Path,
    dst: Path,
    info: MediaInfo,
    settings,
    audio_index: Optional[int],
    subtitle_index: Optional[int],
    *,
    target_size_mb: Optional[int] = None,
    pass_number: int = 0,
    passlog: Optional[Path] = None,
    progress: Optional[ProgressCallback] = None,
    base: float = 0.0,
    span: float = 100.0,
    cancel: Optional[Callable[[], bool]] = None,
) -> None:
    cmd = build_command(
        src,
        dst,
        info,
        settings,
        audio_index=audio_index,
        subtitle_index=subtitle_index,
        target_size_mb=target_size_mb,
        pass_number=pass_number,
        passlog=passlog,
    )
    process = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        preexec_fn=_child_setup,
    )
    assert process.stdout is not None and process.stderr is not None

    tail: deque[str] = deque(maxlen=40)
    last_update = 0.0
    speed: Optional[str] = None

    async def read_stderr() -> None:
        async for raw in process.stderr:
            line = raw.decode("utf-8", "replace").strip()
            if line:
                tail.append(line)

    async def read_progress() -> None:
        nonlocal last_update, speed
        fraction = 0.0
        async for raw in process.stdout:
            line = raw.decode("utf-8", "replace").strip()
            if line.startswith("speed="):
                speed = line.split("=", 1)[1].strip()
                continue
            if not line.startswith("out_time_us="):
                continue
            try:
                microseconds = int(line.split("=", 1)[1])
            except ValueError:
                continue
            fraction = 0.0
            if info.duration > 0:
                fraction = min(
                    1.0, microseconds / 1_000_000 / info.duration
                )
            percent = base + span * fraction
            now = time.monotonic()
            if progress and (now - last_update >= 6 or fraction >= 0.995):
                last_update = now
                await progress(percent, speed if speed and speed != "N/A" else None)

    stderr_task = asyncio.create_task(read_stderr())
    progress_task = asyncio.create_task(read_progress())
    cancel_task = (
        asyncio.create_task(_kill_on_cancel(process, cancel))
        if cancel is not None
        else None
    )
    code = await process.wait()
    if cancel_task is not None:
        cancel_task.cancel()
    await asyncio.gather(
        stderr_task, progress_task, cancel_task, return_exceptions=True
    )
    if code != 0 and cancel is not None and cancel():
        raise CompressError("Compresión cancelada por el usuario.")

    if code != 0:
        detail = " ".join(list(tail)[-6:]).strip()
        raise CompressError(
            "FFMPEG no pudo comprimir el vídeo."
            + (f" Detalle: {detail[:500]}" if detail else "")
        )
