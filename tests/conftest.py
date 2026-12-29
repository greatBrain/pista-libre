"""Utilidades compartidas por la suite de pruebas."""
import atexit
import os
import shutil
import tempfile

# Antes de importar la app: el cliente de pruebas llama al servidor "testserver", que TrustedHostMiddleware
# solo acepta si está en la lista
os.environ["PISTA_ALLOWED_HOSTS"] = "localhost,127.0.0.1,testserver"
# Ni la carpeta de datos real ni su base: un test sin almacenamiento propio usa esta, vacía y temporal
os.environ["PISTA_DATA_DIR"] = tempfile.mkdtemp(prefix="pista-tests-")
atexit.register(shutil.rmtree, os.environ["PISTA_DATA_DIR"], ignore_errors=True)

import time
from pathlib import Path
from typing import Callable, Iterator

import pytest
from fastapi.testclient import TestClient

from backend.audio_service import AudioService
from backend.config import settings
from backend.api.deps import get_audio_service, get_storage_manager
from backend.main import app
from backend.storage_manager import StorageManager

SeparateAndWait = Callable[..., tuple[int, dict]]


@pytest.fixture(autouse=True)
def fake_audio_probe(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """La suite sube bytes de mentira ("ID3..." sin audio real), que ffprobe rechazaría con razón.

    Por defecto, el análisis con ffprobe se sustituye por uno que da el audio por válido (3 min).
    Los tests de la validación usan @pytest.mark.real_ffprobe para ejecutar el ffprobe de verdad.
    """
    if request.node.get_closest_marker("real_ffprobe"):
        return
    from backend.storage_manager import AudioProbe, StorageManager

    monkeypatch.setattr("backend.storage_manager.ffprobe_available", lambda: True)
    monkeypatch.setattr(
        StorageManager, "probe_audio", lambda self, path: AudioProbe(has_audio=True, duration_seconds=180.0)
    )


@pytest.fixture(autouse=True)
def models_on_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    """Los tests no dependen de qué modelos haya descargado cada máquina: por defecto, todos en disco.
    Los tests de la descarga lo cambian con monkeypatch."""
    monkeypatch.setattr("backend.audio_service.weights_cached", lambda model: True)
    monkeypatch.setattr("backend.main.weights_cached", lambda model: True)


@pytest.fixture()
def storage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> StorageManager:
    """Almacenamiento y base de datos en una carpeta temporal, con Demucs simulado."""
    monkeypatch.setattr(settings, "mock_demucs", True)
    return StorageManager(storage_dir=tmp_path)


@pytest.fixture()
def client(storage: StorageManager) -> Iterator[TestClient]:
    """La app con ese almacenamiento y su servicio de audio (la cola y el ciclo de vida reales)."""
    service = AudioService(storage_manager=storage)
    app.dependency_overrides[get_storage_manager] = lambda: storage
    app.dependency_overrides[get_audio_service] = lambda: service
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


@pytest.fixture()
def separate_and_wait() -> SeparateAndWait:
    """Pide la separación y, si queda en la cola (202), consulta el estado hasta que termine.

    Retorna (código HTTP del POST, sesión final). La separación corre en el worker de la cola,
    igual que en la app; en modo simulado termina en milisegundos.
    """

    def _run(
        client: TestClient, session_id: str, timeout: float = 10.0, profile: str | None = None
    ) -> tuple[int, dict]:
        params = {"profile": profile} if profile else None
        res = client.post(f"/api/sessions/{session_id}/separate", params=params)
        if res.status_code != 202:
            return res.status_code, res.json()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            session = client.get(f"/api/sessions/{session_id}").json()
            if session["status"] in ("ready", "error"):
                return res.status_code, session
            time.sleep(0.01)
        raise AssertionError(f"La separación de {session_id} no terminó en {timeout}s")

    return _run
