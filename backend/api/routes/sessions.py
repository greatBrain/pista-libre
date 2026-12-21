"""Router para la gestión de sesiones de audio.

Responsabilidad:
- Recibir archivos de audio cargados por el usuario.
- Delegar la validación y el almacenamiento al StorageManager.
- Eliminar sesiones (carpeta en disco + registro en SQLite).
- Cancelar una separación en espera o en curso.
- Separar de nuevo una canción con otro perfil de calidad, como un proyecto nuevo.
- Servir la forma de onda de las 4 pistas para la sala de ensayo.
- Manejar códigos de estado HTTP semánticos (201, 202, 204, 400, 404, 409, 413, 503, 507).
- Responder los errores con un mensaje para el usuario y un código estable (ApiError, paso 09):
  el detalle técnico va al log, nunca a la respuesta.
"""
from typing import Optional

from fastapi import APIRouter, Depends, File, Query, Response, UploadFile, status

from backend.api.deps import get_audio_service, get_storage_manager
from backend.api.errors import ApiError
from backend.config import ProfileKey, settings
from backend.errors import ErrorCode, humanize_error
from backend.waveform import WaveformError, load_or_compute
from backend.audio_service import AudioProcessingError, AudioService, NothingToCancelError
from backend.progress import progress_registry
from backend.schemas import SessionResponse, SessionStatus
import logging

