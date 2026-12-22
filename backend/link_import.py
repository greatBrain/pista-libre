"""Sesiones creadas desde un enlace (paso 12): del enlace pegado a la cola de separación.

Flujo (todo en la cola de descargas, fuera de la petición HTTP):
  POST /from-url → enlace válido, disco libre, hueco en la cola → sesión DOWNLOADING → 202
  worker: consulta el sitio → ¿ya separada esa misma canción con ese perfil? (sin descargar) →
          descarga con límites → original.<ext> → hash + ffprobe (paso 08) → nombre = título →
          misma cola de separación que una subida (reutilización por hash incluida)

Estados de una descarga que no llega a separarse: cancelada → PENDING; fallida → ERROR con su código.
Esas sesiones no tienen audio, no aparecen en "Mis proyectos" y se borran al arrancar.

Si la canción ya estaba separada (mismo contenido del sitio o mismo audio), la sesión nueva se descarta y
se apunta una redirección: GET /sessions/{id} devuelve la existente, como hace POST /separate con un
duplicado, y el cliente abre esa.
"""
from __future__ import annotations

import logging
import shutil
import threading
from collections import OrderedDict
from typing import Any, Optional

from backend.audio_service import AudioService, SeparationCancelled
from backend.config import ProfileKey
from backend.errors import ErrorCode, MESSAGES, humanize_error
from backend.jobs import CancelOutcome, download_queue, separation_queue
from backend.link_download import (
    DOWNLOAD_SHARE,
    DownloadInterrupted,
    LinkDownloader,
    LinkRejected,
    check_link,
    clean_title,
    describe_link,
    link_download_available,
)
from backend.progress import Phase, progress_registry
from backend.schemas import SessionResponse, SessionStatus
from backend.storage_manager import SessionNotFoundError, StorageError, StorageManager

logger = logging.getLogger(__name__)

WORK_DIR_NAME = "download.tmp"  # dentro de la carpeta de la sesión; se borra siempre al terminar


class LinkDownloadUnavailable(Exception):
    """yt-dlp no está instalado."""


class AlreadySeparated(DownloadInterrupted):
    """El contenido del enlace ya está separado con el mismo perfil: no hace falta descargarlo."""

    def __init__(self, session_id: str) -> None:
        super().__init__(session_id)
        self.session_id = session_id


class SessionRedirects:
    """Sesión descartada por duplicada → sesión que la sustituye. En memoria y con tope: solo sirve
    para que el cliente que la estaba siguiendo encuentre el resultado."""

    def __init__(self, capacity: int = 200) -> None:
        self._lock = threading.Lock()
        self._targets: OrderedDict[str, str] = OrderedDict()
        self._capacity = capacity

    def add(self, old_id: str, new_id: str) -> None:
        with self._lock:
            self._targets[old_id] = new_id
            self._targets.move_to_end(old_id)
            while len(self._targets) > self._capacity:
                self._targets.popitem(last=False)

    def resolve(self, session_id: str) -> Optional[str]:
        with self._lock:
            return self._targets.get(session_id)


session_redirects = SessionRedirects()


