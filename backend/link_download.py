"""Descarga del audio de un enlace con yt-dlp (paso 12). Sin base de datos ni estado: solo el enlace,
una carpeta de trabajo y las reglas; el flujo de la sesión está en backend/link_import.py.

Por qué yt-dlp: descarga de YouTube, SoundCloud, Bandcamp y cientos de sitios más (y archivos de audio
sueltos), tiene API de Python, licencia Unlicense y publica versiones cada pocas semanas, que es lo que
hace falta: los sitios cambian y rompen las versiones viejas. Demucs y FFmpeg no descargan nada.

Lo que se comprobó en yt-dlp 2026.12.12 antes de escribir esto:
- `max_filesize` solo actúa si el servidor declara Content-Length (y entonces omite la descarga sin
  error). Sin Content-Length o con HLS (SoundCloud sirve HLS) no limita nada. Por eso el tamaño se
  vigila aquí: con la estimación antes de descargar y contando bytes mientras se descarga.
- `match_filter` recibe la información con el formato ya elegido (tamaño incluido) antes de descargar,
  y una excepción lanzada ahí, o en un progress hook, llega tal cual a quien llamó. Así se rechaza sin
  descargar nada y se cancela a mitad (la cancelación del paso 07 hereda de KeyboardInterrupt y también pasa).
- Un error de red llega como DownloadError ← ExtractorError ← TransportError ← ConnectionRefusedError
  o socket.gaierror; un sitio no compatible, como UnsupportedError. Se clasifica recorriendo la cadena.
- YouTube necesita yt-dlp-ejs y un intérprete de JavaScript; yt-dlp solo activa Deno por defecto, así
  que se activan también Node y Bun (usa el primero que encuentre). Sin ninguno, hoy funciona con aviso
  de "deprecated".
- Una descarga cortada deja archivos .part: todo se escribe en una carpeta de trabajo que se borra.
"""
from __future__ import annotations

import errno
import logging
import re
import socket
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

from backend.config import settings
from backend.errors import MESSAGES, ErrorCode
from backend.storage_manager import format_minutes

logger = logging.getLogger(__name__)

# Intérpretes de JavaScript para YouTube, por orden de preferencia de yt-dlp; usa el primero disponible
JS_RUNTIMES = ("deno", "node", "bun")

# Servicios que cifran su catálogo con DRM (Widevine/FairPlay): ninguna herramienta legítima lo descarga.
# En Spotify solo la música: sus podcasts sí se pueden descargar.
_SPOTIFY_MUSIC_PATH = re.compile(r"^/(intl-[a-z-]+/)?(track|album|playlist|artist)/", re.I)
_DRM_SERVICES = {"spotify": "Spotify", "music.apple.com": "Apple Music"}

# Rango de la barra que ocupa la descarga en el progreso de la sesión (0–1); la separación ocupa el resto
DOWNLOAD_SHARE = 0.2

ProgressCallback = Callable[[float, int, Optional[int]], None]


def link_download_available() -> bool:
    """True si yt-dlp está instalado. Se importa al usarlo: cargarlo cuesta y la app funciona sin él."""
    try:
        import yt_dlp  # noqa: F401
    except ImportError:
        return False
    return True


class DownloadInterrupted(Exception):
    """Base de las señales que lanza quien llama desde sus callbacks para detener la descarga sin que sea
    un error (p. ej. "esta canción ya está separada"). fetch las deja pasar tal cual."""


class LinkRejected(Exception):
    """El enlace o su contenido no se pueden usar: lleva el código estable y el mensaje para el usuario."""

    def __init__(self, code: ErrorCode, message: Optional[str] = None, detail: str = "") -> None:
        super().__init__(message or MESSAGES[code])
        self.code = code
        self.message = message or MESSAGES[code]
        # Para el log: la causa técnica (tipo y estado HTTP), sin el enlace. Nunca llega al usuario
        self.detail = detail


@dataclass(frozen=True)
class DownloadedAudio:
    path: Path
    title: str
    source_id: str  # "<extractor>:<id>": el mismo para youtu.be/x, youtube.com/watch?v=x&t=10...
    duration_seconds: Optional[float]


