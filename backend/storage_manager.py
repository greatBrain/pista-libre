"""Gestor de almacenamiento de sesiones y validación de archivos para Pista Libre.

Responsabilidad:
- Validar archivos de audio cargados por el usuario (nombres, extensiones, tamaño real y magic bytes)
  y, ya guardados, analizarlos con ffprobe (¿es audio legible?, ¿cuánto dura?).
- Gestionar los archivos físicos en disco (streaming anti-OOM de 64 KB y cálculo de hash SHA-256 al vuelo).
- Delegar la persistencia de metadatos y estados al repositorio desacoplado en SQLite (SessionRepository).
- Auto-reconciliar el estado cuando el usuario elimina carpetas manualmente en /storage (Self-Healing).
"""
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from fastapi import UploadFile

from backend.config import settings
from backend.errors import MESSAGES, ErrorCode
from backend.repository import SessionRepository
from backend.schemas import SessionResponse, SessionStatus, StemsInfo

logger = logging.getLogger(__name__)

# Los IDs de sesión son siempre UUID v4 generados por create_session (forma canónica en minúsculas)
_SESSION_ID_PATTERN = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_DB_FILENAME = "pista_libre.db"
_SQLITE_SIDECAR_SUFFIXES = ("", "-journal", "-wal", "-shm")


def _resolve_default_db_path() -> Path:
    """Ruta de la base de datos de la app, fuera de la carpeta pública /storage.

    Migración única: versiones anteriores guardaban la base dentro de storage_dir,
    que se sirve como estático (GET /storage/pista_libre.db la descargaba completa).
    Si existe esa base antigua y aún no la nueva, se mueve a data_dir.
    """
    target = settings.db_path
    legacy = settings.storage_dir / _DB_FILENAME
    if not legacy.is_file():
        return target
    if target.exists():
        logger.warning(
            "Existen dos bases de datos: se usa %s y se ignora la antigua %s, "
            "que sigue siendo pública. Revísala y elimínala manualmente.",
            target, legacy,
        )
        return target

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        for suffix in _SQLITE_SIDECAR_SUFFIXES:
            src = legacy.with_name(legacy.name + suffix)
            if src.is_file():
                os.replace(src, target.with_name(target.name + suffix))
        logger.info("Base de datos movida de %s a %s (fuera de la carpeta pública).", legacy, target)
        return target
    except OSError as exc:
        # No perder los datos: se sigue usando la base antigua y se reintenta en el próximo arranque
        logger.warning("No se pudo mover la base de datos a %s (%s); se usa %s.", target, exc, legacy)
        return legacy


# ============================================================================
# Excepciones de Dominio (Desacopladas de HTTP)
# ============================================================================

