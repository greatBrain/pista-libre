"""Paso 09: errores comprensibles. El usuario ve un mensaje que dice qué hacer y un código estable;
el detalle técnico queda solo en el log."""

import errno
import logging
import re
import sqlite3
from pathlib import Path
from unittest.mock import patch
from urllib.error import URLError

import pytest
from fastapi.testclient import TestClient

from backend.api.deps import get_audio_service, get_storage_manager
from backend.audio_service import AudioProcessingError, AudioService
from backend.config import settings
from backend.errors import MESSAGES, ErrorCode, humanize_error
from backend.main import app
from backend.repository import MIGRATIONS, SessionRepository
from backend.schemas import SessionStatus
from backend.storage_manager import StorageManager

MP3_BYTES = b"ID3\x04\x00\x00\x00\x00\x00\x00errores"
SECRET = "detalle-interno C:/ruta/privada/original.mp3"


# ============================================================================
# 1. Traducción: cada causa, su código (con las excepciones reales que se lanzan)
# ============================================================================

def _wrapped(cause: BaseException) -> AudioProcessingError:
    """Como llegan en la app: envueltas por el motor (raise AudioProcessingError(...) from exc)."""
    try:
        try:
            raise cause
        except BaseException as exc:
            raise AudioProcessingError(f"Demucs falló: {exc}") from exc
    except AudioProcessingError as wrapped:
        return wrapped


def test_unreadable_audio_from_demucs() -> None:
    from demucs.api import LoadAudioError

    assert humanize_error(_wrapped(LoadAudioError("ffmpeg could not read")))[0] is ErrorCode.UNREADABLE_AUDIO


@pytest.mark.parametrize("cause", [
    MemoryError(),
    # Texto real de PyTorch en CPU (reproducido con torch.empty(10**14)) y en CUDA
    RuntimeError("[enforce fail at alloc_cpu.cpp:117] data. DefaultCPUAllocator: not enough memory: you tried to allocate 400000000000000 bytes."),
    RuntimeError("CUDA out of memory. Tried to allocate 2.00 GiB"),
])
def test_out_of_memory(cause: BaseException) -> None:
    assert humanize_error(_wrapped(cause))[0] is ErrorCode.OUT_OF_MEMORY


def test_model_unavailable_without_network() -> None:
    # Cadena real de torch.hub sin conexión: URLError causada por ConnectionRefusedError
    try:
        try:
            raise ConnectionRefusedError(10061, "No connection could be made")
        except ConnectionRefusedError as refused:
            raise URLError(refused) from refused
    except URLError as exc:
        assert humanize_error(_wrapped(exc))[0] is ErrorCode.MODEL_UNAVAILABLE


def test_disk_full() -> None:
    assert humanize_error(_wrapped(OSError(errno.ENOSPC, "No space left on device")))[0] is ErrorCode.DISK_FULL
    # Otro OSError no es disco lleno
    assert humanize_error(_wrapped(PermissionError(errno.EACCES, "denied")))[0] is ErrorCode.UNKNOWN


def test_anything_else_is_unknown_and_never_echoes_the_exception() -> None:
    code, message = humanize_error(_wrapped(ValueError(SECRET)))
    assert code is ErrorCode.UNKNOWN
    assert message == MESSAGES[ErrorCode.UNKNOWN] and "detalle-interno" not in message


def test_cyclic_cause_chain_terminates() -> None:
    a, b = ValueError("a"), ValueError("b")
    a.__cause__, b.__cause__ = b, a
    assert humanize_error(a)[0] is ErrorCode.UNKNOWN


def test_every_code_has_a_message() -> None:
    assert set(MESSAGES) == set(ErrorCode)


# ============================================================================
# 2. API: mensaje + código, sin detalle técnico; el log conserva la traza
# ============================================================================

@pytest.fixture()
def storage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> StorageManager:
    monkeypatch.setattr(settings, "mock_demucs", True)
    return StorageManager(storage_dir=tmp_path)


@pytest.fixture()
def client(storage: StorageManager) -> TestClient:
    service = AudioService(storage_manager=storage)
    app.dependency_overrides[get_storage_manager] = lambda: storage
    app.dependency_overrides[get_audio_service] = lambda: service
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def _upload(client: TestClient, name: str = "tema.mp3") -> str:
    res = client.post("/api/sessions/upload", files={"file": (name, MP3_BYTES + name.encode(), "audio/mpeg")})
    return res.json()["session_id"]


def test_failed_separation_shows_message_and_code_and_logs_the_detail(
    client: TestClient, separate_and_wait, caplog: pytest.LogCaptureFixture
) -> None:
    session_id = _upload(client)
    caplog.set_level(logging.ERROR)
    with patch.object(AudioService, "_run_mock_separation", side_effect=ValueError(SECRET)):
        _, session = separate_and_wait(client, session_id)

    assert session["status"] == "error"
    assert session["error_code"] == "unknown"
    assert session["error_message"] == MESSAGES[ErrorCode.UNKNOWN]
    response_text = client.get(f"/api/sessions/{session_id}").text
    assert "detalle-interno" not in response_text and "Traceback" not in response_text

    # El log tiene el detalle completo (traza incluida), una sola vez
    logged = [r for r in caplog.records if r.exc_info and SECRET in "".join(map(str, r.exc_info[1:2]))]
    assert len(logged) == 1
    assert session_id in logged[0].getMessage() and "unknown" in logged[0].getMessage()