def check_link(raw: str) -> str:
    """Valida el enlace sin usar la red y lo devuelve limpio. Lanza LinkRejected.

    Solo http(s): file:// leería archivos del equipo (yt-dlp ya lo bloquea; aquí se rechaza antes) y
    otros esquemas no traen audio. Sin usuario:contraseña en el enlace: acabarían en los logs.
    No se bloquean direcciones privadas: la app solo escucha en 127.0.0.1, quien pega el enlace es el
    propio usuario, y un archivo en su red local (un NAS) es un uso legítimo. Lo que podría abusar de
    ello, una web ajena pidiendo la descarga desde el navegador, lo frena la comprobación de origen
    del endpoint.
    """
    url = (raw or "").strip()
    if not url or len(url) > settings.max_url_length or any(ch.isspace() for ch in url):
        raise LinkRejected(ErrorCode.INVALID_URL)
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        parts.port  # noqa: B018 — urlsplit solo valida el puerto al leerlo
    except ValueError:  # p. ej. un puerto no numérico o fuera de rango
        raise LinkRejected(ErrorCode.INVALID_URL) from None
    if parts.scheme.lower() not in ("http", "https") or not host:
        raise LinkRejected(ErrorCode.INVALID_URL)
    if parts.username or parts.password:
        raise LinkRejected(ErrorCode.INVALID_URL, "El enlace no puede llevar usuario ni contraseña.")
    service = _drm_service(host, parts.path)
    if service:
        raise LinkRejected(
            ErrorCode.DRM_PROTECTED,
            f"{service} protege su música con DRM y no se puede descargar. Busca la canción en YouTube o SoundCloud.",
        )
    return url


def _drm_service(host: str, path: str) -> Optional[str]:
    if host == "open.spotify.com" or host.endswith(".spotify.com") or host == "spotify.com":
        return _DRM_SERVICES["spotify"] if _SPOTIFY_MUSIC_PATH.match(path or "/") else None
    if host == "music.apple.com":
        return _DRM_SERVICES["music.apple.com"]
    return None


def describe_link(url: str) -> str:
    """El sitio, sin "www." ni "m.": nombre provisional del proyecto y lo único del enlace que va a los logs
    (la ruta y la consulta pueden llevar datos personales o tokens)."""
    try:
        host = urlsplit(url).hostname or "?"
    except ValueError:
        return "?"
    return re.sub(r"^(www|m)\.", "", host)


def clean_title(raw: Optional[str], fallback: str) -> str:
    """Título del sitio, apto para nombre del proyecto: sin caracteres de control ni de formato (p. ej. los
    que invierten la dirección del texto, usados para disfrazar nombres), sin barras (cortarían el nombre
    al tratarlo como ruta), sin espacios repetidos y con 120 caracteres como máximo."""
    text = unicodedata.normalize("NFC", raw or "")
    text = "".join(ch for ch in text if unicodedata.category(ch)[0] != "C")
    text = text.replace("/", "∕").replace("\\", "∕")
    text = " ".join(text.split())[:120].strip(" .")
    return text or fallback


class _YtLogger:
    """Mensajes de yt-dlp al log de la app (nunca a la consola). Sus errores se registran al clasificarlos."""

    def debug(self, message: str) -> None:
        logger.debug("yt-dlp: %s", message)

    def info(self, message: str) -> None:
        logger.debug("yt-dlp: %s", message)

    def warning(self, message: str) -> None:
        logger.warning("yt-dlp: %s", message)

    def error(self, message: str) -> None:
        logger.debug("yt-dlp: %s", message)


def _default_factory(params: dict[str, Any]) -> Any:
    import yt_dlp

    return yt_dlp.YoutubeDL(params)


