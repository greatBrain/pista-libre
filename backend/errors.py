"""Traducción de errores técnicos a mensajes para el usuario (paso 09).

Un solo lugar decide qué ve el usuario cuando algo falla: un código estable (para que el cliente
elija la acción, p. ej. "Reintentar" o "Elegir otro archivo") y un mensaje que dice qué hacer.
El detalle técnico (traza, rutas, salida de Demucs) va solo al log, nunca a la respuesta.

Cómo se reconoce cada causa (comprobado con demucs 4.1.0 y PyTorch en esta máquina):
- Audio ilegible: demucs.api.LoadAudioError, tras fallar sphn y FFmpeg.
- Falta de memoria: MemoryError, o RuntimeError de PyTorch con "not enough memory" (CPU:
  "DefaultCPUAllocator: not enough memory…") u "out of memory" (CUDA).
- Modelo sin descargar y sin red: torch.hub lanza urllib.error.URLError (causada por un
  ConnectionError); es el único punto del flujo que usa la red.
- Disco lleno: OSError con errno ENOSPC (en Windows, ERROR_DISK_FULL se traduce a ENOSPC).
Las excepciones suelen llegar envueltas (AudioProcessingError "from exc"), así que se recorre
toda la cadena de causas.
"""
from __future__ import annotations

import errno
import socket
from enum import Enum
from typing import Iterator
from urllib.error import URLError


class ErrorCode(str, Enum):
    """Códigos estables que ve el cliente. Solo se añaden; nunca se renombran."""

    UNREADABLE_AUDIO = "unreadable_audio"
    OUT_OF_MEMORY = "out_of_memory"
    MODEL_UNAVAILABLE = "model_unavailable"
    DISK_FULL = "disk_full"
    INTERRUPTED = "interrupted"
    UNKNOWN = "unknown"
    # Validación del audio (ya se usaban como texto en storage_manager) y descarga por enlace (paso 12)
    TOO_LONG = "too_long"
    TOO_LARGE = "too_large"
    INVALID_URL = "invalid_url"
    DRM_PROTECTED = "drm_protected"
    PLAYLIST = "playlist"
    LIVE_STREAM = "live_stream"
    PRIVATE_OR_RESTRICTED = "private_or_restricted"
    NETWORK = "network"
    DOWNLOAD_FAILED = "download_failed"


MESSAGES: dict[ErrorCode, str] = {
    ErrorCode.UNREADABLE_AUDIO: "No pudimos leer este archivo. Prueba exportarlo como MP3 o WAV.",
    # El plan sugería "Prueba el perfil Rápido": ese perfil no existe hasta el paso 11
    ErrorCode.OUT_OF_MEMORY: "La canción es demasiado larga para la memoria de este equipo. Prueba con una canción más corta.",
    ErrorCode.MODEL_UNAVAILABLE: "Falta descargar el modelo de IA y no hay conexión a internet.",
    ErrorCode.DISK_FULL: "No queda espacio en disco. Borra proyectos antiguos.",
    ErrorCode.INTERRUPTED: "La separación se interrumpió varias veces. Vuelve a intentarlo.",
    ErrorCode.UNKNOWN: "Algo salió mal al separar. Vuelve a intentarlo.",
    # Textos por defecto; la validación y la descarga dan uno más concreto cuando lo saben (la duración real)
    ErrorCode.TOO_LONG: "La canción supera la duración máxima.",
    ErrorCode.TOO_LARGE: "El audio supera el tamaño máximo.",
    # Descarga por enlace (paso 12): qué pasó y qué hacer
    ErrorCode.INVALID_URL: "Esto no parece un enlace. Copia la dirección completa de la canción (empieza por https://).",
    ErrorCode.DRM_PROTECTED: "Este servicio protege su música con DRM y no se puede descargar. Busca la canción en YouTube o SoundCloud.",
    ErrorCode.PLAYLIST: "Es una lista de reproducción. Abre una sola canción y copia su enlace.",
    ErrorCode.LIVE_STREAM: "Es una emisión en directo. Espera a que termine y usa el enlace del vídeo publicado.",
    ErrorCode.PRIVATE_OR_RESTRICTED: "No se puede descargar: es privado, tiene restricciones (edad, país o suscripción) o ya no está disponible.",
    ErrorCode.NETWORK: "No se pudo conectar con el sitio. Comprueba tu conexión a internet y vuelve a intentarlo.",
    ErrorCode.DOWNLOAD_FAILED: "No se pudo descargar desde este sitio. Si se repite, actualiza yt-dlp: los sitios cambian a menudo.",
}

_MEMORY_MARKERS = ("not enough memory", "out of memory")


def _causes(exc: BaseException) -> Iterator[BaseException]:
    """La excepción y todas sus causas (__cause__ / __context__), sin repetir ni entrar en ciclos."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def _classify(exc: BaseException) -> ErrorCode | None:
    # Por nombre y módulo: importar demucs.api solo para comparar cargaría PyTorch entero
    if type(exc).__name__ == "LoadAudioError" and type(exc).__module__.startswith("demucs"):
        return ErrorCode.UNREADABLE_AUDIO
    if isinstance(exc, MemoryError):
        return ErrorCode.OUT_OF_MEMORY
    if isinstance(exc, RuntimeError) and any(m in str(exc).lower() for m in _MEMORY_MARKERS):
        return ErrorCode.OUT_OF_MEMORY
    # Antes que el disco lleno: URLError y los errores de red también son OSError
    if isinstance(exc, (URLError, ConnectionError, socket.gaierror)):
        return ErrorCode.MODEL_UNAVAILABLE
    if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
        return ErrorCode.DISK_FULL
    return None


def humanize_error(exc: BaseException) -> tuple[ErrorCode, str]:
    """Código estable y mensaje para el usuario de una excepción de la separación."""
    for cause in _causes(exc):
        code = _classify(cause)
        if code is not None:
            return code, MESSAGES[code]
    return ErrorCode.UNKNOWN, MESSAGES[ErrorCode.UNKNOWN]
