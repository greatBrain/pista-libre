"""Configuración centralizada del backend de Pista Libre.
Gestiona rutas del sistema de archivos y parámetros del servidor de forma declarativa.
"""
import os
from pathlib import Path
from dotenv import load_dotenv
from pydantic import BaseModel

load_dotenv()

class Settings(BaseModel):
    app_name: str = "Pista Libre"
    app_version: str = "0.1.0"

    # Rutas absolutas del proyecto (resueltas respecto a este archivo)
    backend_dir: Path = Path(__file__).resolve().parent
    root_dir: Path = backend_dir.parent
    frontend_dir: Path = root_dir / "frontend"
    templates_dir: Path = frontend_dir / "templates"
    storage_dir: Path = backend_dir / "storage"  # PÚBLICA: se sirve en /storage (solo audio)
    data_dir: Path = backend_dir / "data"  # PRIVADA: nunca se monta como estático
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

    # Configuración del motor de separación (Real por defecto; configurable vía MOCK_DEMUCS=true)
    mock_demucs: bool = os.getenv("MOCK_DEMUCS", "false").lower() in {"1", "true", "yes"}
    demucs_model: str = os.getenv("DEMUCS_MODEL", "hdemucs_mmi")
    # auto: GPU NVIDIA si PyTorch la ve (torch.cuda.is_available()), si no CPU. cpu | cuda fuerzan uno.
    demucs_device: str = os.getenv("DEMUCS_DEVICE", "auto")
    demucs_segment: int = 24  # Ventana de 24s (minimiza particiones STFT manteniendo caché L3 en CPU)
    demucs_shifts: int = 0  # Sin time-shift aleatorio (0 vs 1 por defecto) para evitar pasadas extra en CPU
    demucs_overlap: float = 0.02  # Crossfade lineal de 0.48s (2% vs 25%) sin inferencia redundante
    demucs_jobs: int = 0  # Un único pool secuencial de segmentos para evitar thrashing de caché L3
    demucs_torch_threads: int = max(1, min(6, (os.cpu_count() or 4) - 2))  # 6 hilos OpenMP/OneDNN dedicados
    demucs_mp3_bitrate: int = 192  # Bitrate óptimo velocidad/calidad para pistas de ensayo
    demucs_mp3_preset: int = 7  # Codificación LAME rápida (2=más lento, 7=más veloz)


settings = Settings()

# Asegurar existencia del directorio de almacenamiento local
settings.storage_dir.mkdir(parents=True, exist_ok=True)
