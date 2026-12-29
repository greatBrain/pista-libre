"""Configuración centralizada del backend de Pista Libre.
Gestiona rutas del sistema de archivos y parámetros del servidor de forma declarativa.
"""
import logging
import os
import sys
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv
from platformdirs import user_data_path
from pydantic import BaseModel

from backend.cpu_threads import detect_cores, resolve_torch_threads

load_dotenv()


class ProfileKey(str, Enum):
    FAST = "fast"
    BALANCED = "balanced"
    MAX = "max"


@dataclass(frozen=True)
class SeparationProfile:
    """Modelo y parámetros de Demucs, y codificación MP3, de un perfil de calidad.

    segment: segundos por pasada; None = el del modelo (obligatorio en los Transformer htdemucs*,
    que aceptan como máximo 7,8 s). shifts: pasadas desplazadas que se promedian; multiplican el
    tiempo, así que solo se usan en GPU (gpu_shifts). reference_rtf: segundos de proceso por segundo
    de audio en CPU, medidos en un i7-8565U con 4 hilos (paso 11); el tiempo estimado lo sustituye por el RTF
    real de las últimas separaciones del perfil en cuanto las hay.
    """

    key: ProfileKey
    label: str
    model: str
    overlap: float
    segment: Optional[int]
    gpu_shifts: int
    mp3_bitrate: int
    mp3_preset: int  # LAME: 2 = mejor calidad, 7 = más rápido
    reference_rtf: float


PROFILES: dict[ProfileKey, SeparationProfile] = {
    profile.key: profile
    for profile in (
        # Demucs v3: el más rápido en CPU. Ventana de 24 s y solapamiento del 2 %: menos pasadas
        SeparationProfile(ProfileKey.FAST, "Rápido", "hdemucs_mmi", 0.02, 24, 0, 192, 7, 0.5),
        # Hybrid Transformer v4, el recomendado por Demucs. Solapamiento 0,1 (la documentación dice que
        # el 0,25 por defecto "can probably be reduced to 0.1")
        SeparationProfile(ProfileKey.BALANCED, "Equilibrado", "htdemucs", 0.1, None, 0, 256, 2, 1.1),
        # htdemucs afinado: 4 submodelos, uno por pista ("4 times more time but might be a bit better")
        SeparationProfile(ProfileKey.MAX, "Máxima", "htdemucs_ft", 0.25, None, 1, 320, 2, 4.6),
    )
}


def _default_profile(value: Optional[str]) -> ProfileKey:
    try:
        return ProfileKey((value or ProfileKey.FAST.value).strip().lower())
    except ValueError:
        logging.getLogger(__name__).warning(
            "DEMUCS_PROFILE=%s no es válido (fast, balanced o max): se usa fast", value
        )
        return ProfileKey.FAST


_torch_threads, _torch_threads_reason = resolve_torch_threads(os.getenv("DEMUCS_TORCH_THREADS"), *detect_cores())

ENVIRONMENTS = ("development", "production")


def parse_environment(value: Optional[str]) -> str:
    """PISTA_ENV. Un valor desconocido detiene el arranque: un error de tecleo en producción no debe
    convertirse en silencio en un servidor de desarrollo (con recarga y /docs)."""
    env = (value or "development").strip().lower()
    if env not in ENVIRONMENTS:
        raise ValueError(f"PISTA_ENV={value!r} no es válido: usa development o production.")
    return env


def parse_hosts(value: Optional[str]) -> list[str]:
    """PISTA_ALLOWED_HOSTS: nombres separados por comas con los que se puede llegar al servidor."""
    return [host.strip().lower() for host in (value or "localhost,127.0.0.1").split(",") if host.strip()]


def default_data_root() -> Path:
    """Carpeta de datos de la cuenta (local, no itinerante: los proyectos pesan unos 6 MB por minuto)."""
    return user_data_path("pista-libre" if sys.platform.startswith("linux") else "Pista Libre", appauthor=False)