def test_retry_requeues_the_same_session_and_clears_the_old_error(client: TestClient, separate_and_wait) -> None:
    session_id = _upload(client)
    with patch.object(AudioService, "_run_mock_separation", side_effect=MemoryError()):
        assert separate_and_wait(client, session_id)[1]["error_code"] == "out_of_memory"

    # "Reintentar" = volver a pedir la separación de la misma sesión, sin subir el archivo
    status_code, session = separate_and_wait(client, session_id)
    assert status_code == 202
    assert session["status"] == "ready"
    assert session["error_message"] is None and session["error_code"] is None


@pytest.mark.parametrize("method, path, status, code", [
    ("get", "/api/sessions/{id}", 404, "not_found"),
    ("post", "/api/sessions/{id}/separate", 404, "not_found"),
    ("delete", "/api/sessions/{id}", 404, "not_found"),
    ("post", "/api/sessions/{id}/cancel", 404, "not_found"),
])
def test_missing_session_errors_have_a_code_and_no_internal_id(client: TestClient, method, path, status, code) -> None:
    missing = "00000000-0000-4000-8000-000000000000"
    res = getattr(client, method)(path.format(id=missing))
    assert res.status_code == status
    assert res.json() == {"detail": "Este proyecto ya no existe.", "code": code}


def test_nothing_to_cancel_has_a_code(client: TestClient, separate_and_wait) -> None:
    session_id = _upload(client)
    separate_and_wait(client, session_id)
    res = client.post(f"/api/sessions/{session_id}/cancel")
    assert res.status_code == 409 and res.json()["code"] == "nothing_to_cancel"


def test_unsupported_format_and_early_413_have_codes(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    res = client.post("/api/sessions/upload", files={"file": ("notas.txt", b"hola", "text/plain")})
    assert res.status_code == 400 and res.json()["code"] == "unsupported_format"

    monkeypatch.setattr(settings, "max_upload_size_bytes", 1024)
    big = MP3_BYTES + b"x" * (200 * 1024)
    res = client.post("/api/sessions/upload", files={"file": ("grande.mp3", big, "audio/mpeg")})
    assert res.status_code == 413 and res.json()["code"] == "too_large"


def test_delete_failure_does_not_leak_the_os_error(
    client: TestClient, storage: StorageManager, separate_and_wait
) -> None:
    session_id = _upload(client)
    separate_and_wait(client, session_id)
    with patch("backend.storage_manager.shutil.rmtree", side_effect=PermissionError(13, SECRET)):
        res = client.delete(f"/api/sessions/{session_id}")
    assert res.status_code == 500
    assert res.json() == {"detail": "No se pudo eliminar el proyecto. Inténtalo de nuevo.", "code": "delete_failed"}


# ============================================================================
# 3. Persistencia: el código se guarda (migración v4) y solo existe en estado "error"
# ============================================================================

def test_migration_v4_adds_error_code_to_an_existing_v3_base(tmp_path: Path) -> None:
    db = tmp_path / "v3.db"
    with sqlite3.connect(db) as conn:
        for statements in MIGRATIONS[:3]:
            for sql in statements:
                conn.execute(sql)
        conn.execute("PRAGMA user_version = 3")
    SessionRepository(db)
    with sqlite3.connect(db) as conn:
        columns = [row[1] for row in conn.execute("PRAGMA table_info(sessions)")]
        assert "error_code" in columns
        assert conn.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)


def test_error_fields_are_cleared_when_leaving_the_error_state(storage: StorageManager) -> None:
    session = storage.create_session("tema.mp3")
    storage.update_session(session.session_id, status=SessionStatus.ERROR, error_message="m", error_code="unknown")
    # Conservados mientras sigue en error (p. ej. al reescribir solo el estado)
    kept = storage.update_session(session.session_id, status=SessionStatus.ERROR)
    assert (kept.error_message, kept.error_code) == ("m", "unknown")
    for status in (SessionStatus.QUEUED, SessionStatus.PENDING):
        storage.update_session(session.session_id, status=SessionStatus.ERROR, error_message="m", error_code="unknown")
        cleared = storage.update_session(session.session_id, status=status)
        assert cleared.error_message is None and cleared.error_code is None


# ============================================================================
# 4. Cliente: el aviso de error ofrece una acción
# ============================================================================

def test_error_notice_offers_retry_or_another_file(client: TestClient) -> None:
    html = client.get("/").text
    notice = html.split('<!-- Aviso de error')[1].split("</div>\n</div>")[0]
    assert "retrySeparation()" in notice and "Reintentar" in notice
    assert "Elegir otro archivo" in notice
    assert re.search(r"x-show=\"errorAction", notice)
