"""Hilos de PyTorch elegidos según la CPU (backend/cpu_threads.py)."""

import logging

import pytest

from backend.cpu_threads import MAX_THREADS, resolve_torch_threads


@pytest.mark.parametrize(
    ("physical", "logical", "expected"),
    [
        (4, 8, 4),  # i7-8565U: los núcleos lógicos de más no cuentan
        (2, 4, 2),
        (1, 1, 1),
        (6, 12, 5),  # más de 4 físicos: uno queda para el servidor y la codificación
        (8, 16, 7),
        (64, 128, MAX_THREADS),
        (None, 8, 7),  # sin dato de físicos: se usan los lógicos
        (None, None, 4),  # sin ningún dato
    ],
)
def test_automatic_threads_follow_physical_cores(physical, logical, expected) -> None:
    threads, reason = resolve_torch_threads(None, physical, logical)
    assert threads == expected
    assert reason.startswith("automático")


def test_override_wins_but_never_exceeds_logical_cores() -> None:
    assert resolve_torch_threads("3", 4, 8) == (3, "DEMUCS_TORCH_THREADS=3")
    threads, reason = resolve_torch_threads("32", 4, 8)
    assert threads == 8 and "limitado" in reason


@pytest.mark.parametrize("value", ["", "  ", "0", "-2", "seis"])
def test_invalid_override_falls_back_to_automatic(value: str, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="backend.cpu_threads"):
        threads, reason = resolve_torch_threads(value, 4, 8)
    assert (threads, reason.startswith("automático")) == (4, True)
    assert ("DEMUCS_TORCH_THREADS" in caplog.text) == bool(value.strip())
