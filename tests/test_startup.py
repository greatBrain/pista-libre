"""Pruebas del arranque del servidor (lifespan): recuperación de sesiones y precarga del modelo.

Riesgos mitigados:
- Separaciones interrumpidas por un reinicio que nunca se retoman (o que se reintentan para siempre).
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
from backend.config import PROFILES, settings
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


def _session_with_audio(storage: StorageManager, name: str, status: SessionStatus) -> str:
    """Sesión con su original en disco (el worker la puede separar) en el estado indicado."""
    import io
    from fastapi import UploadFile

    session = storage.create_session(name)
    content = b"ID3\x04\x00\x00\x00\x00\x00\x00" + name.encode()
    storage.save_upload_file(session.session_id, UploadFile(filename=name, file=io.BytesIO(content)))
    if status != SessionStatus.PENDING:
        storage.update_session(session.session_id, status=status)
    return session.session_id


def test_startup_requeues_interrupted_sessions_in_arrival_order(
    storage: StorageManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    running = _session_with_audio(storage, "en_curso.mp3", SessionStatus.PROCESSING)
    storage.repository.set_attempts(running, 1)  # el worker ya la había empezado una vez
    first_waiting = _session_with_audio(storage, "en_cola_1.mp3", SessionStatus.QUEUED)
    second_waiting = _session_with_audio(storage, "en_cola_2.mp3", SessionStatus.QUEUED)
    untouched = _session_with_audio(storage, "sin_pedir.mp3", SessionStatus.PENDING)

    order: list[str] = []
    real_run = AudioService.run_queued_separation

    def spy_run(self, session_id):
        order.append(session_id)
        return real_run(self, session_id)

    monkeypatch.setattr(AudioService, "run_queued_separation", spy_run)
    try:
        with _start_app(storage):
            for _ in range(500):
                if all(storage.get_session(s).status == SessionStatus.READY
                       for s in (running, first_waiting, second_waiting)):
                    break
                time.sleep(0.01)
    finally:
        app.dependency_overrides.clear()

    # Primero la que estaba en curso; después las de la cola, por orden de llegada
    assert order == [running, first_waiting, second_waiting]
    for session_id in (running, first_waiting, second_waiting):
        assert storage.get_session(session_id).status == SessionStatus.READY
    assert storage.get_session(untouched).status == SessionStatus.PENDING


def test_recover_gives_up_on_session_that_keeps_interrupting(storage: StorageManager) -> None:
    """Una canción que tumba el proceso no se reencola en cada arranque para siempre."""
    poison = _session_with_audio(storage, "tumba_el_proceso.mp3", SessionStatus.PROCESSING)
    storage.repository.set_attempts(poison, StorageManager.MAX_START_ATTEMPTS)

    assert storage.recover_interrupted_sessions() == []

    recovered = storage.get_session(poison)
    assert recovered.status == SessionStatus.ERROR
    assert recovered.error_message == StorageManager.INTERRUPTED_MESSAGE


def test_recover_sweeps_orphan_stem_dirs_but_keeps_stems(storage: StorageManager) -> None:
    session = storage.create_session("cortada.mp3")
    session_dir = storage.storage_dir / session.session_id
    for name in ("stems", "stems.tmp", "stems.old"):
        (session_dir / name).mkdir()
        (session_dir / name / "vocals.mp3").write_bytes(b"ID3")

    assert storage.recover_interrupted_sessions() == []

    assert (session_dir / "stems" / "vocals.mp3").is_file()
    assert not (session_dir / "stems.tmp").exists()
    assert not (session_dir / "stems.old").exists()


def test_recover_skips_processing_session_whose_folder_was_deleted(storage: StorageManager) -> None:
    session = storage.create_session("borrada.mp3")
    storage.update_session(session.session_id, status=SessionStatus.PROCESSING)
    (storage.storage_dir / session.session_id).rmdir()

    assert storage.recover_interrupted_sessions() == []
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
            AudioService._separator_cache[PROFILES[settings.default_profile].model] = object()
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


class _WarmupSeparator:
    audio_channels, samplerate = 2, 100

    def __init__(self) -> None:
        self.warmups = 0

    def separate_tensor(self, wav):
        self.warmups += 1


def test_preload_skips_warmup_while_a_separation_holds_the_model(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Una separación reencolada al arrancar ya calienta el modelo: la precarga no debe esperarla."""
    import logging

    separator = _WarmupSeparator()
    monkeypatch.setattr(AudioService, "_get_separator", classmethod(lambda cls: separator))
    caplog.set_level(logging.INFO, logger="backend.audio_service")

    AudioService._inference_lock.acquire()  # una separación en curso
    try:
        t0 = time.perf_counter()
        AudioService.preload_model()
        assert time.perf_counter() - t0 < 1.0  # no se quedó esperando el lock
    finally:
        AudioService._inference_lock.release()
    assert separator.warmups == 0
    assert "calentamiento omitido" in caplog.text

    AudioService.preload_model()  # con el modelo libre, sí calienta
    assert separator.warmups == 1
