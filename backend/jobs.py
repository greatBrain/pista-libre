"""Cola de separación en segundo plano: un solo worker, una canción cada vez.

Por qué un solo worker:
- El Separator de Demucs es un objeto compartido (modelo + callback de progreso).
- PyTorch ya reparte cada separación entre todos los hilos de CPU asignados
  (torch.set_num_threads): dos a la vez solo competirían por los mismos núcleos.

La cola vive en memoria; el estado duradero está en SQLite (queued/processing). Por eso, al
apagar se cancelan los trabajos en espera sin perderlos: siguen como "queued" en la base y
el lifespan los vuelve a encolar en el siguiente arranque.

Cancelar (paso 07): un trabajo en espera se descarta sin llegar a empezar; uno en curso no se
puede interrumpir desde fuera del hilo, así que se marca y la propia tarea consulta la marca en
sus puntos de control (el callback de Demucs, entre segmentos) y se detiene.
"""
import logging
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from enum import Enum
from typing import Callable, Optional

logger = logging.getLogger(__name__)


class CancelOutcome(Enum):
    DISCARDED = "discarded"  # estaba en espera: no llegará a ejecutarse
    REQUESTED = "requested"  # está en curso: se detendrá en su próximo punto de control
    NOT_PENDING = "not_pending"  # no estaba en la cola: no hay nada que cancelar


class SeparationQueue:
    """Cola FIFO de separaciones con un único hilo de trabajo y sin duplicados."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._executor: Optional[ThreadPoolExecutor] = None
        self._pending: dict[str, Future] = {}  # en espera o en curso
        self._cancel_requested: set[str] = set()  # en curso, con cancelación pedida

    def submit(self, session_id: str, task: Callable[[str], object]) -> bool:
        """Encola task(session_id). Retorna False si esa sesión ya está en espera o en curso."""
        with self._lock:
            if session_id in self._pending:
                return False
            if self._executor is None:
                # Se crea al primer uso: tras un apagado (p. ej. entre tests) vuelve a aceptar trabajos
                self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="separation")
            self._pending[session_id] = self._executor.submit(self._run, session_id, task)
            return True

    def is_pending(self, session_id: str) -> bool:
        with self._lock:
            return session_id in self._pending

    def cancel(self, session_id: str) -> CancelOutcome:
        """Descarta el trabajo si aún espera; si ya está en curso, marca su cancelación."""
        with self._lock:
            future = self._pending.get(session_id)
            if future is None:
                return CancelOutcome.NOT_PENDING
            if future.cancel():  # solo funciona si todavía no empezó
                self._pending.pop(session_id, None)
                return CancelOutcome.DISCARDED
            self._cancel_requested.add(session_id)
            return CancelOutcome.REQUESTED

    def is_cancel_requested(self, session_id: str) -> bool:
        with self._lock:
            return session_id in self._cancel_requested

    def _run(self, session_id: str, task: Callable[[str], object]) -> None:
        try:
            task(session_id)
        except Exception:
            # Un hilo de fondo no tiene a quién propagar el error: la tarea ya dejó la sesión en
            # estado "error"; aquí solo queda registrarlo para no perderlo en silencio
            logger.exception("La separación en segundo plano de %s falló", session_id)
        finally:
            with self._lock:
                self._pending.pop(session_id, None)
                # La marca es de esta ejecución: una nueva petición de la misma sesión empieza limpia
                self._cancel_requested.discard(session_id)

    def shutdown(self) -> None:
        """Cancela lo que está en espera y deja de aceptar trabajo en este ejecutor.

        No espera a la separación en curso (puede durar minutos): Python la termina antes de salir.
        """
        with self._lock:
            executor, self._executor = self._executor, None
            for session_id, future in list(self._pending.items()):
                if future.cancel():
                    self._pending.pop(session_id, None)
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)


separation_queue = SeparationQueue()
