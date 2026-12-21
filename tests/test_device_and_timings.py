"""Paso 10: elegir el dispositivo de Demucs (DEMUCS_DEVICE) y desglosar los tiempos de cada separación."""

import importlib.util
import logging
import re
import time
from pathlib import Path

import pytest

from backend.audio_service import AudioService, resolve_device
from backend.config import PROFILES, ProfileKey, settings
from backend.storage_manager import StorageManager


# --- Dispositivo ---------------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("setting", "cuda_available", "expected"),
    [
        ("auto", True, "cuda"),
        ("auto", False, "cpu"),
        ("cpu", True, "cpu"),
        ("cuda", True, "cuda"),
        ("CUDA", True, "cuda"),
    ],
)
def test_resolve_device(setting: str, cuda_available: bool, expected: str) -> None:
    assert resolve_device(setting, cuda_available) == expected


def test_cuda_requested_without_cuda_falls_back_to_cpu_and_says_why(caplog: pytest.LogCaptureFixture) -> None:
    """Pedir cuda sin GPU (o con el PyTorch solo-CPU) no puede dejar la app sin separar: se usa la CPU y se avisa."""
    with caplog.at_level(logging.WARNING, logger="backend.audio_service"):
        assert resolve_device("cuda", False) == "cpu"
    assert "DEMUCS_DEVICE=cuda" in caplog.text


def test_unknown_device_value_behaves_like_auto(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="backend.audio_service"):
        assert resolve_device("gpu", False) == "cpu"
    assert "gpu" in caplog.text


def test_default_device_setting_is_auto() -> None:
    """Sin DEMUCS_DEVICE la app funciona como antes: en esta instalación (PyTorch +cpu), auto = cpu."""
    assert settings.demucs_device == "auto"


class _RecordingSeparator:
    """Doble de demucs.api.Separator: guarda con qué argumentos se creó."""

    created: list[dict] = []

    def __init__(self, **kwargs) -> None:
        _RecordingSeparator.created.append(kwargs)
        self.model = object()


@pytest.mark.parametrize(("cuda_available", "device", "optimized"), [(False, "cpu", True), (True, "cuda", False)])
def test_separator_gets_the_device_and_cpu_only_optimizations(
    monkeypatch: pytest.MonkeyPatch, cuda_available: bool, device: str, optimized: bool
) -> None:
    import demucs.api
    import torch

    _RecordingSeparator.created = []
    optimize_calls: list[object] = []
    monkeypatch.setattr(demucs.api, "Separator", _RecordingSeparator)
    monkeypatch.setattr(torch.cuda, "is_available", lambda: cuda_available)
    monkeypatch.setattr(AudioService, "_separator_cache", {})
    monkeypatch.setattr(AudioService, "_device", "cpu")  # _get_separator lo cambia: que no se filtre a otros tests
    monkeypatch.setattr(AudioService, "_optimize_loaded_model", staticmethod(optimize_calls.append))
    monkeypatch.setattr(AudioService, "_install_cancel_hooks", staticmethod(lambda model: 0))
    monkeypatch.setattr(settings, "demucs_device", "auto")

    AudioService._get_separator()

    assert _RecordingSeparator.created[0]["device"] == device
    # Las reescrituras de capas son para OneDNN (CPU); en GPU no aportan y cambian el modelo sin motivo
    assert bool(optimize_calls) is optimized


# --- Desglose de tiempos -----------------------------------------------------------------------------

class _TimedSeparator:
    """Separator doble: 'decodifica' 50 ms antes del primer evento de Demucs e 'infiere' 50 ms después."""

    samplerate = 44100

    def update_parameter(self, callback=None, **kwargs) -> None:
        self.callback = callback

    def separate_audio_file(self, input_file: Path):
        import torch

        time.sleep(0.05)
        event = {"segment_offset": 0, "audio_length": 100, "models": 1, "model_idx_in_bag": 0, "shift_idx": 0}
        self.callback({"state": "start", **event})
        time.sleep(0.05)
        self.callback({"state": "end", **event})
        wav = torch.zeros((2, 2 * self.samplerate), dtype=torch.float32)  # 2 s de audio
        return wav, {name: wav for name in AudioService.EXPECTED_STEMS}


def test_engine_logs_the_time_breakdown_and_rtf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """El log de cada separación dice dónde se va el tiempo (carga, decodificación, inferencia, codificación)
    y el RTF (segundos de proceso por segundo de audio), no solo el total."""
    service = AudioService(storage_manager=StorageManager(storage_dir=tmp_path))
    monkeypatch.setattr(AudioService, "_get_separator", classmethod(lambda cls, profile=None: _TimedSeparator()))
    monkeypatch.setattr(AudioService, "_segment_samples", staticmethod(lambda sep, profile: 100))
    (tmp_path / "stems").mkdir()

    with caplog.at_level(logging.INFO, logger="backend.audio_service"):
        duration, seconds = service._run_demucs_engine(
            "sesion", tmp_path / "original.mp3", tmp_path / "stems", PROFILES[ProfileKey.FAST]
        )

    assert duration == pytest.approx(2.0)
    assert seconds >= 0.1  # decodificación + inferencia + codificación, sin la carga del modelo
    match = re.search(
        r"carga del modelo (\d+\.\d+)s, decodificación (\d+\.\d+)s, inferencia (\d+\.\d+)s, "
        r"codificación (\d+\.\d+)s, total (\d+\.\d+)s; audio 2\.0s, RTF (\d+\.\d+) \(cpu, \d+ hilos\)",
        caplog.text,
    )
    assert match, caplog.text
    load, decode, infer, encode, total, rtf = map(float, match.groups())
    assert decode >= 0.04 and infer >= 0.04
    assert total >= load + decode + infer + encode - 0.01
    assert rtf == pytest.approx(total / 2.0, abs=0.01)


# --- Script de medición ------------------------------------------------------------------------------

def _load_bench():
    path = Path(__file__).resolve().parents[1] / "scripts" / "bench.py"
    spec = importlib.util.spec_from_file_location("bench", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_bench_takes_a_centered_clip_of_a_full_song() -> None:
    """Una canción completa se mide con 60 s del centro (el inicio suele ser una intro poco representativa)."""
    bench = _load_bench()
    assert bench.clip_bounds(total=300 * 10, samplerate=10, seconds=60) == (1200, 1800)
    assert bench.clip_bounds(total=30 * 10, samplerate=10, seconds=60) == (0, 300)  # más corta: entera