class LinkDownloader:
    """Descarga el mejor audio de un enlace en una carpeta de trabajo, con límites y cancelación.

    `ydl_factory` crea el YoutubeDL a partir de sus opciones; los tests lo sustituyen por uno simulado.
    Cada descarga crea el suyo: YoutubeDL no es seguro entre hilos y la cola descarga dos a la vez.
    """

    def __init__(self, ydl_factory: Optional[Callable[[dict[str, Any]], Any]] = None) -> None:
        self._factory = ydl_factory or _default_factory

    def fetch(
        self,
        url: str,
        work_dir: Path,
        *,
        on_progress: ProgressCallback,
        check_cancel: Callable[[], None],
        before_download: Callable[[dict[str, Any]], None] = lambda info: None,
    ) -> DownloadedAudio:
        """Descarga y devuelve el audio. Lanza LinkRejected con el motivo, o lo que lance check_cancel.

        Orden: consulta el sitio (título, duración, formato) → comprueba lista, directo, DRM, duración y
        tamaño estimado → before_download(info) (p. ej. "ya separada") → descarga contando bytes →
        comprueba el archivo. Nada se descarga si algo de lo previo falla.
        """
        deadline = time.monotonic() + settings.download_deadline_seconds
        max_bytes = settings.max_upload_size_bytes

        def match_filter(info: dict[str, Any], *, incomplete: Any = False) -> None:
            # Con una lista, extract_flat deja sus entradas sin resolver ("url"): se rechaza a la primera
            if info.get("_type") == "url":
                raise LinkRejected(ErrorCode.PLAYLIST)
            if incomplete:
                return None
            check_cancel()
            self._check_info(info, max_bytes)
            before_download(info)
            return None

        def progress_hook(event: dict[str, Any]) -> None:
            check_cancel()
            if time.monotonic() > deadline:
                raise LinkRejected(
                    ErrorCode.NETWORK,
                    f"La conexión es demasiado lenta: la descarga no terminó en "
                    f"{int(settings.download_deadline_seconds // 60)} minutos. Vuelve a intentarlo más tarde.",
                )
            if event.get("status") != "downloading":
                return
            done = int(event.get("downloaded_bytes") or 0)
            declared = event.get("total_bytes")
            if (declared and declared > max_bytes) or done > max_bytes:
                raise LinkRejected(ErrorCode.TOO_LARGE, _too_large_message())
            total = declared or event.get("total_bytes_estimate")
            if total:
                fraction = done / total
            elif event.get("fragment_count"):  # HLS/DASH sin tamaño: por fragmentos
                fraction = (event.get("fragment_index") or 0) / event["fragment_count"]
            else:
                fraction = 0.0
            on_progress(min(max(fraction, 0.0), 1.0), done, int(total) if total else None)

        def postprocessor_hook(event: dict[str, Any]) -> None:
            check_cancel()  # p. ej. el reempaquetado de HLS con FFmpeg

        work_dir.mkdir(parents=True, exist_ok=True)
        params: dict[str, Any] = {
            "format": "bestaudio/best",  # el mejor audio, tal cual: Demucs lo decodifica (no recomprimir)
            "noplaylist": True,  # watch?v=X&list=Y → solo X
            "extract_flat": "in_playlist",  # una lista no se resuelve entera (cientos de peticiones)
            "match_filter": match_filter,
            "progress_hooks": [progress_hook],
            "postprocessor_hooks": [postprocessor_hook],
            "paths": {"home": str(work_dir), "temp": str(work_dir)},
            "outtmpl": {"default": "download.%(ext)s"},  # nunca el título en la ruta del disco
            "overwrites": True,
            "continuedl": False,
            "cachedir": False,  # sin caché en la carpeta del usuario (medido: no acelera la consulta)
            "socket_timeout": settings.download_socket_timeout_seconds,
            "retries": 3,
            "fragment_retries": 3,
            "extractor_retries": 2,
            "enable_file_urls": False,  # explícito: file:// leería archivos del equipo
            "js_runtimes": {name: {} for name in JS_RUNTIMES},
            "logger": _YtLogger(),
            "quiet": True,
            "noprogress": True,
            "color": "no_color",
        }
        logger.info("Consultando el enlace de %s", describe_link(url))
        try:
            with self._factory(params) as ydl:
                info = ydl.extract_info(url, download=True)
        except (LinkRejected, DownloadInterrupted):
            raise
        except Exception as exc:
            for cause in _causes(exc):  # por si yt-dlp la envolvió
                if isinstance(cause, DownloadInterrupted):
                    raise cause from exc
            raise classify_download_error(exc) from exc

        if not info or info.get("_type") in ("playlist", "multi_video"):
            raise LinkRejected(ErrorCode.PLAYLIST)
        path = self._downloaded_file(info, work_dir)
        source_id = f"{info.get('extractor_key') or info.get('extractor') or 'generic'}:{info.get('id')}"
        return DownloadedAudio(
            path=path,
            title=clean_title(info.get("title"), fallback=describe_link(url)),
            source_id=source_id,
            duration_seconds=info.get("duration"),
        )

    @staticmethod
    def _check_info(info: dict[str, Any], max_bytes: int) -> None:
        """Lo que se sabe antes de descargar: directo, DRM, duración y tamaño estimado."""
        if info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming", "post_live"):
            raise LinkRejected(ErrorCode.LIVE_STREAM)
        formats = info.get("requested_formats") or [info]
        if any(f.get("has_drm") for f in formats):
            raise LinkRejected(ErrorCode.DRM_PROTECTED)
        duration = info.get("duration")
        if duration and duration > settings.max_duration_seconds:
            raise LinkRejected(
                ErrorCode.TOO_LONG,
                f"La canción dura {format_minutes(duration)} min y el máximo es de "
                f"{format_minutes(settings.max_duration_seconds)} min.",
            )
        estimate = sum(int(f.get("filesize") or f.get("filesize_approx") or 0) for f in formats)
        if estimate > max_bytes:
            raise LinkRejected(ErrorCode.TOO_LARGE, _too_large_message())

    @staticmethod
    def _downloaded_file(info: dict[str, Any], work_dir: Path) -> Path:
        candidates = [
            Path(d["filepath"]) for d in info.get("requested_downloads") or [] if d.get("filepath")
        ] or sorted(work_dir.glob("download.*"))
        files = [p for p in candidates if p.is_file() and p.suffix not in (".part", ".ytdl")]
        if not files:
            raise LinkRejected(ErrorCode.DOWNLOAD_FAILED)
        path = files[0]
        size = path.stat().st_size
        if size == 0:
            raise LinkRejected(ErrorCode.DOWNLOAD_FAILED)
        if size > settings.max_upload_size_bytes:
            raise LinkRejected(ErrorCode.TOO_LARGE, _too_large_message())
        if path.suffix.lower() not in settings.original_audio_extensions:
            raise LinkRejected(
                ErrorCode.DOWNLOAD_FAILED, "Este enlace no trae el audio en un formato que podamos usar."
            )
        return path


