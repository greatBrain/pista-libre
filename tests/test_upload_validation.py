"""Pruebas de la validación del audio al subirlo (paso 08).

Riesgos mitigados:
- Aceptar un archivo que Demucs no podrá leer y descubrirlo minutos después, al separar.
- Rechazar canciones completas en WAV/FLAC por un límite de MB que no mide el coste real (la duración).
- Recibir entero un archivo enorme antes de rechazarlo.
- Llenar el disco del servidor.
- Dejar carpetas o registros huérfanos al rechazar una subida.
"""
import io
import shutil
import struct
import subprocess
import time
import wave
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.api.deps import get_storage_manager
from backend.config import settings
from backend.main import app
from backend.schemas import SessionStatus
from backend.storage_manager import AudioProbe, StorageManager

needs_ffprobe = pytest.mark.skipif(shutil.which("ffprobe") is None, reason="ffprobe no está instalado")


@pytest.fixture()
def storage(tmp_path: Path) -> StorageManager:
    return StorageManager(storage_dir=tmp_path)


@pytest.fixture()
def client(storage: StorageManager) -> TestClient:
    app.dependency_overrides[get_storage_manager] = lambda: storage
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def _wav_bytes(seconds: float, rate: int = 8000) -> bytes:
    """WAV de silencio, mono, 8 bits: ligero incluso para duraciones largas (8 KB por segundo)."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(1)
        wav.setframerate(rate)
        wav.writeframes(b"\x80" * int(seconds * rate))  # 0x80 = silencio en PCM de 8 bits sin signo
    return buffer.getvalue()


def _upload(client: TestClient, name: str, content: bytes, mime: str = "audio/wav"):
    return client.post("/api/sessions/upload", files={"file": (name, content, mime)})


def _assert_nothing_left(storage: StorageManager) -> None:
    """Un rechazo no deja carpetas de sesión ni registros en la base."""
    assert [p for p in storage.storage_dir.iterdir() if p.is_dir()] == []
    assert all(storage.repository.list_by_status(status) == [] for status in SessionStatus)


# ============================================================================
# 1. Análisis real con ffprobe
# ============================================================================


@needs_ffprobe
@pytest.mark.real_ffprobe
def test_valid_wav_is_accepted(client: TestClient, storage: StorageManager) -> None:
    res = _upload(client, "cuatro_minutos.wav", _wav_bytes(240))
    assert res.status_code == 201, res.text
    session_id = res.json()["session_id"]
    assert storage.find_original_audio(session_id).name == "original.wav"
    probe = storage.probe_audio(storage.find_original_audio(session_id))
    assert probe.has_audio and abs(probe.duration_seconds - 240) < 0.1


@needs_ffprobe
@pytest.mark.real_ffprobe
def test_corrupt_file_with_valid_header_is_rejected(client: TestClient, storage: StorageManager) -> None:
    """Pasa la firma (RIFF....WAVE) pero no es audio: solo ffprobe lo detecta."""
    corrupt = b"RIFF" + struct.pack("<I", 9999) + b"WAVE" + b"basura sin formato " * 50
    res = _upload(client, "roto.wav", corrupt)
    assert res.status_code == 400
    assert res.json() == {
        "detail": "No pudimos leer este archivo. Prueba exportarlo como MP3 o WAV.",
        "code": "unreadable_audio",
    }
    _assert_nothing_left(storage)


@needs_ffprobe
@pytest.mark.real_ffprobe
def test_file_longer_than_the_limit_is_rejected(
    client: TestClient, storage: StorageManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "max_duration_seconds", 900)
    res = _upload(client, "larga.wav", _wav_bytes(901))
    assert res.status_code == 400
    assert res.json()["detail"] == "La canción dura 15:01 min y el máximo es de 15:00 min."
    _assert_nothing_left(storage)


@needs_ffprobe
@pytest.mark.real_ffprobe
def test_empty_audio_is_rejected(client: TestClient, storage: StorageManager) -> None:
    """Un WAV sin muestras: ffprobe ve la pista de audio pero no informa duración."""
    res = _upload(client, "vacio.wav", _wav_bytes(0))
    assert res.status_code == 400
    assert "duración" in res.json()["detail"]
    _assert_nothing_left(storage)


@pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
                    reason="ffmpeg/ffprobe no están instalados")
@pytest.mark.real_ffprobe
def test_file_without_audio_stream_is_rejected(
    client: TestClient, storage: StorageManager, tmp_path: Path
) -> None:
    """Un MP4 solo con vídeo, con extensión .m4a: la firma (ftyp) es válida, pero no hay audio."""
    video_only = tmp_path / "solo_video.m4a"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=16x16:d=1",
         "-an", "-c:v", "mpeg4", "-f", "mp4", str(video_only)],
        check=True, timeout=60,
    )
    content = video_only.read_bytes()
    video_only.unlink()  # tmp_path es también storage_dir: que no cuente como sesión
    res = _upload(client, "solo_video.m4a", content, "audio/mp4")
    assert res.status_code == 400
    assert res.json()["detail"] == "El archivo no contiene ninguna pista de audio."
    _assert_nothing_left(storage)


@pytest.mark.real_ffprobe
def test_text_file_named_mp3_is_rejected_instantly(client: TestClient, storage: StorageManager) -> None:
    """Criterio de aceptación: un .mp3 que es texto se rechaza ya en la firma, antes de guardarlo."""
    started = time.perf_counter()
    res = _upload(client, "cancion.mp3", "Esto es un texto, no una canción.\n".encode() * 20, "audio/mpeg")
    assert res.status_code == 400
    assert res.json()["detail"] == "El contenido del archivo no corresponde a un archivo .MP3 válido."
    assert time.perf_counter() - started < 1.0
    _assert_nothing_left(storage)


# ============================================================================
# 2. Sin ffprobe, duración desconocida y disco lleno
# ============================================================================


def test_validation_is_skipped_when_ffprobe_is_missing(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr("backend.storage_manager.ffprobe_available", lambda: False)

    def must_not_run(self, path):
        raise AssertionError("sin ffprobe no se debe analizar")

    monkeypatch.setattr(StorageManager, "probe_audio", must_not_run)
    with caplog.at_level("WARNING", logger="backend.storage_manager"):
        res = _upload(client, "sin_ffmpeg.mp3", b"ID3\x04\x00\x00\x00\x00\x00\x00datos", "audio/mpeg")
    assert res.status_code == 201
    assert "ffprobe no está instalado" in caplog.text


@pytest.mark.parametrize("duration, accepted", [(None, False), (0.0, False), (0.1, True), (900.0, True), (900.5, False)])
def test_duration_rules(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, duration, accepted: bool
) -> None:
    """Sin duración no se puede aplicar el límite: se rechaza. Los bordes 0 s y 15:00 incluidos."""
    monkeypatch.setattr(settings, "max_duration_seconds", 900)
    monkeypatch.setattr(StorageManager, "probe_audio", lambda self, path: AudioProbe(True, duration))
    res = _upload(client, "duracion.mp3", b"ID3\x04\x00\x00\x00\x00\x00\x00datos", "audio/mpeg")
    assert res.status_code == (201 if accepted else 400), res.text


def test_low_disk_space_returns_507_before_saving_anything(
    client: TestClient, storage: StorageManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_usage = shutil.disk_usage

    def almost_full(path):
        usage = real_usage(path)
        return type(usage)(usage.total, usage.total - 100, 100 * 1024 * 1024)  # 100 MB libres

    monkeypatch.setattr("backend.storage_manager.shutil.disk_usage", almost_full)
    res = _upload(client, "sin_sitio.mp3", b"ID3\x04\x00\x00\x00\x00\x00\x00datos", "audio/mpeg")
    assert res.status_code == 507
    assert res.json() == {"detail": "No queda espacio en disco. Borra proyectos antiguos.", "code": "disk_full"}
    _assert_nothing_left(storage)


def test_health_reports_ffmpeg_availability(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("backend.main.ffprobe_available", lambda: False)
    assert client.get("/health").json()["ffmpeg_available"] is False
    monkeypatch.setattr("backend.main.ffprobe_available", lambda: True)
    assert client.get("/health").json()["ffmpeg_available"] is True


# ============================================================================
# 3. Límite de tamaño aplicado mientras llega el cuerpo (mejoras 2.5)
# ============================================================================


@pytest.fixture()
def handler_spy(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Registra si el endpoint llegó a ejecutarse (validate_audio_file es lo primero tras el disco)."""
    calls: list[str] = []
    real = StorageManager.ensure_free_disk_space

    def spy(self):
        calls.append("endpoint")
        return real(self)

    monkeypatch.setattr(StorageManager, "ensure_free_disk_space", spy)
    return calls


