"""Formas de onda de las pistas para la sala de ensayo.

Responsabilidad:
- Decodificar cada pista con FFmpeg (mono, baja frecuencia de muestreo: solo interesa la envolvente)
  y reducirla a un número fijo de picos (máximo absoluto por tramo, 0..1 de la escala completa).
- Guardar el resultado en stems/waveform.json con la huella (tamaño y fecha) de las pistas de las que
  sale: si las pistas cambian (nueva separación), la huella deja de coincidir y se recalcula.

Los picos se guardan SIN normalizar: quien los dibuja los escala con el máximo de las 4 pistas, para que
una pista que suena poco se vea pequeña frente a las demás.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

logger = logging.getLogger(__name__)

STEM_KEYS = ("vocals", "drums", "bass", "other")
PEAK_COUNT = 1000  # resolución fija; el navegador la agrupa según el ancho del carril
SAMPLE_RATE = 8000  # Hz: de sobra para la envolvente de amplitud de una pista de ensayo
CACHE_NAME = "waveform.json"
CACHE_VERSION = 1


class WaveformError(Exception):
    """No se pudo obtener la forma de onda (FFmpeg ausente, archivo ilegible o tiempo agotado)."""


def ffmpeg_available() -> bool:
    """True si ffmpeg está en el PATH."""
    return shutil.which("ffmpeg") is not None


def compute_peaks(audio_path: Path, count: int = PEAK_COUNT, timeout: float = 60.0) -> list[float]:
    """Picos de amplitud de un archivo de audio: `count` valores entre 0 y 1 (menos si es muy corto)."""
    cmd = [
        "ffmpeg", "-v", "error", "-nostdin", "-i", str(audio_path),
        "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "f32le", "-",
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise WaveformError(f"No se pudo decodificar {audio_path.name}: {exc}") from exc
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip().splitlines()[-1:] or ["sin detalle"]
        raise WaveformError(f"FFmpeg no pudo leer {audio_path.name}: {detail[0]}")

    samples = np.abs(np.frombuffer(result.stdout, dtype="<f4"))
    if samples.size == 0:
        raise WaveformError(f"{audio_path.name} no contiene audio")
    buckets = min(count, samples.size)
    edges = np.linspace(0, samples.size, buckets + 1).astype(np.int64)[:-1]
    peaks = np.minimum(np.maximum.reduceat(samples, edges), 1.0)
    return [round(float(p), 3) for p in peaks]


def _fingerprint(stems_dir: Path) -> dict[str, list[int]]:
    """Tamaño y fecha de cada pista: cambian si las pistas se vuelven a generar."""
    fp = {}
    for key in STEM_KEYS:
        st = (stems_dir / f"{key}.mp3").stat()
        fp[key] = [st.st_size, st.st_mtime_ns]
    return fp


def load_or_compute(stems_dir: Path, timeout: float = 60.0) -> dict[str, list[float]]:
    """Picos de las 4 pistas de stems_dir, desde la caché si sigue siendo válida o calculándolos.

    Lanza WaveformError si falta FFmpeg o alguna pista no se puede leer, y OSError si falta una pista.
    """
    fingerprint = _fingerprint(stems_dir)
    cache_path = stems_dir / CACHE_NAME
    try:
        cached = json.loads(cache_path.read_text(encoding="utf-8"))
        if cached.get("version") == CACHE_VERSION and cached.get("fingerprint") == fingerprint:
            return cached["peaks"]
    except (OSError, ValueError, AttributeError, KeyError):
        pass  # sin caché o ilegible: se recalcula

    if not ffmpeg_available():
        raise WaveformError("FFmpeg no está instalado")

    with ThreadPoolExecutor(max_workers=len(STEM_KEYS)) as pool:
        results = pool.map(lambda key: compute_peaks(stems_dir / f"{key}.mp3", timeout=timeout), STEM_KEYS)
        peaks = dict(zip(STEM_KEYS, results))

    # Escritura atómica: otra petición simultánea nunca lee un JSON a medias
    payload = {"version": CACHE_VERSION, "fingerprint": fingerprint, "peaks": peaks}
    tmp_path = cache_path.with_name(f"{CACHE_NAME}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp_path.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
        tmp_path.replace(cache_path)
    except OSError as exc:  # sin caché se sigue sirviendo el resultado; se recalculará la próxima vez
        logger.warning("No se pudo guardar %s: %s", cache_path, exc)
        tmp_path.unlink(missing_ok=True)
    return peaks
