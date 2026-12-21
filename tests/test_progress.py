"""Pruebas del progreso real de la separación (paso 05).

Riesgos mitigados:
- Fórmula de avance incorrecta con bolsas de varios modelos o con shifts.
- Barra que no avanza al terminar un segmento (segment_offset es el INICIO del segmento).
- Barra que retrocede cuando los eventos llegan desordenados.
- Callback de una separación que se queda registrado y contamina la siguiente.
- Progreso invisible para el cliente mientras POST /separate sigue en curso.
"""
import threading
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from backend.api.deps import get_audio_service, get_storage_manager
from backend.audio_service import AudioService
from backend.config import settings
from backend.main import app
from backend.progress import Phase, ProgressRegistry, demucs_fraction, progress_registry
from backend.storage_manager import StorageManager

VALID_MP3_BYTES = b"ID3\x04\x00\x00\x00\x00\x00\x00Pista Libre Progress Test"


# ============================================================================
# 1. Fórmula de avance a partir de los eventos del callback de Demucs
# ============================================================================


def _event(state: str, offset: int, length: int = 100, models: int = 1, idx: int = 0, shift: int = 0) -> dict:
    return {
        "state": state, "segment_offset": offset, "audio_length": length,
        "models": models, "model_idx_in_bag": idx, "shift_idx": shift,
    }


def test_fraction_single_model_uses_segment_end_on_end_event() -> None:
    assert demucs_fraction(_event("start", 0), shifts=0, segment_samples=60) == 0.0
    # Terminado el segmento [0, 60): 60 %, no 0 % (offset sigue siendo el inicio)
    assert demucs_fraction(_event("end", 0), shifts=0, segment_samples=60) == pytest.approx(0.6)
    assert demucs_fraction(_event("start", 50), shifts=0, segment_samples=60) == pytest.approx(0.5)
    # El último segmento se sale del audio: se acota a 100 %
    assert demucs_fraction(_event("end", 50), shifts=0, segment_samples=60) == 1.0


def test_fraction_bag_of_four_models() -> None:
    # Tercer submodelo (idx 2) a mitad del audio: (2 + 0.5) / 4
    assert demucs_fraction(_event("start", 50, models=4, idx=2), shifts=0, segment_samples=None) == pytest.approx(0.625)
    # Último submodelo terminado
    assert demucs_fraction(_event("end", 40, models=4, idx=3), shifts=0, segment_samples=60) == 1.0


def test_fraction_with_shifts() -> None:
    # Segunda pasada (shift 1 de 2) a mitad: (1 + 0.5) / 2
    assert demucs_fraction(_event("start", 50, shift=1), shifts=2, segment_samples=None) == pytest.approx(0.75)


def test_registry_never_goes_backwards_and_clears() -> None:
    registry = ProgressRegistry()
    registry.set("s", 0.6, Phase.SEPARATING)
    registry.set("s", 0.4, Phase.SEPARATING)  # evento desordenado
    assert registry.get("s").fraction == pytest.approx(0.6)
    registry.set("s", 1.7, Phase.ENCODING)
    assert registry.get("s").fraction == 1.0
    registry.clear("s")
    assert registry.get("s") is None


# ============================================================================
# 2. El motor real alimenta el registro desde el callback de Demucs
# ============================================================================


def _ready_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[StorageManager, AudioService, str]:
    from fastapi import UploadFile
    import io

    monkeypatch.setattr(settings, "mock_demucs", False)
    storage = StorageManager(storage_dir=tmp_path)
    service = AudioService(storage_manager=storage)
    session = storage.create_session("progreso.mp3")
    storage.save_upload_file(session.session_id, UploadFile(filename="progreso.mp3", file=io.BytesIO(VALID_MP3_BYTES)))
    return storage, service, session.session_id


class CallbackSeparator:
    """Doble del Separator que emite eventos como apply_model: dos segmentos de 60 muestras (stride 50)."""

    samplerate = 44100

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self.callback = None
        self.seen: list[tuple[str, float]] = []

    def update_parameter(self, callback=None, **kwargs) -> None:
        self.callback = callback

    def separate_audio_file(self, input_file: Path):
        import torch

        for offset in (0, 50):
            for state in ("start", "end"):
                self.callback(_event(state, offset))
                current = progress_registry.get(self.session_id)
                self.seen.append((current.phase.value, round(current.fraction, 4)))
        wav = torch.zeros((2, 4410), dtype=torch.float32)
        return wav, {name: wav for name in AudioService.EXPECTED_STEMS}


