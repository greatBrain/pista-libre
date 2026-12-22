"""Esquemas de datos Pydantic para Pista Libre.
Define los contratos de entrada y salida entre el backend y el frontend.
"""
from enum import Enum
from typing import Optional
from pydantic import BaseModel, Field

from backend.config import ProfileKey
from backend.progress import Phase


class HealthResponse(BaseModel):
    status: str = Field(..., examples=["ok"])
    app_name: str = Field(..., examples=["Pista Libre API"])
    version: str = Field(..., examples=["0.1.0"])
    # False mientras el modelo de Demucs se precarga al arrancar; en modo simulado siempre True
    model_ready: bool = Field(..., examples=[True])
    # Sin ffprobe (FFmpeg) las subidas no se analizan: se aceptan solo por extensión y firma
    ffmpeg_available: bool = Field(..., examples=[True])
    # yt-dlp instalado: sin él, la pestaña "Desde enlace" se muestra desactivada
    link_download_available: bool = Field(..., examples=[True])


class SessionStatus(str, Enum):
    PENDING = "pending"
    DOWNLOADING = "downloading"  # descargando el audio de un enlace (paso 12), antes de la cola de separación
    QUEUED = "queued"  # en la cola de separación, esperando su turno
    PROCESSING = "processing"
    READY = "ready"
    ERROR = "error"


class StemsInfo(BaseModel):
    drums: Optional[str] = None
    bass: Optional[str] = None
    vocals: Optional[str] = None
    other: Optional[str] = None

    @classmethod
    def for_session(cls, session_id: str) -> "StemsInfo":
        """Rutas públicas estándar de los 4 stems separados de una sesión."""
        return cls(
            vocals=f"/storage/{session_id}/stems/vocals.mp3",
            drums=f"/storage/{session_id}/stems/drums.mp3",
            bass=f"/storage/{session_id}/stems/bass.mp3",
            other=f"/storage/{session_id}/stems/other.mp3",
        )


class SessionResponse(BaseModel):
    session_id: str
    original_filename: str
    status: SessionStatus = SessionStatus.PENDING
    stems: StemsInfo = Field(default_factory=StemsInfo)
    # Solo en estado "error": mensaje para el usuario y su código estable (ver backend/errors.py)
    error_message: Optional[str] = None
    error_code: Optional[str] = Field(default=None, examples=["unreadable_audio"])
    duration_seconds: Optional[float] = None
    # Perfil de calidad con el que se separó (o se separará); las sesiones anteriores al paso 11, fast
    profile: ProfileKey = ProfileKey.FAST
    # Enlace del que se descargó la canción (paso 12); None si se subió un archivo
    source_url: Optional[str] = None
    # Solo mientras la separación está en curso (GET /api/sessions/{id}); no se persisten
    progress: Optional[float] = Field(default=None, ge=0.0, le=1.0, examples=[0.42])
    phase: Optional[Phase] = None