def test_declared_oversize_body_is_rejected_before_reaching_the_endpoint(
    client: TestClient, storage: StorageManager, monkeypatch: pytest.MonkeyPatch, handler_spy: list[str]
) -> None:
    monkeypatch.setattr(settings, "max_upload_size_bytes", 1024 * 1024)
    res = _upload(client, "grande.wav", b"RIFF\x00\x00\x00\x00WAVE" + b"\x00" * (1200 * 1024))
    assert res.status_code == 413
    assert res.json()["detail"] == "El archivo excede el tamaño máximo permitido de 1MB."
    assert handler_spy == []  # ni siquiera se entró al endpoint
    _assert_nothing_left(storage)


def test_undeclared_oversize_body_is_cut_while_streaming(
    client: TestClient, storage: StorageManager, monkeypatch: pytest.MonkeyPatch, handler_spy: list[str]
) -> None:
    """Sin Content-Length (transferencia por trozos): se corta al pasar el límite, sin leer el resto."""
    monkeypatch.setattr(settings, "max_upload_size_bytes", 1024 * 1024)
    boundary = "limite"
    head = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"grande.wav\"\r\n"
            "Content-Type: audio/wav\r\n\r\n").encode()

    def body():
        yield head + b"RIFF\x00\x00\x00\x00WAVE"
        for _ in range(100):  # 100 × 16 KB = 1,6 MB, por encima de 1 MB + 64 KB de margen
            yield b"\x00" * (16 * 1024)
        yield f"\r\n--{boundary}--\r\n".encode()

    res = client.post(
        "/api/sessions/upload",
        content=body(),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    assert res.status_code == 413
    assert handler_spy == []
    _assert_nothing_left(storage)


def test_declared_oversize_is_answered_without_reading_the_body() -> None:
    """Barrera 1 aislada: con Content-Length excesivo no se llama a receive() ni a la app."""
    import asyncio

    from backend.api.upload_limit import UploadSizeLimitMiddleware

    reads: list[int] = []
    app_calls: list[int] = []
    sent: list[dict] = []

    async def inner_app(scope, receive, send):
        app_calls.append(1)

    async def receive():
        reads.append(1)
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    middleware = UploadSizeLimitMiddleware(inner_app, path="/api/sessions/upload", max_file_bytes=lambda: 1024)
    scope = {
        "type": "http", "method": "POST", "path": "/api/sessions/upload",
        "headers": [(b"content-length", str(10 * 1024 * 1024).encode())],
    }
    asyncio.run(middleware(scope, receive, send))
    assert reads == [] and app_calls == []
    assert sent[0]["status"] == 413