from backend.storage_manager import (
    StorageManager,
    FileSizeExceededError,
    FileValidationError,
    InsufficientStorageError,
    SessionNotFoundError,
    StorageError,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/sessions", tags=["Sesiones de Ensayo"])


@router.post(
    "/upload",
    response_model=SessionResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Cargar y validar un archivo de audio",
    responses={507: {"description": "El servidor no tiene espacio libre en disco"}},
)
def upload_audio_session(
    file: UploadFile = File(..., description="Pista de audio a separar (.mp3, .wav, .flac, .aac, .m4a, .ogg)"),
    storage: StorageManager = Depends(get_storage_manager),
) -> SessionResponse:
    """Valida el archivo de audio recibido, inicializa la sesión en disco y guarda el archivo.

    Orden: espacio libre → extensión y firma → guardar (con límite de tamaño) → análisis con ffprobe
    (legible, con audio, duración entre 0 y el máximo). Es síncrona (threadpool) porque escribe en
    disco y lanza ffprobe, que bloquean. Si el archivo se rechaza tras crear la sesión, la sesión se
    borra: un rechazo no deja carpetas ni registros huérfanos.
    """
    session = None
    try:
        storage.ensure_free_disk_space()
        storage.validate_audio_file(file)
        session = storage.create_session(file.filename or "audio_desconocido")
        storage.save_upload_file(session.session_id, file)
        storage.validate_saved_audio(session.session_id)
        return session
    except StorageError as exc:
        if session is not None:
            _discard_rejected_session(storage, session.session_id)
        raise _upload_http_error(exc) from exc


def _discard_rejected_session(storage: StorageManager, session_id: str) -> None:
    try:
        storage.delete_session(session_id)
    except StorageError:
        logger.exception("No se pudo borrar la sesión rechazada %s", session_id)


NOT_FOUND_MESSAGE = "Este proyecto ya no existe."


def _not_found() -> ApiError:
    return ApiError(status.HTTP_404_NOT_FOUND, "not_found", NOT_FOUND_MESSAGE)


def _upload_http_error(exc: StorageError) -> ApiError:
    """Los rechazos de validación ya traen un mensaje para el usuario; el resto se traduce."""
    if isinstance(exc, InsufficientStorageError):
        return ApiError(status.HTTP_507_INSUFFICIENT_STORAGE, exc.code, str(exc))
    if isinstance(exc, FileSizeExceededError):
        return ApiError(status.HTTP_413_CONTENT_TOO_LARGE, exc.code, str(exc))
    if isinstance(exc, FileValidationError):
        return ApiError(status.HTTP_400_BAD_REQUEST, exc.code, str(exc))
    logger.exception("No se pudo guardar la subida")
    code, message = humanize_error(exc)
    if code is ErrorCode.DISK_FULL:
        return ApiError(status.HTTP_507_INSUFFICIENT_STORAGE, code.value, message)
    return ApiError(
        status.HTTP_500_INTERNAL_SERVER_ERROR, "upload_failed", "No se pudo guardar la canción. Vuelve a intentarlo."
    )


@router.get(
    "/{session_id}",
    response_model=SessionResponse,
    summary="Obtener el estado actual de una sesión de audio",
)
async def get_session_status(
    session_id: str,
    storage: StorageManager = Depends(get_storage_manager),
) -> SessionResponse:
    """Retorna los metadatos y estado de una sesión; durante la separación incluye progress y phase.

    Es async y no bloquea: puede responder mientras POST /separate sigue en curso en el threadpool.
    """
    try:
        session = storage.get_session(session_id)
    except SessionNotFoundError:
        raise _not_found()

    # Solo con la separación en marcha: al terminar, la sesión pasa a READY/ERROR un instante antes
    # de que se borre su progreso en memoria, y ese resto no debe filtrarse en la respuesta
    if session.status not in (SessionStatus.QUEUED, SessionStatus.PROCESSING):
        return session
    current = progress_registry.get(session_id)
    if current is None:
        return session
    return session.model_copy(update={"progress": round(current.fraction, 4), "phase": current.phase})


@router.get(
    "/{session_id}/waveform",
    summary="Forma de onda de las 4 pistas (picos de amplitud) para la sala de ensayo",
)
def get_session_waveform(
    session_id: str,
    storage: StorageManager = Depends(get_storage_manager),
) -> dict:
    """Devuelve {"peaks": {"vocals": [...], ...}} con valores 0..1 sin normalizar.

    Se calcula la primera vez (FFmpeg) y queda guardada junto a las pistas. Es síncrona a propósito:
    FastAPI la ejecuta en el threadpool y no bloquea el bucle de eventos mientras decodifica.
    """
    try:
        storage.get_session(session_id)
    except SessionNotFoundError:
        raise _not_found()
    if not storage.has_complete_stems(session_id):
        raise ApiError(status.HTTP_409_CONFLICT, "stems_not_ready", "La sesión todavía no tiene sus 4 pistas")
    try:
        peaks = load_or_compute(
            storage.storage_dir / session_id / "stems", timeout=settings.waveform_timeout_seconds
        )
    except (WaveformError, OSError) as exc:
        logger.warning("Forma de onda no disponible para %s: %s", session_id, exc)
        raise ApiError(
            status.HTTP_503_SERVICE_UNAVAILABLE, "waveform_unavailable", "No se pudo calcular la forma de onda"
        )
    return {"peaks": peaks}


@router.delete(
    "/{session_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Eliminar una sesión (carpeta con audio y stems + registro en la base de datos)",
)
def delete_session(
    session_id: str,
    storage: StorageManager = Depends(get_storage_manager),
) -> Response:
    """Borra definitivamente una sesión del disco y de SQLite."""
    try:
        storage.delete_session(session_id)
    except SessionNotFoundError:
        raise _not_found()
    except StorageError:
        logger.exception("No se pudo eliminar la sesión %s", session_id)
        raise ApiError(
            status.HTTP_500_INTERNAL_SERVER_ERROR, "delete_failed", "No se pudo eliminar el proyecto. Inténtalo de nuevo."
        )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/{session_id}/separate",
    response_model=SessionResponse,
    status_code=status.HTTP_200_OK,
    summary="Pedir la separación del audio en pistas (stems); se procesa en segundo plano",
    responses={202: {"model": SessionResponse, "description": "Encolada: consultar GET /sessions/{id}"}},
)
def separate_session_audio(
    session_id: str,
    response: Response,
    profile: Optional[ProfileKey] = Query(
        None, description="Perfil de calidad: fast, balanced o max. Sin indicar, el que ya tiene la sesión"
    ),
    audio_service: AudioService = Depends(get_audio_service),
) -> SessionResponse:
    """Responde al instante.

    - 200: la sesión ya estaba separada, o es un duplicado de otra ya separada con el mismo perfil
      (se retorna esa). Una sesión ya separada conserva su perfil aunque se pida otro.
    - 202: la separación queda en la cola (o ya lo estaba); el progreso se consulta con GET.
    """
    try:
        session = audio_service.enqueue_separation(session_id, profile)
        if session.status in (SessionStatus.QUEUED, SessionStatus.PROCESSING):
            response.status_code = status.HTTP_202_ACCEPTED
        return session
    except SessionNotFoundError:
        raise _not_found()
    except (AudioProcessingError, StorageError) as error:
        logger.exception("No se pudo pedir la separación de %s", session_id)
        code, message = humanize_error(error)
        raise ApiError(status.HTTP_500_INTERNAL_SERVER_ERROR, code.value, message)