class LinkImportService:
    def __init__(
        self, storage: StorageManager, audio_service: AudioService, downloader: Optional[LinkDownloader] = None
    ) -> None:
        self.storage = storage
        self.audio_service = audio_service
        self.downloader = downloader or LinkDownloader()

    # ------------------------------------------------------------------ petición
    def start(self, raw_url: str, profile: Optional[ProfileKey] = None) -> SessionResponse:
        """POST /from-url. Lanza LinkRejected, InsufficientStorageError, QueueFullError o
        LinkDownloadUnavailable; si no, la sesión queda en la cola de descargas (DOWNLOADING)."""
        url = check_link(raw_url)
        if not link_download_available():
            raise LinkDownloadUnavailable()
        self.storage.ensure_free_disk_space()
        # Nombre provisional (el sitio) hasta saber el título; la extensión se fija al descargar
        session = self.storage.create_session(describe_link(url), source_url=url)
        session_id = session.session_id
        if profile is not None:
            self.storage.repository.set_profile(session_id, profile)
        session = self.storage.update_session(session_id, status=SessionStatus.DOWNLOADING)
        progress_registry.set(session_id, 0.0, Phase.QUEUED)
        try:
            download_queue.submit(session_id, self.run_download)
        except Exception:
            # Cola llena (u otro fallo al encolar): no queda una sesión que nadie va a descargar
            progress_registry.clear(session_id)
            self.storage.delete_session(session_id)
            raise
        logger.info("Descarga de %s en cola (sesión %s)", describe_link(url), session_id)
        return session

    def cancel(self, session_id: str) -> Optional[SessionResponse]:
        """POST /cancel de una descarga. None si la sesión no se está descargando (que lo resuelva la
        cancelación de la separación)."""
        outcome = download_queue.cancel(session_id)
        if outcome is CancelOutcome.DISCARDED:
            progress_registry.clear(session_id)
            logger.info("Descarga de %s cancelada antes de empezar", session_id)
            return self.storage.update_session(session_id, status=SessionStatus.PENDING)
        if outcome is CancelOutcome.REQUESTED:
            logger.info("Cancelación pedida para la descarga en curso de %s", session_id)
            return self.storage.get_session(session_id)
        return None

    # ------------------------------------------------------------------ worker
    def run_download(self, session_id: str) -> None:
        """Tarea de la cola de descargas. Nunca lanza: el resultado queda en la sesión."""
        try:
            session = self.storage.get_session(session_id)
        except SessionNotFoundError:
            logger.info("La sesión %s se eliminó mientras esperaba su descarga; se omite", session_id)
            return
        if session.status != SessionStatus.DOWNLOADING or not session.source_url:
            return
        url = session.source_url
        session_dir = self.storage.storage_dir / session_id
        work_dir = session_dir / WORK_DIR_NAME
        shutil.rmtree(work_dir, ignore_errors=True)  # restos de un intento anterior (p. ej. tras un reinicio)
        self.storage.repository.increment_attempts(session_id)
        progress_registry.set(session_id, 0.0, Phase.RESOLVING)
        handed_over = False
        try:
            self.storage.ensure_free_disk_space()
            downloaded = self.downloader.fetch(
                url,
                work_dir,
                on_progress=lambda fraction, done, total: progress_registry.set(
                    session_id, DOWNLOAD_SHARE * fraction, Phase.FETCHING
                ),
                check_cancel=lambda: self._raise_if_cancelled(session_id),
                before_download=lambda info: self._before_download(session_id, session.profile, info),
            )
            self._raise_if_cancelled(session_id)
            extension = downloaded.path.suffix.lower()
            original = session_dir / f"original{extension}"
            downloaded.path.replace(original)
            self.storage.repository.set_source(session_id, downloaded.source_id, downloaded.title + extension)
            # El hash (SHA-256) lo calcula enqueue_separation al buscar duplicados, como en una subida.
            # Mismas reglas que una subida (ffprobe: legible, con audio, duración entre 0 y el máximo).
            # La duración ya se comprobó con lo que dice el sitio; esto cubre los que no la dicen
            self.storage.validate_saved_audio(session_id)

            # A la cola de separación: desde aquí, el mismo camino que una subida. Sin pasar por PENDING:
            # para el cliente, una sesión que vuelve a "pending" es una cancelada
            shutil.rmtree(work_dir, ignore_errors=True)
            progress_registry.clear(session_id)  # el avance de la separación empieza de cero (no retrocede)
            handed_over = True
            final = self.audio_service.enqueue_separation(session_id)
            if final.session_id != session_id:  # mismo audio ya separado: se reutiliza
                session_redirects.add(session_id, final.session_id)
            elif download_queue.is_cancel_requested(session_id):
                # Cancelada justo al terminar la descarga: se cancela la separación recién encolada
                self.audio_service.cancel_separation(session_id)
            logger.info("Descarga de %s completada (sesión %s)", describe_link(url), session_id)
        except AlreadySeparated as duplicate:
            logger.info("%s ya estaba separada en %s: no se descarga", session_id, duplicate.session_id)
            self.storage.update_session(duplicate.session_id, status=SessionStatus.READY)  # sube en la lista
            session_redirects.add(session_id, duplicate.session_id)
            self._discard(session_id)
        except SeparationCancelled:
            logger.info("Descarga de %s cancelada por el usuario", session_id)
            self._finish(session_id, SessionStatus.PENDING)
        except LinkRejected as rejected:
            logger.info(
                "Descarga de %s rechazada: %s (%s)%s", session_id, rejected.code.value, describe_link(url),
                f"; causa: {rejected.detail}" if rejected.detail else "",
            )
            self._finish(session_id, SessionStatus.ERROR, rejected.code.value, rejected.message)
        except Exception as exc:
            if handed_over:
                # Falló al encolar la separación (el audio ya está bien): error de separación, con su audio
                code, message = humanize_error(exc)
                logger.exception("No se pudo encolar la separación de %s", session_id)
                self._mark_error(session_id, code.value, message)
            elif isinstance(exc, StorageError):
                # Validación del audio (paso 08) o disco: su mensaje ya es para el usuario
                logger.info("El audio descargado de %s no es válido: %s", session_id, exc)
                self._finish(session_id, SessionStatus.ERROR, exc.code, str(exc))
            else:
                logger.exception("La descarga de %s falló", session_id)
                self._finish(
                    session_id, SessionStatus.ERROR, ErrorCode.DOWNLOAD_FAILED.value, MESSAGES[ErrorCode.DOWNLOAD_FAILED]
                )
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)

    def _before_download(self, session_id: str, profile: ProfileKey, info: dict[str, Any]) -> None:
        """Con la información del sitio y antes de descargar: si ese mismo contenido ya está separado con
        este perfil, no se descarga. Si no, el proyecto toma ya su título (la tarjeta lo muestra)."""
        source_id = f"{info.get('extractor_key') or info.get('extractor') or 'generic'}:{info.get('id')}"
        for donor_id in self.storage.repository.find_ready_by_source(source_id, profile, session_id):
            if self.storage.has_complete_stems(donor_id):
                raise AlreadySeparated(donor_id)
        title = clean_title(info.get("title"), fallback=self.storage.get_session(session_id).original_filename)
        self.storage.repository.set_source(session_id, source_id, f"{title}.{info.get('ext') or 'audio'}")

    @staticmethod
    def _raise_if_cancelled(session_id: str) -> None:
        if download_queue.is_cancel_requested(session_id):
            raise SeparationCancelled()

    def _finish(self, session_id: str, status: SessionStatus, code: Optional[str] = None, message: Optional[str] = None) -> None:
        """Deja la sesión fallida o cancelada sin restos de audio; el estado lo leerá el cliente. Primero se
        limpia y después se publica el estado: quien lo vea no encuentra archivos a medias."""
        progress_registry.clear(session_id)
        session_dir = self.storage.storage_dir / session_id
        shutil.rmtree(session_dir / WORK_DIR_NAME, ignore_errors=True)
        for leftover in session_dir.glob("original.*"):
            leftover.unlink(missing_ok=True)
        if status is SessionStatus.ERROR:
            self._mark_error(session_id, code or ErrorCode.DOWNLOAD_FAILED.value, message or MESSAGES[ErrorCode.DOWNLOAD_FAILED])
            return
        try:
            self.storage.update_session(session_id, status=status)
        except SessionNotFoundError:
            pass  # el usuario la borró mientras se descargaba

    def _mark_error(self, session_id: str, code: str, message: str) -> None:
        try:
            self.storage.update_session(session_id, status=SessionStatus.ERROR, error_message=message, error_code=code)
        except SessionNotFoundError:
            pass

    def _discard(self, session_id: str) -> None:
        progress_registry.clear(session_id)
        try:
            self.storage.delete_session(session_id)
        except StorageError:
            logger.warning("No se pudo descartar la sesión duplicada %s", session_id, exc_info=True)

    # ------------------------------------------------------------------ arranque
    MAX_START_ATTEMPTS = 2

    def recover(self) -> None:
        """Al arrancar: retoma las descargas cortadas por un reinicio y borra las sesiones de enlace canceladas
        o fallidas (PENDING/ERROR), tengan audio o no: ya mostraron su resultado, no aparecen en "Mis
        proyectos" y no se reutilizan (reintentar un enlace lo pide de nuevo, y lo ya separado no se repite)."""
        repository = self.storage.repository
        for session in repository.list_by_status(SessionStatus.DOWNLOADING, oldest_first=True):
            session_id = session.session_id
            try:
                if repository.get_attempts(session_id) >= self.MAX_START_ATTEMPTS or not session.source_url:
                    self.storage.update_session(
                        session_id, status=SessionStatus.ERROR,
                        error_message=MESSAGES[ErrorCode.INTERRUPTED], error_code=ErrorCode.INTERRUPTED.value,
                    )
                    continue
                progress_registry.set(session_id, 0.0, Phase.QUEUED)
                download_queue.submit(session_id, self.run_download)
            except SessionNotFoundError:
                continue
            except Exception:
                logger.exception("No se pudo retomar la descarga de %s", session_id)
        for status in (SessionStatus.PENDING, SessionStatus.ERROR):
            for session in repository.list_by_status(status):
                if session.source_url and not separation_queue.is_pending(session.session_id):
                    self._discard(session.session_id)