class StorageError(Exception):
    """Excepción base para errores del gestor de almacenamiento.

    `code` es el código estable que la API devuelve junto al mensaje (paso 09); cada subclase
    tiene el suyo y una instancia puede concretarlo (p. ej. FileValidationError "too_long").
    """
    code: str = "storage_error"

    def __init__(self, message: str = "", *, code: Optional[str] = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code


class SessionNotFoundError(StorageError):
    """Lanzada cuando un identificador de sesión no existe en la base de datos o en disco."""
    code = "not_found"


class FileValidationError(StorageError):
    """Lanzada cuando el archivo no cumple los requisitos de formato o integridad."""
    code = "invalid_file"


class FileSizeExceededError(StorageError):
    """Lanzada cuando el tamaño del archivo supera la cuota máxima permitida."""
    code = "too_large"


class InsufficientStorageError(StorageError):
    """Lanzada cuando el disco del servidor no tiene espacio libre suficiente para otra subida."""
    code = ErrorCode.DISK_FULL.value


@dataclass(frozen=True)
class AudioProbe:
    """Lo que ffprobe dice de un archivo: si tiene pista de audio y su duración (None si no la sabe)."""

    has_audio: bool
    duration_seconds: Optional[float]


@dataclass(frozen=True)
class StorageUsage:
    """Espacio de la app en disco, para el pie de "Mis proyectos"."""

    projects_bytes: int  # lo que ocupa la carpeta de almacenamiento (audio, pistas y lo que haya)
    free_bytes: int
    total_bytes: int

    @property
    def can_upload(self) -> bool:
        """Mismo umbral que ensure_free_disk_space: por debajo, la subida se rechaza con 507."""
        return self.free_bytes >= settings.min_free_disk_bytes


def ffprobe_available() -> bool:
    """True si ffprobe (parte de FFmpeg) está en el PATH."""
    return shutil.which("ffprobe") is not None


def _parse_seconds(raw: object) -> Optional[float]:
    """Segundos de un campo de ffprobe ("123.45"), o None si falta o es "N/A"."""
    try:
        return float(raw) if raw not in (None, "N/A") else None
    except (TypeError, ValueError):
        return None


def format_minutes(seconds: float) -> str:
    minutes, secs = divmod(int(round(seconds)), 60)
    return f"{minutes}:{secs:02d}"


# ============================================================================
# Gestor de Almacenamiento Físico y Orquestador de Repositorio SQLite
# ============================================================================

class StorageManager:
    """Administra las carpetas de audio en disco y coordina sus metadatos con SQLite."""

    EXPECTED_STEMS: tuple[str, ...] = ("vocals.mp3", "drums.mp3", "bass.mp3", "other.mp3")

    # Firmas binarias estándar (Magic Bytes) para verificación profunda
    AUDIO_SIGNATURES: dict[str, list[bytes]] = {
        ".mp3": [b"ID3", b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"],
        ".wav": [b"RIFF"],  # Más validación de subtipo WAVE en offset 8
        ".flac": [b"fLaC"],
        ".ogg": [b"OggS"],
        ".m4a": [b"ftyp"],  # En offset 4
        ".aac": [b"\xff\xf1", b"\xff\xf9", b"ID3"],
    }

    def __init__(
        self,
        storage_dir: Optional[Path] = None,
        db_path: Optional[Path] = None,
    ) -> None:
        self.storage_dir: Path = storage_dir or settings.storage_dir
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        if db_path is not None:
            resolved_db_path = db_path
        elif storage_dir is None:
            # Configuración de la app: la base vive en data_dir, nunca en la carpeta pública
            resolved_db_path = _resolve_default_db_path()
        else:
            # storage_dir personalizado (tests/herramientas): base aislada junto a ese directorio,
            # que la app no sirve como estático
            resolved_db_path = self.storage_dir / _DB_FILENAME
        self.repository = SessionRepository(db_path=resolved_db_path)
        self._index_existing_disk_sessions()

    def _ensure_storage_dir(self) -> None:
        """Garantiza que el directorio raíz exista incluso si fue borrado manualmente en caliente."""
        self.storage_dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _compute_file_sha256(file_path: Path) -> str:
        """Calcula el hash SHA-256 de un archivo en disco leyendo por bloques de 64 KB."""
        hasher = hashlib.sha256()
        with open(file_path, "rb") as f:
            while chunk := f.read(settings.chunk_read_size_bytes):
                hasher.update(chunk)
        return hasher.hexdigest()

    def _find_original_audio(self, session_dir: Path) -> Optional[Path]:
        """Localiza el archivo original.<ext> dentro del directorio de una sesión (subido o descargado)."""
        for ext in sorted(settings.original_audio_extensions):
            candidate = session_dir / f"original{ext}"
            if candidate.is_file():
                return candidate
        return None

    def find_original_audio(self, session_id: str) -> Optional[Path]:
        """Ruta del audio original de una sesión con su extensión real (.mp3, .wav, .flac...), o None."""
        return self._find_original_audio(self.storage_dir / session_id)

    def _stems_dir_is_complete(self, stems_dir: Path) -> bool:
        """True si stems_dir contiene los 4 stems y ninguno está vacío (0 bytes)."""
        try:
            return stems_dir.is_dir() and all(
                (stems_dir / s).is_file() and (stems_dir / s).stat().st_size > 0
                for s in self.EXPECTED_STEMS
            )
        except OSError:
            return False

    def has_complete_stems(self, session_id: str) -> bool:
        """Indica si la carpeta de la sesión contiene físicamente los 4 stems, todos con contenido."""
        return self._stems_dir_is_complete(self.storage_dir / session_id / "stems")

    def _index_existing_disk_sessions(self) -> None:
        """Reconcilia e indexa carpetas preexistentes en /storage que tengan stems completos pero no hash en SQLite."""
        try:
            entries = list(self.storage_dir.iterdir())
        except OSError:
            return

        for entry in entries:
            if not entry.is_dir():
                continue
            session_id = entry.name
            stems_dir = entry / "stems"
            original_file = self._find_original_audio(entry)
            if original_file is None or not self._stems_dir_is_complete(stems_dir):
                continue

            try:
                existing = self.repository.get(session_id)
                existing_hash = self.repository.get_file_hash(session_id)
                if existing is not None and existing_hash:
                    continue

                file_hash = self._compute_file_sha256(original_file)
                stems_info = StemsInfo.for_session(session_id)
                if existing is None:
                    self.repository.create(
                        SessionResponse(
                            session_id=session_id,
                            original_filename=original_file.name,
                            status=SessionStatus.READY,
                            stems=stems_info,
                        ),
                        file_hash=file_hash,
                    )
                else:
                    self.repository.set_file_hash(session_id, file_hash)
                    if existing.status != SessionStatus.READY:
                        self.repository.update(
                            session_id=session_id,
                            status=SessionStatus.READY,
                            stems=stems_info,
                        )
            except Exception:
                continue

    INTERRUPTED_MESSAGE = MESSAGES[ErrorCode.INTERRUPTED]
    # Arranques de una separación sin llegar a terminarla antes de rendirse: protege contra una
    # canción que tumba el proceso (p. ej. por falta de memoria) y lo haría en cada reinicio
    MAX_START_ATTEMPTS = 2
    _ORPHAN_STEM_DIRS: tuple[str, ...] = ("stems.tmp", "stems.old")

    def recover_interrupted_sessions(self) -> list[str]:
        """Recuperación al arrancar el servidor, tras una caída o un reinicio.

        1. Las sesiones que quedaron en PROCESSING o QUEUED vuelven a QUEUED para reencolarse.
           Si una ya se empezó MAX_START_ATTEMPTS veces sin terminar, pasa a ERROR.
        2. Se barren las carpetas stems.tmp/ y stems.old/ que deja una separación cortada a
           medias (escritura atómica del paso 02); stems/ nunca se toca.

        Debe llamarse solo al arrancar, antes de aceptar peticiones. Retorna los IDs a reencolar en
        orden de llegada: primero la que estaba en curso y después las que esperaban en la cola.
        """
        interrupted = (
            self.repository.list_by_status(SessionStatus.PROCESSING, oldest_first=True)
            + self.repository.list_by_status(SessionStatus.QUEUED, oldest_first=True)
        )
        to_requeue: list[str] = []
        for session in interrupted:
            session_id = session.session_id
            try:
                if self.repository.get_attempts(session_id) >= self.MAX_START_ATTEMPTS:
                    self.update_session(
                        session_id, status=SessionStatus.ERROR, error_message=self.INTERRUPTED_MESSAGE,
                        error_code=ErrorCode.INTERRUPTED.value,
                    )
                    logger.warning("La sesión %s se interrumpió %d veces: pasa a error.",
                                   session_id, self.MAX_START_ATTEMPTS)
                else:
                    self.update_session(session_id, status=SessionStatus.QUEUED)
                    to_requeue.append(session_id)
            except SessionNotFoundError:
                # Su carpeta ya no existe: get_session acaba de purgar el registro (Self-Healing)
                continue

        try:
            session_dirs = [entry for entry in self.storage_dir.iterdir() if entry.is_dir()]
        except OSError:
            session_dirs = []
        for session_dir in session_dirs:
            for name in self._ORPHAN_STEM_DIRS:
                orphan = session_dir / name
                if orphan.is_dir():
                    shutil.rmtree(orphan, ignore_errors=True)

        if to_requeue:
            logger.info("%d separación(es) interrumpida(s) vuelven a la cola.", len(to_requeue))
        return to_requeue

    def validate_audio_file(self, upload_file: UploadFile) -> str:
        """Valida nombre, extensión normalizada y firma binaria del archivo.
        Retorna la extensión validada en minúsculas (ej: '.mp3').
        Lanza FileValidationError si no cumple con las reglas de integridad.
        """
        if not upload_file.filename or not upload_file.filename.strip():
            raise FileValidationError("El archivo proporcionado no tiene un nombre válido.")

        safe_filename = Path(upload_file.filename).name
        ext = Path(safe_filename).suffix.lower()

        if ext not in settings.allowed_audio_extensions:
            raise FileValidationError(
                f"Formato '{ext}' no soportado. Formatos admitidos: {', '.join(sorted(settings.allowed_audio_extensions))}.",
                code="unsupported_format",
            )
        try:
            header = upload_file.file.read(32)
            upload_file.file.seek(0)
        except Exception as exc:
            # El detalle (la excepción) al log; al usuario, qué hacer
            logger.warning("No se pudo leer la cabecera de %s: %s", safe_filename, exc)
            raise FileValidationError(MESSAGES[ErrorCode.UNREADABLE_AUDIO], code=ErrorCode.UNREADABLE_AUDIO.value) from exc

        if not header:
            raise FileValidationError("El archivo de audio está vacío.", code=ErrorCode.UNREADABLE_AUDIO.value)

        if not self._check_magic_bytes(ext, header):
            raise FileValidationError(
                f"El contenido del archivo no corresponde a un archivo {ext.upper()} válido.", code=ErrorCode.UNREADABLE_AUDIO.value
            )

        return ext

    def ensure_free_disk_space(self) -> None:
        """Rechaza la subida si quedan menos de settings.min_free_disk_bytes libres en el disco de storage."""
        self._ensure_storage_dir()
        free = shutil.disk_usage(self.storage_dir).free
        if free < settings.min_free_disk_bytes:
            logger.warning("Subida rechazada: solo quedan %d MB libres en %s", free // (1024 * 1024), self.storage_dir)
            raise InsufficientStorageError(MESSAGES[ErrorCode.DISK_FULL])

    def storage_usage(self) -> Optional[StorageUsage]:
        """Lo que ocupan los proyectos y el espacio del disco. None si no se puede leer: es informativo y
        no debe romper la página."""
        try:
            self._ensure_storage_dir()
            disk = shutil.disk_usage(self.storage_dir)
            used = 0
            for folder, _, files in os.walk(self.storage_dir):
                for name in files:
                    try:
                        used += os.path.getsize(os.path.join(folder, name))
                    except OSError:
                        pass  # borrado mientras se recorría
        except OSError:
            logger.warning("No se pudo medir el almacenamiento en %s", self.storage_dir, exc_info=True)
            return None
        return StorageUsage(projects_bytes=used, free_bytes=disk.free, total_bytes=disk.total)

    def probe_audio(self, path: Path) -> AudioProbe:
        """Analiza el archivo con ffprobe. Lanza FileValidationError si no se puede leer como audio."""
        command = [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration:stream=codec_type,duration",
            "-of", "json", str(path),
        ]
        try:
            result = subprocess.run(
                command, capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=settings.ffprobe_timeout_seconds, check=False,
            )
        except subprocess.TimeoutExpired as exc:
            logger.warning("ffprobe no terminó a tiempo con %s", path.name)
            raise FileValidationError(MESSAGES[ErrorCode.UNREADABLE_AUDIO], code=ErrorCode.UNREADABLE_AUDIO.value) from exc
        if result.returncode != 0:
            logger.info("ffprobe rechazó %s: %s", path.name, result.stderr.strip()[:300])
            raise FileValidationError(MESSAGES[ErrorCode.UNREADABLE_AUDIO], code=ErrorCode.UNREADABLE_AUDIO.value)
        try:
            data = json.loads(result.stdout or "{}")
        except json.JSONDecodeError as exc:
            raise FileValidationError(MESSAGES[ErrorCode.UNREADABLE_AUDIO], code=ErrorCode.UNREADABLE_AUDIO.value) from exc

        audio_streams = [s for s in data.get("streams", []) if s.get("codec_type") == "audio"]
        # La del contenedor; si no la hay, la mayor de las pistas de audio
        format_duration = _parse_seconds(data.get("format", {}).get("duration"))
        stream_durations = [d for d in (_parse_seconds(s.get("duration")) for s in audio_streams) if d is not None]
        duration = format_duration if format_duration is not None else max(stream_durations, default=None)
        return AudioProbe(has_audio=bool(audio_streams), duration_seconds=duration)

    def validate_saved_audio(self, session_id: str) -> Optional[AudioProbe]:
        """Comprueba con ffprobe que el original guardado es audio que Demucs podrá procesar.

        Rechaza (FileValidationError) si no se puede leer, si no tiene pista de audio, si no se sabe
        cuánto dura, si dura 0 s o si supera settings.max_duration_seconds. Sin ffprobe instalado la comprobación se omite (se
        registra) para no romper instalaciones sin FFmpeg; retorna None en ese caso.
        """
        path = self.find_original_audio(session_id)
        if path is None:
            raise SessionNotFoundError(f"La sesión '{session_id}' no tiene archivo original.")
        if not ffprobe_available():
            logger.warning("ffprobe no está instalado: se omite la validación del audio de %s", session_id)
            return None

        probe = self.probe_audio(path)
        if not probe.has_audio:
            raise FileValidationError("El archivo no contiene ninguna pista de audio.", code=ErrorCode.UNREADABLE_AUDIO.value)
        if probe.duration_seconds is None:
            # Sin duración no se puede aplicar el límite (que protege la CPU), así que no se acepta.
            # Es lo que ffprobe devuelve, por ejemplo, para un WAV sin muestras
            raise FileValidationError(
                "No se pudo determinar la duración del audio; el archivo podría estar vacío.", code=ErrorCode.UNREADABLE_AUDIO.value
            )
        if probe.duration_seconds <= 0:
            raise FileValidationError("El archivo de audio está vacío (dura 0 segundos).", code=ErrorCode.UNREADABLE_AUDIO.value)
        if probe.duration_seconds > settings.max_duration_seconds:
            raise FileValidationError(
                f"La canción dura {format_minutes(probe.duration_seconds)} min y el máximo es de "
                f"{format_minutes(settings.max_duration_seconds)} min.",
                code="too_long",
            )
        return probe

    def _check_magic_bytes(self, ext: str, header: bytes) -> bool:
        """Comprueba si los primeros bytes coinciden con la cabecera esperada."""
        if ext == ".wav":
            return header.startswith(b"RIFF") and len(header) >= 12 and header[8:12] == b"WAVE"

        if ext in {".m4a"}:
            return len(header) >= 8 and header[4:8] == b"ftyp"

        signatures = self.AUDIO_SIGNATURES.get(ext, [])
        return any(header.startswith(sig) for sig in signatures)

    def create_session(self, original_filename: str, source_url: Optional[str] = None) -> SessionResponse:
        """Crea un directorio de sesión aislado con un UUID v4 y registra la sesión en SQLite.
        source_url: el enlace, si la canción se va a descargar (paso 12)."""
        self._ensure_storage_dir()
        safe_name = Path(original_filename).name
        session_id = str(uuid.uuid4())
        session_dir = self.storage_dir / session_id
        session_dir.mkdir(parents=True, exist_ok=True)

        session = SessionResponse(
            session_id=session_id,
            original_filename=safe_name,
            status=SessionStatus.PENDING,
            stems=StemsInfo(),
            profile=settings.default_profile,
            source_url=source_url,
        )

        return self.repository.create(session)

    def copy_session(self, session_id: str) -> SessionResponse:
        """Sesión nueva (PENDING) con una copia del audio original de otra, para separarla con otro perfil.

        Cada sesión es dueña de su carpeta: borrar una versión no puede dejar a la otra sin original.
        El audio ya se validó al subirlo; su hash (el mismo) se calcula al encolarla, en
        reuse_existing_session. Si la copia falla, la sesión nueva se borra.
        """
        source = self.get_session(session_id)
        original = self.find_original_audio(session_id)
        if original is None:
            raise StorageError(f"La sesión {session_id} no tiene su audio original en disco")
        self.ensure_free_disk_space()
        copy = self.create_session(source.original_filename)
        try:
            shutil.copyfile(original, self.storage_dir / copy.session_id / original.name)
        except OSError as exc:
            self.delete_session(copy.session_id)
            raise StorageError(f"No se pudo copiar el audio original: {exc}") from exc
        return copy

    def save_upload_file(self, session_id: str, upload_file: UploadFile) -> Path:
        """Escribe el archivo en disco por bloques (streaming) y calcula su SHA-256 al vuelo.

        Protecciones:
        - Si el archivo supera settings.max_upload_size_bytes, cancela la escritura,
          elimina el archivo parcial de disco y lanza FileSizeExceededError.
        """
        self._ensure_storage_dir()
        session_dir = self.storage_dir / session_id
        if not session_dir.is_dir():
            raise SessionNotFoundError(f"La sesión '{session_id}' no existe.")

        safe_filename = Path(upload_file.filename).name
        ext = Path(safe_filename).suffix.lower()
        destination_path = session_dir / f"original{ext}"

        total_bytes = 0
        chunk_size = settings.chunk_read_size_bytes
        hasher = hashlib.sha256()

        try:
            with open(destination_path, "wb") as buffer:
                while True:
                    chunk = upload_file.file.read(chunk_size)
                    if not chunk:
                        break
                    total_bytes += len(chunk)
                    if total_bytes > settings.max_upload_size_bytes:
                        buffer.close()
                        if destination_path.exists():
                            destination_path.unlink()
                        max_mb = settings.max_upload_size_bytes // (1024 * 1024)
                        raise FileSizeExceededError(
                            f"El archivo excede el tamaño máximo permitido de {max_mb}MB."
                        )
                    hasher.update(chunk)
                    buffer.write(chunk)
        except Exception:
            if destination_path.exists():
                destination_path.unlink()
            raise

        self.repository.set_file_hash(session_id, hasher.hexdigest())
        return destination_path

    def get_session(self, session_id: str) -> SessionResponse:
        """Recupera la sesión desde SQLite verificando que su carpeta física no haya sido eliminada."""
        self._ensure_storage_dir()
        session = self.repository.get(session_id)
        if session is None:
            raise SessionNotFoundError(f"Sesión no encontrada: {session_id}")

        session_dir = self.storage_dir / session_id
        try:
            exists_on_disk = session_dir.is_dir()
        except OSError:
            exists_on_disk = False

        if not exists_on_disk:
            # Auto-limpieza (Self-Healing): si el usuario borró la carpeta en /storage, purgamos SQLite
            self.repository.delete(session_id)
            raise SessionNotFoundError(f"Sesión no encontrada en disco: {session_id}")

        return session

    def update_session(
        self,
        session_id: str,
        status: SessionStatus,
        stems: Optional[StemsInfo] = None,
        error_message: Optional[str] = None,
        duration_seconds: Optional[float] = None,
        error_code: Optional[str] = None,
        separation_seconds: Optional[float] = None,
    ) -> SessionResponse:
        """Actualiza el estado de la sesión en SQLite de forma atómica (el error, solo en ERROR)."""
        self.get_session(session_id)
        updated = self.repository.update(
            session_id=session_id,
            status=status,
            stems=stems,
            error_message=error_message,
            duration_seconds=duration_seconds,
            error_code=error_code,
            separation_seconds=separation_seconds,
        )
        if updated is None:
            raise SessionNotFoundError(f"Sesión no encontrada: {session_id}")
        return updated

    def delete_session(self, session_id: str) -> None:
        """Elimina una sesión por completo: su carpeta en disco y su registro en SQLite.

        Seguridad: solo acepta IDs con forma de UUID y que existan en la base de datos,
        de modo que nunca se borra una ruta arbitraria fuera de storage_dir.
        Orden: primero el disco y luego SQLite. Si el borrado físico falla (p. ej. un archivo
        bloqueado en Windows), el registro se conserva y la sesión sigue siendo coherente.
        """
        if not _SESSION_ID_PATTERN.fullmatch(session_id or ""):
            raise SessionNotFoundError(f"Sesión no encontrada: {session_id}")
        if self.repository.get(session_id) is None:
            raise SessionNotFoundError(f"Sesión no encontrada: {session_id}")

        session_dir = self.storage_dir / session_id
        if session_dir.resolve().parent != self.storage_dir.resolve():
            raise SessionNotFoundError(f"Sesión no encontrada: {session_id}")

        if session_dir.exists():
            try:
                shutil.rmtree(session_dir)
            except OSError as exc:
                raise StorageError(f"No se pudo eliminar la carpeta de la sesión: {exc}") from exc
        self.repository.delete(session_id)

    def reuse_existing_session(self, session_id: str) -> Optional[SessionResponse]:
        """Deduplicación por SHA-256 y perfil: si otra sesión READY ya separó exactamente el mismo audio
        con el mismo perfil de calidad, se devuelve ESA sesión y se descarta la recién subida (carpeta y registro).

        Así no se re-ejecuta Demucs, no se duplican ~30 MB de stems en disco y la canción
        aparece una sola vez en "Mis proyectos". La sesión reutilizada se marca como la más
        reciente para que suba al principio de la lista.

        Con otro perfil no hay reutilización: la canción se separa de nuevo y las dos versiones conviven.
        Retorna None si no hay ninguna sesión equivalente con sus 4 stems en disco.
        """
        self._index_existing_disk_sessions()
        file_hash = self.repository.get_file_hash(session_id)
        if not file_hash:
            original_file = self._find_original_audio(self.storage_dir / session_id)
            if original_file is not None:
                file_hash = self._compute_file_sha256(original_file)
                self.repository.set_file_hash(session_id, file_hash)
        if not file_hash:
            return None

        candidate_ids = self.repository.find_ready_by_hash(
            file_hash=file_hash,
            profile=self.get_session(session_id).profile,
            exclude_session_id=session_id,
        )
        if not candidate_ids:
            return None

        for donor_id in candidate_ids:
            try:
                if not (self.storage_dir / donor_id).is_dir():
                    self.repository.delete(donor_id)
                    continue
            except OSError:
                continue
            if not self.has_complete_stems(donor_id):
                continue

            # Actualizar la existente (updated_at) la coloca primera en "Mis proyectos"
            donor = self.update_session(donor_id, status=SessionStatus.READY)
            try:
                self.delete_session(session_id)
            except StorageError as exc:
                # El duplicado queda en estado PENDING: nunca se lista ni se reutiliza
                logger.warning("No se pudo descartar la sesión duplicada %s: %s", session_id, exc)
            return donor

        return None

    def list_ready_sessions(self, limit: int = 100) -> list[SessionResponse]:
        """Retorna las sesiones personalizadas READY verificando su integridad en disco.
        El límite es solo una salvaguarda: en una app local hay pocas decenas de proyectos y
        "Mis proyectos" debe mostrarlos todos (antes, con 10, el 11.º desaparecía sin aviso).
        Si el usuario borró manualmente carpetas en /storage, reconcilia SQLite sin lanzar errores 500.
        """
        try:
            self._ensure_storage_dir()
            candidates = self.repository.list_by_status(SessionStatus.READY)
        except Exception:
            return []

        valid_sessions: list[SessionResponse] = []
        for session in candidates:
            if not self.has_complete_stems(session.session_id):
                try:
                    self.repository.delete(session.session_id)
                except Exception:
                    pass
                continue

            valid_sessions.append(session)
            if len(valid_sessions) >= limit:
                break

        return valid_sessions
