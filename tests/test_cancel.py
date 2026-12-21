"""Pruebas de la cancelación de una separación (paso 07).

Riesgos mitigados:
- Un trabajo en cola cancelado que se ejecuta igualmente.
- Una separación en curso que ignora la cancelación y sigue ocupando la CPU.
- Una cancelación tratada como error, o que deja stems.tmp/ o stems/ a medias.
- La marca de cancelación que sobrevive y corta el siguiente intento de la misma sesión.
"""
import io
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import UploadFile
from fastapi.testclient import TestClient

from backend.api.deps import get_audio_service, get_storage_manager
from backend.audio_service import AudioService
from backend.config import settings
from backend.main import app
from backend.progress import progress_registry
from backend.storage_manager import StorageManager

MP3_BYTES = b"ID3\x04\x00\x00\x00\x00\x00\x00cancelar"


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
    content = MP3_BYTES + name.encode()
    return client.post("/api/sessions/upload", files={"file": (name, content, "audio/mpeg")}).json()["session_id"]


def _wait_status(client: TestClient, session_id: str, wanted: str, timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        session = client.get(f"/api/sessions/{session_id}").json()
        if session["status"] == wanted:
            return session
        time.sleep(0.01)
    raise AssertionError(f"{session_id} no llegó a {wanted}")


class Pause:
    """Detiene una función en un punto concreto hasta release, y avisa cuando ha llegado."""

    def __init__(self) -> None:
        self.reached = threading.Event()
        self.release = threading.Event()
        self.calls: list[str] = []

    def hold(self, session_id: str) -> None:
        self.calls.append(session_id)
        self.reached.set()
        assert self.release.wait(timeout=10)


def _pause_mock_start(monkeypatch: pytest.MonkeyPatch, only_first: bool = True) -> Pause:
    """La separación simulada se para al empezar (ya en PROCESSING) hasta release."""
    pause = Pause()
    real = AudioService._run_mock_separation

    def paused(service, session_id, stems_dir):
        if not (only_first and pause.calls):
            pause.hold(session_id)
        real(service, session_id, stems_dir)

    monkeypatch.setattr(AudioService, "_run_mock_separation", paused)
    return pause


# ============================================================================
# 1. Contrato del endpoint
# ============================================================================


def test_cancel_unknown_session_returns_404(client: TestClient) -> None:
    res = client.post("/api/sessions/00000000-0000-4000-8000-000000000000/cancel")
    assert res.status_code == 404


def test_cancel_without_separation_in_progress_returns_409(client: TestClient, separate_and_wait) -> None:
    pending_id = _upload(client, "sin_pedir.mp3")
    assert client.post(f"/api/sessions/{pending_id}/cancel").status_code == 409

    ready_id = _upload(client, "terminada.mp3")
    _, session = separate_and_wait(client, ready_id)
    assert session["status"] == "ready"
    res = client.post(f"/api/sessions/{ready_id}/cancel")
    assert res.status_code == 409
    assert client.get(f"/api/sessions/{ready_id}").json()["status"] == "ready"  # intacta


# ============================================================================
# 2. Cancelar un trabajo en cola: no llega a ejecutarse
# ============================================================================


def test_cancel_queued_job_discards_it_before_it_starts(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    pause = _pause_mock_start(monkeypatch)
    first = _upload(client, "primera.mp3")
    second = _upload(client, "segunda.mp3")
    assert client.post(f"/api/sessions/{first}/separate").status_code == 202
    assert pause.reached.wait(timeout=10)  # la primera ocupa el worker
    assert client.post(f"/api/sessions/{second}/separate").json()["status"] == "queued"

    res = client.post(f"/api/sessions/{second}/cancel")
    assert res.status_code == 202
    assert res.json()["status"] == "pending"  # descartada al instante

    pause.release.set()
    _wait_status(client, first, "ready")
    time.sleep(0.1)  # margen para que el worker tomara la segunda si no se hubiera descartado
    assert pause.calls == [first]
    session = client.get(f"/api/sessions/{second}").json()
    assert session["status"] == "pending"
    assert session["error_message"] is None


# ============================================================================
# 3. Cancelar una separación en curso: se detiene en el siguiente punto de control
# ============================================================================


def test_cancel_running_job_returns_session_to_pending_without_leftovers(
    client: TestClient, storage: StorageManager, monkeypatch: pytest.MonkeyPatch, separate_and_wait
) -> None:
    pause = _pause_mock_start(monkeypatch)
    encoded: list[int] = []
    real_report = AudioService._report_encoding

    def spy_report(service, sid, done):
        encoded.append(done)
        real_report(service, sid, done)

    monkeypatch.setattr(AudioService, "_report_encoding", spy_report)
    session_id = _upload(client, "en_curso.mp3")
    assert client.post(f"/api/sessions/{session_id}/separate").status_code == 202
    assert pause.reached.wait(timeout=10)

    res = client.post(f"/api/sessions/{session_id}/cancel")
    assert res.status_code == 202
    assert res.json()["status"] == "processing"  # se cortará en el próximo punto de control

    pause.release.set()
    session = _wait_status(client, session_id, "pending")
    assert encoded == []  # se detuvo en la separación, sin llegar a codificar
    assert session["error_message"] is None
    assert session["progress"] is None
    session_dir = storage.storage_dir / session_id
    assert not (session_dir / "stems.tmp").exists()
    assert not (session_dir / "stems").exists()
    assert progress_registry.get(session_id) is None

    # La marca no sobrevive: volver a pedir la misma canción la separa completa
    code, retried = separate_and_wait(client, session_id)
    assert code == 202
    assert retried["status"] == "ready"
    assert storage.has_complete_stems(session_id)


def test_cancel_during_encoding_is_honoured_before_publishing(
    client: TestClient, storage: StorageManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Demucs no llama al callback mientras se codifican los MP3: el último punto de control lo cubre."""
    pause = Pause()
    real_report = AudioService._report_encoding

    def report(service, session_id, stems_done):
        real_report(service, session_id, stems_done)
        if stems_done == len(AudioService.EXPECTED_STEMS):
            pause.hold(session_id)  # las 4 pistas escritas en stems.tmp/, aún sin publicar

    monkeypatch.setattr(AudioService, "_report_encoding", report)
    session_id = _upload(client, "codificando.mp3")
    client.post(f"/api/sessions/{session_id}/separate")
    assert pause.reached.wait(timeout=10)

    assert client.post(f"/api/sessions/{session_id}/cancel").status_code == 202
    pause.release.set()
    _wait_status(client, session_id, "pending")
    assert not (storage.storage_dir / session_id / "stems").exists()
    assert not (storage.storage_dir / session_id / "stems.tmp").exists()


class BlockingCallbackSeparator:
    """Doble del Separator: emite los eventos del callback como demucs.apply y se para tras el
    primer "start" hasta release, como si estuviera procesando el primer segmento."""

    samplerate = 44100

    def __init__(self) -> None:
        self.callback = None
        self.events: list[str] = []
        self.in_segment = threading.Event()
        self.release = threading.Event()

    def update_parameter(self, callback=None, **kwargs) -> None:
        self.callback = callback

    def separate_audio_file(self, input_file: Path):
        import torch

        for offset in (0, 50):
            for state in ("start", "end"):
                self.callback({
                    "state": state, "segment_offset": offset, "audio_length": 110,
                    "models": 1, "model_idx_in_bag": 0, "shift_idx": 0,
                })
                self.events.append(f"{state}@{offset}")
                if not self.in_segment.is_set():
                    self.in_segment.set()
                    assert self.release.wait(timeout=10)
        wav = torch.zeros((2, 4410), dtype=torch.float32)
        return wav, {name: wav for name in AudioService.EXPECTED_STEMS}


def test_cancel_stops_demucs_through_its_callback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Con el motor real (Separator doble): el callback lanza la interrupción que Demucs documenta."""
    monkeypatch.setattr(settings, "mock_demucs", False)
    storage = StorageManager(storage_dir=tmp_path)
    service = AudioService(storage_manager=storage)
    session = storage.create_session("demucs.mp3")
    storage.save_upload_file(session.session_id, UploadFile(filename="demucs.mp3", file=io.BytesIO(MP3_BYTES)))
    session_id = session.session_id

    separator = BlockingCallbackSeparator()
    monkeypatch.setattr(AudioService, "_segment_samples", staticmethod(lambda sep, profile: 60))
    encoded: list[int] = []
    monkeypatch.setattr(AudioService, "_report_encoding", lambda self, sid, done: encoded.append(done))

    with patch.object(AudioService, "_get_separator", return_value=separator):
        assert service.enqueue_separation(session_id).status.value == "queued"
        assert separator.in_segment.wait(timeout=10)
        assert service.cancel_separation(session_id).status.value == "processing"
        separator.release.set()
        deadline = time.monotonic() + 10
        while storage.get_session(session_id).status.value != "pending":
            assert time.monotonic() < deadline, "la separación no se detuvo"
            time.sleep(0.01)

    # Se detuvo en el evento siguiente: ni segundo segmento ni codificación
    assert separator.events == ["start@0"]
    assert encoded == []
    assert separator.callback is None  # el callback se retira también al cancelar
    assert not (tmp_path / session_id / "stems.tmp").exists()
    assert storage.get_session(session_id).error_message is None


# ============================================================================
# 4. Hooks del modelo: la cancelación no espera a que termine el segmento
# ============================================================================


def test_model_hooks_stop_inference_between_layers() -> None:
    """Los forward pre-hooks cortan la inferencia antes de la capa siguiente, solo si hay una
    separación vigilada y su cancelación está pedida."""
    import torch
    import torch.nn as nn

    from backend.audio_service import SeparationCancelled

    class TinyDemucs(nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self.encoder = nn.ModuleList([nn.Identity(), nn.Identity()])
            self.decoder = nn.ModuleList([nn.Identity()])
            self.ran: list[str] = []

        def forward(self, x):
            for i, layer in enumerate(self.encoder):
                x = layer(x)
                self.ran.append(f"enc{i}")
            for i, layer in enumerate(self.decoder):
                x = layer(x)
                self.ran.append(f"dec{i}")
            return x

    class Bag:  # como demucs.apply.BagOfModels
        def __init__(self, models) -> None:
            self.models = models

    model = TinyDemucs()
    assert AudioService._install_cancel_hooks(Bag([model])) == 3

    # Sin separación vigilada (p. ej. el calentamiento de la precarga): los hooks no hacen nada
    assert AudioService._active_cancel_check is None
    model(torch.zeros(1))
    assert model.ran == ["enc0", "enc1", "dec0"]

    # Con la cancelación pedida tras la primera capa: se corta antes de la segunda
    model.ran.clear()
    calls = []

    def check() -> None:
        calls.append(1)
        if len(calls) > 1:
            raise SeparationCancelled()

    try:
        AudioService._active_cancel_check = check
        with pytest.raises(SeparationCancelled):
            model(torch.zeros(1))
    finally:
        AudioService._active_cancel_check = None
    assert model.ran == ["enc0"]


def test_engine_clears_the_active_cancel_check_after_separating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tras separar (o cancelar), los hooks dejan de vigilar esa sesión."""
    monkeypatch.setattr(settings, "mock_demucs", False)
    storage = StorageManager(storage_dir=tmp_path)
    service = AudioService(storage_manager=storage)
    session = storage.create_session("limpia.mp3")
    storage.save_upload_file(session.session_id, UploadFile(filename="limpia.mp3", file=io.BytesIO(MP3_BYTES)))

    seen_during: list[bool] = []
    separator = BlockingCallbackSeparator()
    separator.in_segment.set()  # no se para: separa de principio a fin
    real_separate = separator.separate_audio_file

    def spy(input_file):
        seen_during.append(AudioService._active_cancel_check is not None)
        return real_separate(input_file)

    separator.separate_audio_file = spy
    monkeypatch.setattr(AudioService, "_segment_samples", staticmethod(lambda sep, profile: 60))
    monkeypatch.setattr(AudioService, "_report_encoding", lambda self, sid, done: None)
    with patch.object(AudioService, "_get_separator", return_value=separator):
        assert service.separate_tracks(session.session_id).status.value == "ready"
    assert seen_during == [True]
    assert AudioService._active_cancel_check is None
