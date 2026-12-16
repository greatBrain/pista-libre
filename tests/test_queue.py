"""Pruebas de la separación en segundo plano (paso 06).

Riesgos mitigados:
- Encolar dos veces la misma canción (doble trabajo de Demucs).
- Dos separaciones a la vez compitiendo por la CPU y por el Separator compartido.
- Trabajos perdidos al apagar el servidor.
- Sesiones atascadas en "queued"/"processing" si algo falla antes de empezar.
- Progreso filtrado en una sesión que ya terminó.
"""
import io
import threading
import time
from pathlib import Path

import pytest
from fastapi import UploadFile
from fastapi.testclient import TestClient

from backend.api.deps import get_audio_service, get_storage_manager
from backend.audio_service import AudioService
from backend.config import settings
from backend.jobs import SeparationQueue
from backend.main import app
from backend.progress import Phase, progress_registry
from backend.schemas import SessionStatus
from backend.storage_manager import StorageManager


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


def _upload(client: TestClient, name: str) -> str:
    content = b"ID3\x04\x00\x00\x00\x00\x00\x00" + name.encode()
    return client.post("/api/sessions/upload", files={"file": (name, content, "audio/mpeg")}).json()["session_id"]


def _wait_status(client: TestClient, session_id: str, wanted: str, timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        session = client.get(f"/api/sessions/{session_id}").json()
        if session["status"] == wanted:
            return session
        time.sleep(0.01)
    raise AssertionError(f"{session_id} no llegó a {wanted}")


class Gate:
    """Sustituye la separación simulada: anota quién corre, cuántas a la vez, y espera a release."""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.started: list[str] = []
        self.active = 0
        self.max_active = 0
        self._lock = threading.Lock()
        self.first_started = threading.Event()

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        real = AudioService._run_mock_separation
        gate = self

        def gated(service, session_id, stems_dir):
            with gate._lock:
                gate.started.append(session_id)
                gate.active += 1
                gate.max_active = max(gate.max_active, gate.active)
            gate.first_started.set()
            try:
                assert gate.release.wait(timeout=10)
                real(service, session_id, stems_dir)
            finally:
                with gate._lock:
                    gate.active -= 1

        monkeypatch.setattr(AudioService, "_run_mock_separation", gated)


# ============================================================================
# 1. Contrato de POST /separate y estado "queued"
# ============================================================================


def test_queued_status_is_persisted_in_database(storage: StorageManager) -> None:
    session = storage.create_session("cola.mp3")
    storage.update_session(session.session_id, status=SessionStatus.QUEUED)
    # Instancia nueva = lectura desde SQLite, sin cachés
    assert StorageManager(storage_dir=storage.storage_dir).get_session(session.session_id).status == SessionStatus.QUEUED


def test_post_separate_returns_202_queued_and_does_not_enqueue_twice(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = Gate()
    gate.install(monkeypatch)
    session_id = _upload(client, "una_vez.mp3")

    first = client.post(f"/api/sessions/{session_id}/separate")
    assert first.status_code == 202
    assert first.json()["status"] == "queued"
    assert gate.first_started.wait(timeout=10)

    # Pedirla otra vez mientras está en curso: mismo 202, sin un segundo trabajo
    again = client.post(f"/api/sessions/{session_id}/separate")
    assert again.status_code == 202
    assert again.json()["status"] == "processing"

    gate.release.set()
    _wait_status(client, session_id, "ready")
    assert gate.started == [session_id]

    # Ya lista: 200 inmediato, como antes
    done = client.post(f"/api/sessions/{session_id}/separate")
    assert done.status_code == 200 and done.json()["status"] == "ready"


def test_two_uploads_are_processed_one_after_the_other(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    gate = Gate()
    gate.install(monkeypatch)
    first_id, second_id = _upload(client, "primera.mp3"), _upload(client, "segunda.mp3")

    assert client.post(f"/api/sessions/{first_id}/separate").status_code == 202
    assert client.post(f"/api/sessions/{second_id}/separate").status_code == 202
    assert gate.first_started.wait(timeout=10)
    # Mientras la primera ocupa el worker, la segunda espera en la cola
    assert client.get(f"/api/sessions/{second_id}").json()["status"] == "queued"

    gate.release.set()
    _wait_status(client, first_id, "ready")
    _wait_status(client, second_id, "ready")
    assert gate.started == [first_id, second_id]
    assert gate.max_active == 1


def test_get_never_exposes_progress_of_a_finished_session(client: TestClient, separate_and_wait) -> None:
    session_id = _upload(client, "terminada.mp3")
    separate_and_wait(client, session_id)
    # Resto de progreso en memoria (la ventana entre marcar READY y borrar el registro)
    progress_registry.set(session_id, 1.0, Phase.ENCODING)
    try:
        body = client.get(f"/api/sessions/{session_id}").json()
    finally:
        progress_registry.clear(session_id)
    assert body["status"] == "ready"
    assert body["progress"] is None and body["phase"] is None


# ============================================================================
# 2. El worker: intentos, fallos antes de empezar, sesiones borradas
# ============================================================================


def _session_with_audio(storage: StorageManager, name: str) -> str:
    session = storage.create_session(name)
    content = b"ID3\x04\x00\x00\x00\x00\x00\x00" + name.encode()
    storage.save_upload_file(session.session_id, UploadFile(filename=name, file=io.BytesIO(content)))
    return session.session_id


def test_enqueue_resets_attempts_and_worker_counts_each_start(storage: StorageManager) -> None:
    service = AudioService(storage_manager=storage)
    session_id = _session_with_audio(storage, "intentos.mp3")
    storage.repository.set_attempts(session_id, 5)  # restos de interrupciones anteriores

    service.enqueue_separation(session_id)
    for _ in range(500):
        if storage.get_session(session_id).status == SessionStatus.READY:
            break
        time.sleep(0.01)

    assert storage.get_session(session_id).status == SessionStatus.READY
    assert storage.repository.get_attempts(session_id) == 1  # reinicio a 0 + un arranque


def test_original_missing_while_queued_ends_in_error_not_stuck(storage: StorageManager) -> None:
    service = AudioService(storage_manager=storage)
    session_id = _session_with_audio(storage, "desaparece.mp3")
    storage.update_session(session_id, status=SessionStatus.QUEUED)
    (storage.storage_dir / session_id / "original.mp3").unlink()

    # No lanza: el error queda registrado (log) y guardado en la sesión para el usuario
    service.run_queued_separation(session_id)

    session = storage.get_session(session_id)
    assert session.status == SessionStatus.ERROR
    assert session.error_code == "unknown"
    assert session_id not in session.error_message and "disco" not in session.error_message  # sin detalle interno


def test_worker_skips_session_deleted_while_queued(storage: StorageManager) -> None:
    service = AudioService(storage_manager=storage)
    session_id = _session_with_audio(storage, "borrada_en_cola.mp3")
    storage.update_session(session_id, status=SessionStatus.QUEUED)
    storage.delete_session(session_id)

    service.run_queued_separation(session_id)  # no lanza: no hay nada que separar


# ============================================================================
# 3. La cola: apagado sin perder trabajo
# ============================================================================


def test_shutdown_cancels_waiting_jobs_and_accepts_work_again() -> None:
    queue = SeparationQueue()
    release, started = threading.Event(), threading.Event()
    ran: list[str] = []

    def slow(session_id: str) -> None:
        started.set()
        release.wait(timeout=10)
        ran.append(session_id)

    assert queue.submit("en-curso", slow)
    assert started.wait(timeout=10)
    assert queue.submit("en-espera", lambda sid: ran.append(sid))
    assert not queue.submit("en-espera", lambda sid: ran.append(sid))  # sin duplicados

    queue.shutdown()
    assert not queue.is_pending("en-espera")  # cancelada: sigue "queued" en la base para el próximo arranque
    release.set()

    done = threading.Event()
    assert queue.submit("tras-reinicio", lambda sid: (ran.append(sid), done.set()))
    assert done.wait(timeout=10)
    assert ran == ["en-curso", "tras-reinicio"]
    queue.shutdown()


def test_failing_task_is_logged_and_frees_the_slot(caplog: pytest.LogCaptureFixture) -> None:
    queue = SeparationQueue()
    done = threading.Event()

    def broken(session_id: str) -> None:
        raise RuntimeError("fallo del motor")

    assert queue.submit("rota", broken)
    assert queue.submit("siguiente", lambda sid: done.set())
    assert done.wait(timeout=10)
    for _ in range(100):
        if not queue.is_pending("rota"):
            break
        time.sleep(0.01)
    assert not queue.is_pending("rota")
    assert "rota" in caplog.text and "fallo del motor" in caplog.text
    queue.shutdown()
