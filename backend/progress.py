"""Progreso de las separaciones en curso, en memoria y seguro entre hilos.

Responsabilidad:
- Guardar, por sesión, el avance global (0.0–1.0) y la fase de la separación.
- Traducir los eventos del callback de Demucs a una fracción de avance.

El registro vive en memoria del proceso: no se persiste porque solo describe trabajo en curso
(al reiniciar, una separación interrumpida vuelve a la cola; ver StorageManager.recover_interrupted_sessions).
"""
import threading
from dataclasses import dataclass
from enum import Enum
from typing import Any, Optional


class Phase(str, Enum):
    QUEUED = "queued"          # esperando a que termine otra separación (o, con un enlace, otra descarga)
    RESOLVING = "resolving"    # enlace: consultando el sitio (título, duración, formato) antes de descargar
    FETCHING = "fetching"      # enlace: descargando el audio
    DOWNLOADING = "downloading"  # descargando los pesos del modelo (la primera vez que se usa un perfil)
    SEPARATING = "separating"  # inferencia de Demucs
    ENCODING = "encoding"      # codificación de los stems a MP3
    # Al terminar no hay fase "done": la sesión pasa a READY y su entrada se borra del registro


# Reparto del avance global: la inferencia es lo caro; la codificación MP3, el último tramo
SEPARATING_SHARE = 0.9


@dataclass(frozen=True)
class Progress:
    fraction: float
    phase: Phase


class ProgressRegistry:
    """Registro en memoria del progreso por sesión, protegido por un lock."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[str, Progress] = {}

    def set(self, session_id: str, fraction: float, phase: Phase) -> None:
        """Registra el avance. Nunca retrocede: con segmentos en paralelo los eventos pueden llegar
        desordenados, y una barra que vuelve atrás confunde más que una que se detiene un momento.
        """
        fraction = min(max(fraction, 0.0), 1.0)
        with self._lock:
            previous = self._entries.get(session_id)
            if previous is not None:
                fraction = max(fraction, previous.fraction)
            self._entries[session_id] = Progress(fraction=fraction, phase=phase)

    def get(self, session_id: str) -> Optional[Progress]:
        with self._lock:
            return self._entries.get(session_id)

    def clear(self, session_id: str) -> None:
        with self._lock:
            self._entries.pop(session_id, None)


progress_registry = ProgressRegistry()


def demucs_fraction(info: dict[str, Any], shifts: int, segment_samples: Optional[int]) -> float:
    """Fracción de la inferencia (0.0–1.0) completada según un evento del callback de Demucs.

    Fórmula de demucs (models y shift_idx vienen en el evento):
        (model_idx_in_bag + (shift_idx + posición / audio_length) / max(shifts, 1)) / models

    Matiz: en ambos estados, segment_offset es el INICIO del segmento. En "start" esa es la
    posición alcanzada; en "end" el segmento ya está hecho, así que se usa su final
    (offset + segment_samples). Sin esto, terminar el primer segmento contaría como 0 %.
    """
    audio_length = max(int(info.get("audio_length") or 0), 1)
    position = int(info.get("segment_offset", 0))
    if info.get("state") == "end" and segment_samples:
        position += segment_samples
    within_pass = min(position / audio_length, 1.0)

    passes = max(shifts, 1)
    models = max(int(info.get("models", 1)), 1)
    fraction = (info.get("model_idx_in_bag", 0) + (info.get("shift_idx", 0) + within_pass) / passes) / models
    return min(max(fraction, 0.0), 1.0)
