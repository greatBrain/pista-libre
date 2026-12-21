"""Hilos de PyTorch para Demucs, elegidos según la CPU de la máquina.

Reglas (en este orden):
1. DEMUCS_TORCH_THREADS con un entero positivo: se usa tal cual, hasta el número de núcleos lógicos.
2. Si no, se parte de los núcleos FÍSICOS. Los lógicos de más (Hyper-Threading/SMT) comparten las
   unidades de cálculo y no aceleran la inferencia: en un i7-8565U (4 físicos, 8 lógicos) 4 hilos
   rindieron igual o mejor que 6 y 8 (benchmark del paso 10). PyTorch usa el mismo criterio por defecto.
3. Con más de RESERVE_ABOVE núcleos físicos se deja uno libre para el servidor web, la codificación MP3
   y el sistema; con menos, apartar uno costaría hasta un 25 % de la velocidad de separación.
4. Como máximo MAX_THREADS: más allá, la inferencia apenas escala y solo añade sincronización.

La RAM no entra en la regla: el número de hilos de PyTorch apenas cambia la memoria de una separación.
"""
import logging
import os
from typing import Optional

logger = logging.getLogger(__name__)

RESERVE_ABOVE = 4  # núcleos físicos a partir de los cuales se reserva uno para el resto de la app
MAX_THREADS = 16
FALLBACK_CORES = 4  # si el sistema no informa de sus núcleos


def detect_cores() -> tuple[Optional[int], Optional[int]]:
    """(físicos, lógicos); None si el sistema no lo informa."""
    import psutil

    return psutil.cpu_count(logical=False), psutil.cpu_count(logical=True) or os.cpu_count()


def resolve_torch_threads(override: Optional[str], physical: Optional[int], logical: Optional[int]) -> tuple[int, str]:
    """Hilos para torch.set_num_threads y el motivo, para el log."""
    limit = logical or physical or FALLBACK_CORES
    if override is not None and override.strip():
        try:
            requested = int(override)
        except ValueError:
            requested = 0
        if requested > 0:
            threads = min(requested, limit)
            return threads, f"DEMUCS_TORCH_THREADS={override.strip()}" + (f", limitado a {limit} núcleos lógicos" if threads < requested else "")
        logger.warning("DEMUCS_TORCH_THREADS=%s no es un entero positivo: se eligen los hilos automáticamente", override)

    cores = physical or logical or FALLBACK_CORES
    source = "físicos" if physical else ("lógicos" if logical else "supuestos")
    threads = cores - 1 if cores > RESERVE_ABOVE else cores
    threads = max(1, min(threads, MAX_THREADS))
    reserve = ", 1 reservado para la app" if cores > RESERVE_ABOVE else ""
    return threads, f"automático: {cores} núcleos {source}{reserve}"