def test_engine_reports_demucs_progress_and_removes_callback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage, service, session_id = _ready_session(tmp_path, monkeypatch)
    separator = CallbackSeparator(session_id)
    monkeypatch.setattr(AudioService, "_segment_samples", staticmethod(lambda sep, profile: 60))

    encoding_seen: list[float] = []
    real_report = AudioService._report_encoding

    def spy_report(self, sid, done):
        real_report(self, sid, done)
        encoding_seen.append(round(progress_registry.get(sid).fraction, 4))

    monkeypatch.setattr(AudioService, "_report_encoding", spy_report)
    with patch.object(AudioService, "_get_separator", return_value=separator):
        result = service.separate_tracks(session_id)

    # Inferencia = 0–90 %: 0, 60 %·0.9, (no retrocede a 50 %), 100 %·0.9
    assert separator.seen == [
        ("separating", 0.0), ("separating", 0.54), ("separating", 0.54), ("separating", 0.9),
    ]
    # Codificación = 90–100 %, una cuarta parte del tramo por pista
    assert encoding_seen == [0.9, 0.925, 0.95, 0.975, 1.0]
    assert result.status.value == "ready"
    # Al terminar: callback retirado y progreso borrado (el estado lo da la sesión)
    assert separator.callback is None
    assert progress_registry.get(session_id) is None


def test_engine_waits_in_queued_phase_while_another_separation_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage, service, session_id = _ready_session(tmp_path, monkeypatch)
    separator = CallbackSeparator(session_id)
    monkeypatch.setattr(AudioService, "_segment_samples", staticmethod(lambda sep, profile: 60))

    with patch.object(AudioService, "_get_separator", return_value=separator):
        AudioService._inference_lock.acquire()  # otra separación ocupa el modelo
        worker = threading.Thread(target=service.separate_tracks, args=(session_id,))
        try:
            worker.start()
            for _ in range(200):
                current = progress_registry.get(session_id)
                if current is not None:
                    break
                threading.Event().wait(0.01)
            assert current is not None and current.phase == Phase.QUEUED
        finally:
            AudioService._inference_lock.release()
        worker.join(timeout=10)

    assert storage.get_session(session_id).status.value == "ready"


# ============================================================================
# 3. GET /api/sessions/{id} expone el progreso mientras la separación sigue en la cola
# ============================================================================


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(settings, "mock_demucs", True)
    storage = StorageManager(storage_dir=tmp_path)
    service = AudioService(storage_manager=storage)
    app.dependency_overrides[get_storage_manager] = lambda: storage
    app.dependency_overrides[get_audio_service] = lambda: service
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_get_session_shows_progress_during_simulated_separation(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = client.post(
        "/api/sessions/upload", files={"file": ("en_curso.mp3", VALID_MP3_BYTES, "audio/mpeg")}
    ).json()["session_id"]

    # Se congela la separación simulada a mitad de la inferencia (2 de 4 pasos)
    halfway, release = threading.Event(), threading.Event()
    real_set = progress_registry.set

    def pausing_set(sid, fraction, phase):
        real_set(sid, fraction, phase)
        if phase == Phase.SEPARATING and fraction >= 0.45 and not halfway.is_set():
            halfway.set()
            release.wait(timeout=10)

    monkeypatch.setattr(progress_registry, "set", pausing_set)

    sep_res = client.post(f"/api/sessions/{session_id}/separate")
    assert sep_res.status_code == 202  # responde al instante: la separación sigue en la cola
    try:
        assert halfway.wait(timeout=10)
        during = client.get(f"/api/sessions/{session_id}").json()
    finally:
        release.set()

    assert during["status"] == "processing"
    assert during["phase"] == "separating"
    assert during["progress"] == pytest.approx(0.45)

    for _ in range(500):
        after = client.get(f"/api/sessions/{session_id}").json()
        if after["status"] == "ready":
            break
        threading.Event().wait(0.01)
    assert after["status"] == "ready"
    assert after["progress"] is None and after["phase"] is None