@router.post(
    "/{session_id}/reseparate",
    response_model=SessionResponse,
    status_code=status.HTTP_200_OK,
    summary="Separar de nuevo la canción de una sesión con otro perfil, como un proyecto nuevo",
    responses={
        202: {"model": SessionResponse, "description": "Encolada: consultar GET /sessions/{id} con el id devuelto"},
        507: {"description": "El servidor no tiene espacio libre en disco"},
    },
)
def reseparate_session_audio(
    session_id: str,
    response: Response,
    profile: ProfileKey = Query(..., description="Perfil de calidad de la nueva versión: fast, balanced o max"),
    audio_service: AudioService = Depends(get_audio_service),
) -> SessionResponse:
    """Copia el audio original en una sesión nueva y la separa con `profile`; la sesión de origen no cambia.

    - 200: esa versión ya existía (misma canción y mismo perfil): se retorna, y la copia se descarta.
    - 202: la nueva versión queda en la cola; el progreso se consulta con GET.
    """
    try:
        copy = audio_service.storage.copy_session(session_id)
        session = audio_service.enqueue_separation(copy.session_id, profile)
    except SessionNotFoundError:
        raise _not_found()
    except InsufficientStorageError as exc:
        raise ApiError(status.HTTP_507_INSUFFICIENT_STORAGE, exc.code, str(exc))
    except StorageError as error:
        logger.exception("No se pudo separar %s con el perfil %s", session_id, profile.value)
        code, message = humanize_error(error)
        raise ApiError(status.HTTP_500_INTERNAL_SERVER_ERROR, code.value, message)
    if session.status in (SessionStatus.QUEUED, SessionStatus.PROCESSING):
        response.status_code = status.HTTP_202_ACCEPTED
    return session


@router.post(
    "/{session_id}/cancel",
    response_model=SessionResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Cancelar la separación de una sesión (en espera o en curso)",
    responses={
        404: {"description": "La sesión no existe"},
        409: {"description": "La sesión no se está separando: no hay nada que cancelar"},
    },
)
def cancel_session_separation(
    session_id: str,
    audio_service: AudioService = Depends(get_audio_service),
) -> SessionResponse:
    """Pide cancelar la separación y responde al instante (202).

    Si esperaba en la cola, la sesión ya vuelve en "pending". Si estaba separándose, vuelve tal
    cual y pasará a "pending" en pocos segundos, cuando Demucs termine el segmento en curso: el
    cliente lo sabe consultando GET /sessions/{id}.
    """
    try:
        return audio_service.cancel_separation(session_id)
    except SessionNotFoundError:
        raise _not_found()
    except NothingToCancelError:
        raise ApiError(
            status.HTTP_409_CONFLICT, "nothing_to_cancel", "No hay ninguna separación en curso que cancelar."
        )