class Settings(BaseModel):
    app_name: str = "Pista Libre"
    app_version: str = "0.1.0"

    # Desarrollo y producción ejecutan el mismo código; el entorno solo decide la recarga al editar y la
    # documentación interactiva de la API (/docs). Seguridad de red y datos son iguales en ambos.
    environment: str = parse_environment(os.getenv("PISTA_ENV"))
    # Solo este equipo por defecto. Para abrirla en la red local (p. ej. desde el móvil): PISTA_HOST=0.0.0.0
    # y, en PISTA_ALLOWED_HOSTS, la IP o el nombre con que se la llame.
    host: str = os.getenv("PISTA_HOST", "127.0.0.1")
    port: int = int(os.getenv("PISTA_PORT", "8000"))
    # Cabecera Host aceptada. Frena el "DNS rebinding": una web que hace que su dominio apunte a
    # 127.0.0.1 para hablar con la app local como si fuera ella misma.
    allowed_hosts: list[str] = parse_hosts(os.getenv("PISTA_ALLOWED_HOSTS"))

    @property
    def is_development(self) -> bool:
        return self.environment == "development"

    # Rutas absolutas del proyecto (resueltas respecto a este archivo)
    backend_dir: Path = Path(__file__).resolve().parent
    root_dir: Path = backend_dir.parent
    frontend_dir: Path = root_dir / "frontend"
    templates_dir: Path = frontend_dir / "templates"
    # Datos del usuario (proyectos y base), nunca junto al código: la carpeta de datos de la cuenta según
    # el sistema (Windows %LOCALAPPDATA%\Pista Libre, macOS ~/Library/Application Support/Pista Libre,
    # Linux ~/.local/share/pista-libre). Un servidor la fija con PISTA_DATA_DIR (p. ej. /var/lib/pista-libre).
    data_root: Path = Path(os.getenv("PISTA_DATA_DIR") or default_data_root()).expanduser().resolve()
    storage_dir: Path = data_root / "storage"  # PÚBLICA: se sirve en /storage (solo audio)
    data_dir: Path = data_root / "data"  # PRIVADA: nunca se monta como estático
    db_path: Path = data_dir / "pista_libre.db"
    
    # Restricciones de archivos de audio
    allowed_audio_extensions: set[str] = {".mp3", ".wav", ".m4a", ".flac", ".ogg", ".aac"}
    # El coste de Demucs depende de los SEGUNDOS de audio, no de los MB: el límite real es la duración.
    # El tamaño solo protege al servidor. Ojo: un WAV de 16 bits/44,1 kHz/estéreo ocupa ≈ 10,1 MB por
    # minuto, así que 150 MB cubren ≈ 14 min 50 s de WAV; MP3 y FLAC de 15 min caben de sobra
    max_upload_size_bytes: int = 150 * 1024 * 1024
    max_duration_seconds: int = int(os.getenv("MAX_DURATION_SECONDS", "900"))  # 15 min
    min_free_disk_bytes: int = 1024 * 1024 * 1024  # por debajo de 1 GB libre no se aceptan subidas
    ffprobe_timeout_seconds: float = 10.0
    waveform_timeout_seconds: float = 60.0  # decodificar una pista para dibujar su forma de onda
    chunk_read_size_bytes: int = 64 * 1024  # 64 KB tamaño de bloque para streaming seguro anti-OOM

    # Descarga por enlace (paso 12). Mismos límites que una subida: 150 MB y max_duration_seconds.
    # Extensiones que puede traer una descarga además de las de subida: YouTube y otros sitios sirven
    # Opus en WebM, Wikimedia sirve .oga y un vídeo sin pista de audio aparte llega como .mp4. Demucs y
    # ffprobe las leen con FFmpeg; no se recodifican (se perdería calidad antes de separar).
    downloaded_audio_extensions: set[str] = {".webm", ".opus", ".oga", ".mp4"}
    max_url_length: int = 2048
    download_socket_timeout_seconds: float = 20.0  # sin respuesta del sitio en este tiempo: error de red
    # Tope de la descarga completa: una conexión que no se corta pero apenas avanza no la bloquea para siempre
    download_deadline_seconds: float = 600.0

    @property
    def original_audio_extensions(self) -> set[str]:
        """Las que puede tener el original de una sesión: subido o descargado."""
        return self.allowed_audio_extensions | self.downloaded_audio_extensions

    # Configuración del motor de separación (Real por defecto; configurable vía MOCK_DEMUCS=true)
    mock_demucs: bool = os.getenv("MOCK_DEMUCS", "false").lower() in {"1", "true", "yes"}
    # Perfil de calidad de las separaciones que no piden otro (fast por defecto: el más rápido)
    default_profile: ProfileKey = _default_profile(os.getenv("DEMUCS_PROFILE"))
    # auto: GPU NVIDIA si PyTorch la ve (torch.cuda.is_available()), si no CPU. cpu | cuda fuerzan uno.
    demucs_device: str = os.getenv("DEMUCS_DEVICE", "auto")
    demucs_jobs: int = 0  # Un único pool secuencial de segmentos para evitar thrashing de caché L3
    # Según los núcleos físicos de la CPU (reglas en backend/cpu_threads.py); DEMUCS_TORCH_THREADS lo fija a mano
    demucs_torch_threads: int = _torch_threads
    demucs_torch_threads_reason: str = _torch_threads_reason


settings = Settings()