def _too_large_message() -> str:
    return f"El audio supera el máximo de {settings.max_upload_size_bytes // (1024 * 1024)} MB."


def _causes(exc: BaseException) -> list[BaseException]:
    """La excepción y todas sus causas: __cause__/__context__ y las de yt-dlp, que también las guarda en
    exc_info (DownloadError) y en .cause (ExtractorError, TransportError). Sin repetir y con tope."""
    chain: list[BaseException] = []
    pending: list[BaseException] = [exc]
    while pending and len(chain) < 30:
        current = pending.pop(0)
        if any(current is seen for seen in chain):
            continue
        chain.append(current)
        wrapped = getattr(current, "exc_info", None)
        for nested in (
            current.__cause__,
            wrapped[1] if isinstance(wrapped, tuple) and len(wrapped) > 1 else None,
            getattr(current, "cause", None),
            current.__context__,
        ):
            if isinstance(nested, BaseException):
                pending.append(nested)
    return chain


def classify_download_error(exc: BaseException) -> LinkRejected:
    """Traduce un fallo de yt-dlp a un motivo para el usuario. La red manda sobre lo demás: un sitio
    "no disponible" porque no hay conexión es un problema de red, no de permisos."""
    chain = _causes(exc)
    names = {type(e).__name__ for e in chain}
    for e in chain:
        if isinstance(e, LinkRejected):
            return e
    rejected = _classify(chain, names)
    statuses = [str(getattr(e, "status", "")) for e in chain if type(e).__name__ == "HTTPError"]
    rejected.detail = " ← ".join(type(e).__name__ for e in chain) + (f" (HTTP {statuses[0]})" if statuses else "")
    return rejected


def _classify(chain: list[BaseException], names: set[str]) -> LinkRejected:
    for e in chain:
        if isinstance(e, OSError) and e.errno == errno.ENOSPC:
            return LinkRejected(ErrorCode.DISK_FULL)
    for e in chain:
        status = getattr(e, "status", None)
        if type(e).__name__ == "HTTPError" and isinstance(status, int):
            if status == 429 or status >= 500:
                return LinkRejected(
                    ErrorCode.NETWORK, "El sitio no responde ahora mismo. Vuelve a intentarlo en unos minutos."
                )
            if status in (404, 410):
                return LinkRejected(ErrorCode.PRIVATE_OR_RESTRICTED, "Este enlace ya no existe: el sitio no lo encuentra.")
            if status in (401, 403):
                # Medido: Wikimedia responde 403 a yt-dlp por su política de robots. No se esquiva
                return LinkRejected(
                    ErrorCode.PRIVATE_OR_RESTRICTED,
                    "El sitio no permite descargar este enlace. Prueba con otro sitio o descarga el archivo y súbelo.",
                )
            return LinkRejected(ErrorCode.PRIVATE_OR_RESTRICTED)
    if "TransportError" in names or any(
        isinstance(e, (ConnectionError, TimeoutError, socket.gaierror, socket.timeout)) for e in chain
    ):
        return LinkRejected(ErrorCode.NETWORK)
    if "GeoRestrictedError" in names:
        return LinkRejected(ErrorCode.PRIVATE_OR_RESTRICTED, "Este contenido no está disponible en tu país.")
    if "UnsupportedError" in names:
        return LinkRejected(
            ErrorCode.INVALID_URL, "No encontramos audio en este enlace. Prueba con el enlace directo a la canción."
        )
    # Un error "esperado" de un extractor es el sitio diciendo que no: privado, edad, borrado, suscripción...
    if any(type(e).__name__ == "ExtractorError" and getattr(e, "expected", False) for e in chain):
        return LinkRejected(ErrorCode.PRIVATE_OR_RESTRICTED)
    return LinkRejected(ErrorCode.DOWNLOAD_FAILED)
