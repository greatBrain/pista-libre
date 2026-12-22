"""Colas de trabajo en segundo plano: separación (un worker) y descarga por enlace (paso 12).

Por qué la separación tiene un solo worker:
- El Separator de Demucs es un objeto compartido (modelo + callback de progreso).
- PyTorch ya reparte cada separación entre todos los hilos de CPU asignados
  (torch.set_num_threads): dos a la vez solo competirían por los mismos núcleos.

La cola vive en memoria; el estado duradero está en SQLite (queued/processing). Por eso, al
apagar se cancelan los trabajos en espera sin perderlos: siguen como "queued" en la base y
el lifespan los vuelve a encolar en el siguiente arranque.

Cancelar (paso 07): un trabajo en espera se descarta sin llegar a empezar; uno en curso no se
puede interrumpir desde fuera del hilo, así que se marca y la propia tarea consulta la marca en
sus puntos de control (el callback de Demucs, entre segmentos) y se detiene.

La descarga por enlace usa su propia cola (download_queue): es trabajo de red, no de CPU. Si compartiera
la de separación, una canción de 10 min separándose retendría una descarga de segundos, y una conexión
lenta retendría la CPU sin usarla. Con dos colas, la canción B se descarga mientras A se separa.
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


class QueueFullError(Exception):
    """La cola ya tiene max_pending trabajos en espera o en curso: no acepta más por ahora."""


class JobQueue:
    """Cola FIFO por sesión, con `workers` hilos de trabajo, sin duplicados y, opcionalmente, con tope."""

    def __init__(self, name: str = "separation", workers: int = 1, max_pending: Optional[int] = None) -> None:
        self._name = name
        self._workers = max(1, workers)
        # Tope de trabajos en espera o en curso: protege la red y el disco frente a una ráfaga de peticiones
        self._max_pending = max_pending
        self._lock = threading.Lock()
        self._executor: Optional[ThreadPoolExecutor] = None
        self._pending: dict[str, Future] = {}  # en espera o en curso
        self._cancel_requested: set[str] = set()  # en curso, con cancelación pedida

    def submit(self, session_id: str, task: Callable[[str], object]) -> bool:
        """Encola task(session_id). Retorna False si esa sesión ya está en espera o en curso.

        Lanza QueueFullError si la cola tiene tope y está llena."""
        with self._lock:
            if session_id in self._pending:
                return False
            if self._max_pending is not None and len(self._pending) >= self._max_pending:
                raise QueueFullError(f"La cola {self._name} está llena ({self._max_pending})")
            if self._executor is None:
                # Se crea al primer uso: tras un apagado (p. ej. entre tests) vuelve a aceptar trabajos
                self._executor = ThreadPoolExecutor(max_workers=self._workers, thread_name_prefix=self._name)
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
            logger.exception("El trabajo en segundo plano (%s) de %s falló", self._name, session_id)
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


separation_queue = JobQueue("separation")
# Dos descargas a la vez: el ancho de banda se reparte y la tercera espera; tope de 6 entre espera y curso
download_queue = JobQueue("download", workers=2, max_pending=6)
