"""Utilidades compartidas por la suite de pruebas."""
import time
from typing import Callable

import pytest
from fastapi.testclient import TestClient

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
