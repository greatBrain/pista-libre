"""Pruebas del arranque del servidor (lifespan): recuperación de sesiones y precarga del modelo.

Riesgos mitigados:
- Sesiones que quedan en "processing" para siempre tras una caída del servidor.
- Carpetas stems.tmp/ y stems.old/ huérfanas de una separación cortada a medias.
- Doble carga del modelo cuando la precarga y una separación llegan a la vez.
- Que la precarga se lance en modo simulado o que un fallo suyo rompa algo.
"""
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.api.deps import get_storage_manager
from backend.audio_service import AudioService
from backend.config import settings
from backend.main import app
from backend.schemas import SessionStatus
from backend.storage_manager import StorageManager


@pytest.fixture()
def storage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> StorageManager:
    monkeypatch.setattr(settings, "mock_demucs", True)
    return StorageManager(storage_dir=tmp_path)


def _start_app(storage: StorageManager) -> TestClient:
    """Cliente cuyo `with` ejecuta el lifespan contra el almacenamiento aislado."""
    app.dependency_overrides[get_storage_manager] = lambda: storage
    return TestClient(app)


def test_startup_marks_processing_sessions_as_error(storage: StorageManager) -> None:
    stuck = storage.create_session("atascada.mp3")
    storage.update_session(stuck.session_id, status=SessionStatus.PROCESSING)
    pending = storage.create_session("pendiente.mp3")

    try:
        with _start_app(storage):
            pass
    finally:
        app.dependency_overrides.clear()

    recovered = storage.get_session(stuck.session_id)
    assert recovered.status == SessionStatus.ERROR
    assert recovered.error_message == StorageManager.INTERRUPTED_MESSAGE
    # Las demás sesiones no se tocan
    assert storage.get_session(pending.session_id).status == SessionStatus.PENDING


def test_recover_sweeps_orphan_stem_dirs_but_keeps_stems(storage: StorageManager) -> None:
    session = storage.create_session("cortada.mp3")
    session_dir = storage.storage_dir / session.session_id
    for name in ("stems", "stems.tmp", "stems.old"):
        (session_dir / name).mkdir()
        (session_dir / name / "vocals.mp3").write_bytes(b"ID3")

    assert storage.recover_interrupted_sessions() == 0

    assert (session_dir / "stems" / "vocals.mp3").is_file()
    assert not (session_dir / "stems.tmp").exists()
    assert not (session_dir / "stems.old").exists()


def test_recover_skips_processing_session_whose_folder_was_deleted(storage: StorageManager) -> None:
    session = storage.create_session("borrada.mp3")
    storage.update_session(session.session_id, status=SessionStatus.PROCESSING)
    (storage.storage_dir / session.session_id).rmdir()

    assert storage.recover_interrupted_sessions() == 0
    assert storage.repository.get(session.session_id) is None


def test_health_reports_model_ready_in_mock_mode(storage: StorageManager) -> None:
    try:
        with _start_app(storage) as client:
            body = client.get("/health").json()
    finally:
        app.dependency_overrides.clear()

    assert body["status"] == "ok"
    assert body["model_ready"] is True


def test_health_reports_model_not_ready_until_loaded(
    storage: StorageManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "mock_demucs", False)
    monkeypatch.setattr(AudioService, "_separator_cache", {})
    # Sin precarga real en los tests: solo se comprueba lo que /health informa
    monkeypatch.setattr(AudioService, "preload_model", classmethod(lambda cls: None))

    try:
        with _start_app(storage) as client:
            assert client.get("/health").json()["model_ready"] is False
            AudioService._separator_cache[settings.demucs_model] = object()
            assert client.get("/health").json()["model_ready"] is True
    finally:
        app.dependency_overrides.clear()


def test_mock_mode_does_not_preload_model(storage: StorageManager, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(AudioService, "preload_model", classmethod(lambda cls: calls.append("preload")))

    try:
        with _start_app(storage):
            pass
    finally:
        app.dependency_overrides.clear()

    assert calls == []


def test_real_mode_launches_preload_in_background(
    storage: StorageManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "mock_demucs", False)
    started = threading.Event()
    monkeypatch.setattr(AudioService, "preload_model", classmethod(lambda cls: started.set()))

    try:
        with _start_app(storage):
            assert started.wait(timeout=5)
    finally:
        app.dependency_overrides.clear()


def test_concurrent_get_separator_loads_model_once(monkeypatch: pytest.MonkeyPatch) -> None:
    import demucs.api

    constructed: list[int] = []

    class SlowSeparator:
        def __init__(self, **kwargs) -> None:
            time.sleep(0.2)  # ventana amplia para que ambos hilos coincidan
            constructed.append(1)
            self.model = None

        def update_parameter(self, **kwargs) -> None:
            pass

    monkeypatch.setattr(demucs.api, "Separator", SlowSeparator)
    monkeypatch.setattr(AudioService, "_separator_cache", {})
    monkeypatch.setattr(AudioService, "_optimize_loaded_model", staticmethod(lambda model: None))

    results: list[object] = []
    threads = [threading.Thread(target=lambda: results.append(AudioService._get_separator())) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert len(constructed) == 1
    assert len(results) == 2 and results[0] is results[1]


def test_preload_failure_is_logged_not_raised(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken_loader(cls):
        raise RuntimeError("sin red para descargar los pesos")

    monkeypatch.setattr(AudioService, "_get_separator", classmethod(broken_loader))

    AudioService.preload_model()  # no debe lanzar

    assert "No se pudo precargar" in caplog.text
