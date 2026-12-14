"""Router para la gestión de sesiones de audio.

Responsabilidad:
- Recibir archivos de audio cargados por el usuario.
- Delegar la validación y el almacenamiento al StorageManager.
- Eliminar sesiones (carpeta en disco + registro en SQLite).
- Manejar códigos de estado HTTP semánticos (201, 204, 400, 413, 404).
"""
from fastapi import APIRouter, Depends, File, HTTPException, Response, UploadFile, status

from backend.api.deps import get_audio_service, get_storage_manager
from backend.audio_service import AudioProcessingError, AudioService
from backend.progress import progress_registry
from backend.schemas import SessionResponse
from backend.storage_manager import (
    StorageManager,
    FileSizeExceededError,
    FileValidationError,
    SessionNotFoundError,
    StorageError,
)

router = APIRouter(prefix="/sessions", tags=["Sesiones de Ensayo"])


@router.post(
    "/upload",
    response_model=SessionResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Cargar y validar un archivo de audio",
)
async def upload_audio_session(
    file: UploadFile = File(..., description="Pista de audio a separar (.mp3, .wav, .flac, .aac, .m4a, .ogg)"),
    storage: StorageManager = Depends(get_storage_manager),
) -> SessionResponse:
    """Valida el archivo de audio recibido, inicializa la sesión en disco y guarda el archivo."""
    try:
        storage.validate_audio_file(file)
        session = storage.create_session(file.filename or "audio_desconocido")
        storage.save_upload_file(session.session_id, file)
        return session
    except FileSizeExceededError as exc:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail=str(exc),
        )
    except FileValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )
    except StorageError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error interno en el almacenamiento: {str(exc)}",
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
    except SessionNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        )

    current = progress_registry.get(session_id)
    if current is None:
        return session
    return session.model_copy(update={"progress": round(current.fraction, 4), "phase": current.phase})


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
    except SessionNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        )
    except StorageError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(exc),
        )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/{session_id}/separate",
    response_model=SessionResponse,
    status_code=status.HTTP_200_OK,
    summary="Ejecutar la separación del audio en pistas (stems) para una sesión existente",
)
def separate_session_audio(
    session_id: str,
    audio_service: AudioService = Depends(get_audio_service),
) -> SessionResponse:
    """Delega al AudioService la separación en 4 stems y retorna la sesión actualizada."""
    try:
        return audio_service.separate_tracks(session_id)
    except SessionNotFoundError as error:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(error),
        )
    except AudioProcessingError as error:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(error),
        )
    except StorageError as error:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(error),
        )