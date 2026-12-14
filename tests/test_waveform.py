"""Formas de onda de la sala de ensayo: cálculo de picos con FFmpeg, caché junto a las pistas y ruta HTTP."""
import math
import os
import shutil
import struct
import wave
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import waveform
from backend.api.deps import get_audio_service, get_storage_manager
from backend.audio_service import AudioService
from backend.config import settings
from backend.main import app
from backend.storage_manager import StorageManager

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg no está instalado")

MOCK_MP3 = b"ID3\x04\x00\x00\x00\x00\x00\x00Pista Libre waveform"


def _write_wav(path: Path, seconds_silence: float, seconds_tone: float, amplitude: float, rate: int = 8000) -> None:
    """WAV mono de 16 bits: primero silencio y luego un seno de la amplitud dada (0..1)."""
    frames = [0] * int(seconds_silence * rate)
    frames += [int(amplitude * 32767 * math.sin(2 * math.pi * 220 * i / rate)) for i in range(int(seconds_tone * rate))]
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(struct.pack(f"<{len(frames)}h", *frames))


@needs_ffmpeg
def test_compute_peaks_follows_the_amplitude_of_the_audio(tmp_path: Path) -> None:
    audio = tmp_path / "tono.wav"
    _write_wav(audio, seconds_silence=1.0, seconds_tone=1.0, amplitude=0.5)

    peaks = waveform.compute_peaks(audio, count=100)

    assert len(peaks) == 100
    assert max(peaks[:45]) < 0.01  # primera mitad: silencio
    assert all(0.45 <= p <= 0.55 for p in peaks[55:])  # segunda mitad: seno de amplitud 0,5


@needs_ffmpeg
def test_compute_peaks_rejects_a_file_that_is_not_audio(tmp_path: Path) -> None:
    bogus = tmp_path / "vocals.mp3"
    bogus.write_bytes(MOCK_MP3)
    with pytest.raises(waveform.WaveformError):
        waveform.compute_peaks(bogus)


def _fake_stems(stems_dir: Path) -> None:
    stems_dir.mkdir(parents=True)
    for key in waveform.STEM_KEYS:
        (stems_dir / f"{key}.mp3").write_bytes(MOCK_MP3 + key.encode())


def test_peaks_are_cached_beside_the_stems_until_the_stems_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stems_dir = tmp_path / "stems"
    _fake_stems(stems_dir)
    calls: list[str] = []

    def fake_compute(path: Path, count: int = waveform.PEAK_COUNT, timeout: float = 60.0) -> list[float]:
        calls.append(path.stem)
        return [0.25, 0.5]

    monkeypatch.setattr(waveform, "compute_peaks", fake_compute)
    monkeypatch.setattr(waveform, "ffmpeg_available", lambda: True)

    first = waveform.load_or_compute(stems_dir)
    assert first == {key: [0.25, 0.5] for key in waveform.STEM_KEYS}
    assert sorted(calls) == sorted(waveform.STEM_KEYS)
    assert (stems_dir / waveform.CACHE_NAME).is_file()
    assert not list(stems_dir.glob("*.tmp"))

    calls.clear()
    assert waveform.load_or_compute(stems_dir) == first
    assert calls == []  # segunda vez, desde la caché

    # Una nueva separación reescribe las pistas: la caché deja de valer
    (stems_dir / "bass.mp3").write_bytes(MOCK_MP3 + b" nueva toma")
    os.utime(stems_dir / "bass.mp3", ns=(1, 1))
    waveform.load_or_compute(stems_dir)
    assert sorted(calls) == sorted(waveform.STEM_KEYS)


def test_without_ffmpeg_and_without_cache_there_is_no_waveform(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stems_dir = tmp_path / "stems"
    _fake_stems(stems_dir)
    monkeypatch.setattr(waveform, "ffmpeg_available", lambda: False)
    with pytest.raises(waveform.WaveformError):
        waveform.load_or_compute(stems_dir)


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "mock_demucs", True)
    storage = StorageManager(storage_dir=tmp_path)
    app.dependency_overrides[get_storage_manager] = lambda: storage
    app.dependency_overrides[get_audio_service] = lambda: AudioService(storage_manager=storage)
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def _upload(client: TestClient) -> str:
    res = client.post("/api/sessions/upload", files={"file": ("tema.mp3", MOCK_MP3, "audio/mpeg")})
    assert res.status_code == 201
    return res.json()["session_id"]


def test_waveform_route_status_codes(client: TestClient, separate_and_wait, monkeypatch: pytest.MonkeyPatch) -> None:
    assert client.get("/api/sessions/no-existe/waveform").status_code == 404

    session_id = _upload(client)
    assert client.get(f"/api/sessions/{session_id}/waveform").status_code == 409  # aún sin pistas

    separate_and_wait(client, session_id)
    # Las pistas simuladas no son audio: sin forma de onda, pero sin romper la sala
    monkeypatch.setattr(waveform, "ffmpeg_available", lambda: True)
    monkeypatch.setattr(waveform, "compute_peaks", lambda *a, **k: (_ for _ in ()).throw(waveform.WaveformError("x")))
    assert client.get(f"/api/sessions/{session_id}/waveform").status_code == 503

    monkeypatch.setattr(waveform, "compute_peaks", lambda *a, **k: [0.1, 0.9])
    res = client.get(f"/api/sessions/{session_id}/waveform")
    assert res.status_code == 200
    assert res.json() == {"peaks": {key: [0.1, 0.9] for key in waveform.STEM_KEYS}}
