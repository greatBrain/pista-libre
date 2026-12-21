"""Servicio de procesamiento y separación de audio para Pista Libre.

Responsabilidad:
- Orquestar la separación en 4 stems (vocals, drums, bass, other).
- Ejecutar Demucs en memoria (In-Process Singleton) eliminando el arranque de subprocesos
  y la recarga repetida de pesos desde disco.
- Optimizar algebraicamente el grafo de inferencia en CPU:
  1. Reemplazo exacto (sub-pixel) de ConvTranspose1d/2d por convoluciones de paso 1 aceleradas
     por Intel OneDNN (aten::mkldnn_convolution), eliminando el cuello de botella col2im.
  2. Fusión de escalado residual (LayerScale) dentro de GroupNorm en bloques DConv.
  3. Desactivación de números subnormales IEEE 754 (flush-to-zero) en DSP de audio.
- Codificar los 4 stems a MP3 en paralelo en una carpeta temporal (stems.tmp/) y publicarlos
  de una vez en stems/ solo cuando están completos (escritura atómica).
- Ofrecer un modo simulado (mock) para pruebas automatizadas y desarrollo veloz.
"""
from concurrent.futures import ThreadPoolExecutor, as_completed
import logging
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

from backend.config import PROFILES, ProfileKey, SeparationProfile, settings
from backend.errors import humanize_error
from backend.jobs import CancelOutcome, separation_queue
from backend.model_cache import weights_cached
from backend.progress import SEPARATING_SHARE, Phase, demucs_fraction, progress_registry
from backend.schemas import SessionResponse, SessionStatus, StemsInfo
from backend.storage_manager import SessionNotFoundError, StorageError, StorageManager

logger = logging.getLogger(__name__)


class AudioProcessingError(StorageError):
    """Lanzada cuando la separación o procesamiento de audio falla."""
    ...


class NothingToCancelError(StorageError):
    """La sesión no está en la cola ni separándose: no hay nada que cancelar."""
    ...


class SeparationCancelled(KeyboardInterrupt):
    """Detiene una separación en curso desde sus puntos de control.

    Hereda de KeyboardInterrupt porque es el mecanismo que documenta demucs.api ("To abort the
    separation, raise KeyboardInterrupt" dentro del callback): demucs.apply la deja pasar y cancela
    los segmentos pendientes. Al ser una clase propia, se captura solo esta: un Ctrl+C real no se
    confunde con una cancelación del usuario. Como no es Exception, ningún "except Exception" del
    camino la convierte en un error.
    """


DEVICES = ("auto", "cpu", "cuda")


def resolve_device(setting: str, cuda_available: bool) -> str:
    """Dispositivo para Demucs según DEMUCS_DEVICE. Siempre devuelve uno usable: si se pide cuda y PyTorch no
    ve ninguna GPU (p. ej. con el PyTorch +cpu), se usa la CPU y se avisa, en vez de que cada separación falle."""
    choice = setting.strip().lower()
    if choice not in DEVICES:
        logger.warning("DEMUCS_DEVICE=%s no es válido (auto, cpu o cuda): se usa auto", setting)
        choice = "auto"
    if choice == "cpu":
        return "cpu"
    if cuda_available:
        return "cuda"
    if choice == "cuda":
        logger.warning(
            "DEMUCS_DEVICE=cuda, pero PyTorch no ve ninguna GPU CUDA: se usa la CPU "
            "(para usar la GPU hay que instalar el PyTorch con CUDA; ver README)"
        )
    return "cpu"


class AudioService:
    """Encapsula operaciones de separación de audio manteniendo los endpoints desacoplados."""

    EXPECTED_STEMS: tuple[str, ...] = ("vocals", "drums", "bass", "other")
    _separator_cache: dict[str, Any] = {}
    _separator_lock = threading.Lock()
    _device: str = "cpu"  # en el que se cargó el modelo (resolve_device), para el log de tiempos
    # El Separator es único y su callback de progreso es estado compartido: registrar el callback,
    # inferir y retirarlo debe ser exclusivo, o el progreso de una canción acabaría en otra.
    # La cola (backend/jobs.py) ya serializa las separaciones; este lock garantiza lo mismo frente
    # al calentamiento de la precarga y a llamadas directas a separate_tracks.
    _inference_lock = threading.Lock()
    # Comprobación de cancelación de la separación en curso, consultada por los hooks del modelo
    # (ver _install_cancel_hooks). Solo se asigna con _inference_lock tomado; None = nada que vigilar
    _active_cancel_check: Optional[Callable[[], None]] = None

    def __init__(self, storage_manager: StorageManager) -> None:
        self.storage = storage_manager

    def enqueue_separation(self, session_id: str, profile: Optional[ProfileKey] = None) -> SessionResponse:
        """Punto de entrada de POST /separate: resuelve al instante lo que se puede y encola el resto.

        - Ya separada, o duplicada por SHA-256 de otra ya separada con el mismo perfil: retorna esa
          sesión (READY).
        - Ya en la cola o en curso: retorna su estado actual, sin encolarla dos veces.
        - En otro caso: la marca QUEUED, la encola y la retorna.
        `profile` (None = el que ya tiene la sesión) solo se aplica a una sesión que está por separar.
        """
        if not separation_queue.is_pending(session_id):
            self._choose_profile(session_id, profile)
        finished = self._resolve_without_separating(session_id)
        if finished is not None:
            return finished

        if separation_queue.is_pending(session_id):
            return self.storage.get_session(session_id)

        queued = self.storage.update_session(session_id, status=SessionStatus.QUEUED)
        self.storage.repository.set_attempts(session_id, 0)  # nueva petición del usuario
        separation_queue.submit(session_id, self.run_queued_separation)
        return queued

    def cancel_separation(self, session_id: str) -> SessionResponse:
        """Punto de entrada de POST /cancel.

        - En espera: se descarta y la sesión vuelve a PENDING al instante.
        - En curso: se marca; la separación se detiene en su próximo punto de control (en Demucs,
          al terminar el segmento actual) y la propia tarea deja la sesión en PENDING.
        Lanza SessionNotFoundError si no existe y NothingToCancelError si no se está separando.
        """
        session = self.storage.get_session(session_id)
        outcome = separation_queue.cancel(session_id)
        if outcome is CancelOutcome.DISCARDED:
            logger.info(f"Separación de {session_id} cancelada antes de empezar")
            return self.storage.update_session(session_id, status=SessionStatus.PENDING)
        if outcome is CancelOutcome.REQUESTED:
            logger.info(f"Cancelación pedida para la separación en curso de {session_id}")
            return session
        raise NothingToCancelError(f"La sesión '{session_id}' no tiene una separación en curso.")

    @staticmethod
    def _raise_if_cancelled(session_id: str) -> None:
        """Punto de control: corta la separación si el usuario la canceló."""
        if separation_queue.is_cancel_requested(session_id):
            raise SeparationCancelled()

    def run_queued_separation(self, session_id: str) -> None:
        """Tarea del worker de la cola. No deduplica: la sesión puede estar consultándose desde el
        navegador, y descartarla la haría desaparecer (404) a mitad de la espera."""
        try:
            session = self.storage.get_session(session_id)
        except SessionNotFoundError:
            logger.info(f"La sesión {session_id} se eliminó mientras esperaba en la cola; se omite")
            return
        if session.status == SessionStatus.READY and self.storage.has_complete_stems(session_id):
            return
        try:
            self._run_separation(session_id)
        except AudioProcessingError:
            # Ya registrado con su traza y guardado en la sesión: que el worker no lo repita
            pass

    def separate_tracks(self, session_id: str, profile: Optional[ProfileKey] = None) -> SessionResponse:
        """Separación síncrona completa: reutiliza la caché SHA-256 o separa en este mismo hilo."""
        self._choose_profile(session_id, profile)
        finished = self._resolve_without_separating(session_id)
        if finished is not None:
            return finished
        return self._run_separation(session_id)

    def _choose_profile(self, session_id: str, profile: Optional[ProfileKey]) -> None:
        """Una sesión ya separada conserva su perfil: sus pistas son de ese perfil."""
        if profile is None:
            return
        session = self.storage.get_session(session_id)
        if session.profile is not profile and not (
            session.status == SessionStatus.READY and self.storage.has_complete_stems(session_id)
        ):
            self.storage.repository.set_profile(session_id, profile)

    def _input_audio(self, session: SessionResponse) -> Path:
        input_audio = (
            self.storage.storage_dir / session.session_id
            / f"original{Path(session.original_filename).suffix.lower()}"
        )
        if not input_audio.is_file():
            raise AudioProcessingError(
                f"El archivo original de la sesión '{session.session_id}' no existe en disco."
            )
        return input_audio

    def _resolve_without_separating(self, session_id: str) -> Optional[SessionResponse]:
        """Retorna la sesión final si no hace falta separar (ya lista o duplicada); si no, None."""
        session = self.storage.get_session(session_id)
        self._input_audio(session)

        # 0. Idempotencia: una sesión ya separada no se vuelve a procesar
        if session.status == SessionStatus.READY and self.storage.has_complete_stems(session_id):
            return session

        # 1. Deduplicación instantánea por SHA-256: si esta misma canción ya fue separada antes con
        # el mismo perfil, se devuelve la sesión existente (con OTRO session_id) y se descarta la recién subida.
        existing_session = self.storage.reuse_existing_session(session_id)
        if existing_session is not None:
            logger.info(
                f"Audio duplicado: la sesión {session_id} se descarta y se reutiliza "
                f"{existing_session.session_id} (caché SHA-256)"
            )
            return existing_session
        return None

    def _run_separation(self, session_id: str) -> SessionResponse:
        """Separa la sesión con Demucs (o el modo simulado) y publica sus 4 stems."""
        session = self.storage.get_session(session_id)
        profile = PROFILES[session.profile]
        session_dir = self.storage.storage_dir / session_id

        # 2. Marcar estado como PROCESSING e iniciar separación. El contador de intentos permite,
        # al arrancar, no reencolar indefinidamente una canción que tumba el proceso
        self.storage.update_session(session_id, status=SessionStatus.PROCESSING)
        self.storage.repository.increment_attempts(session_id)
        logger.info(
            f"Iniciando separación para {session_id} "
            f"(perfil {profile.key.value}: {profile.model} | Mock: {settings.mock_demucs})"
        )

        # Las pistas se escriben en stems.tmp/ y solo se publican en stems/ si las 4 están completas:
        # un corte a mitad nunca deja una carpeta stems/ incompleta que parezca lista.
        stems_dir = session_dir / "stems"
        tmp_dir = session_dir / "stems.tmp"
        try:
            # Dentro del try: si el original desapareció mientras esperaba en la cola, la sesión
            # debe quedar en ERROR, no atascada en PROCESSING
            input_audio = self._input_audio(session)
            self._raise_if_cancelled(session_id)
            shutil.rmtree(tmp_dir, ignore_errors=True)  # restos de un intento anterior
            tmp_dir.mkdir(parents=True)
            duration_seconds = separation_seconds = None
            if settings.mock_demucs:
                self._run_mock_separation(session_id, tmp_dir)
            else:
                duration_seconds, separation_seconds = self._run_demucs_engine(
                    session_id, input_audio, tmp_dir, profile
                )
            # Último punto de control: una cancelación pedida durante la codificación MP3 (donde
            # Demucs ya no llama al callback) también se respeta, antes de publicar nada
            self._raise_if_cancelled(session_id)
            self._publish_stems(tmp_dir, stems_dir)

            updated_session = self.storage.update_session(
                session_id,
                status=SessionStatus.READY,
                stems=StemsInfo.for_session(session_id),
                duration_seconds=duration_seconds,
                separation_seconds=separation_seconds,
            )
            logger.info(f"Separación completada exitosamente para la sesión {session_id}")
            return updated_session
        except SeparationCancelled:
            # No es un error: la sesión vuelve a "pending", lista para separarse otra vez.
            # stems.tmp/ se borra ANTES de anunciar "pending": quien vea ese estado y reintente no
            # encuentra restos. stems/ (si existía de antes) no se tocó
            shutil.rmtree(tmp_dir, ignore_errors=True)
            logger.info(f"Separación de {session_id} cancelada por el usuario")
            return self.storage.update_session(session_id, status=SessionStatus.PENDING)
        except Exception as exc:
            # Al log, la traza completa; a la sesión (lo que verá el usuario), solo el mensaje
            # traducido y su código (backend/errors.py)
            code, message = humanize_error(exc)
            logger.exception(f"La separación de {session_id} falló ({code.value})")
            self.storage.update_session(
                session_id,
                status=SessionStatus.ERROR,
                error_message=message,
                error_code=code.value,
            )
            raise AudioProcessingError(message, code=code.value) from exc
        finally:
            # Tras publicar, stems.tmp/ ya no existe; si algo falló, se descarta lo escrito a medias
            shutil.rmtree(tmp_dir, ignore_errors=True)
            # Terminada (bien o mal), el estado lo da la sesión: el progreso en memoria ya no aplica
            progress_registry.clear(session_id)

    def _publish_stems(self, tmp_dir: Path, stems_dir: Path) -> None:
        """Sustituye stems/ por stems.tmp/ de una vez, solo si las 4 pistas existen y no están vacías.

        El stems/ anterior se aparta primero a stems.old/ (si está bloqueado, p. ej. sirviéndose en
        Windows, el rename falla y stems/ queda intacto). Path.replace en el mismo disco es atómico.
        """
        incomplete = [
            name for name in self.EXPECTED_STEMS
            if not (tmp_dir / f"{name}.mp3").is_file() or (tmp_dir / f"{name}.mp3").stat().st_size == 0
        ]
        if incomplete:
            raise AudioProcessingError(f"Pistas incompletas tras la separación: {', '.join(incomplete)}")

        old_dir = stems_dir.with_name("stems.old")
        shutil.rmtree(old_dir, ignore_errors=True)
        if stems_dir.exists():
            stems_dir.replace(old_dir)
        tmp_dir.replace(stems_dir)
        shutil.rmtree(old_dir, ignore_errors=True)

    def _run_mock_separation(self, session_id: str, stems_dir: Path) -> None:
        """Genera stems de prueba para validación rápida del flujo, con progreso simulado en 4 pasos.

        Cada paso es un punto de control, como el callback de Demucs entre segmentos.
        """
        for step in range(1, 5):
            time.sleep(0.0125)
            self._raise_if_cancelled(session_id)
            progress_registry.set(session_id, SEPARATING_SHARE * step / 4, Phase.SEPARATING)
        dummy_mp3 = b"ID3\x04\x00\x00\x00\x00\x00\x00Pista Libre Stem Mock"
        for done, stem_name in enumerate(self.EXPECTED_STEMS, start=1):
            (stems_dir / f"{stem_name}.mp3").write_bytes(dummy_mp3)
            self._report_encoding(session_id, done)

    def _report_encoding(self, session_id: str, stems_done: int) -> None:
        """Avance durante la codificación MP3: el tramo final, tras la inferencia."""
        share = SEPARATING_SHARE + (1.0 - SEPARATING_SHARE) * stems_done / len(self.EXPECTED_STEMS)
        progress_registry.set(session_id, share, Phase.ENCODING)

    @staticmethod
    def _optimize_loaded_model(bag_or_model: Any) -> None:
        """Aplica optimizaciones algebraicas exactas sobre el modelo Demucs para inferencia en CPU."""
        import torch
        import torch.nn as nn
        import torch.nn.functional as F

        class _FastConvTranspose2d(nn.Module):
            """Reformula ConvTranspose2d(k=2*s, s) como Conv2d(k=2, s=1) acelerada por OneDNN."""

            def __init__(self, conv_tr: nn.ConvTranspose2d) -> None:
                super().__init__()
                chin, chout, kh, kw = conv_tr.weight.shape
                sh, sw = conv_tr.stride
                self.chout = chout
                self.sh = sh
                w = (
                    conv_tr.weight.data.view(chin, chout, 2, sh, 1)
                    .flip(2)
                    .permute(1, 3, 0, 2, 4)
                    .reshape(chout * sh, chin, 2, 1)
                    .contiguous()
                )
                b = conv_tr.bias.data.repeat_interleave(sh).contiguous()
                self.register_buffer("weight", w)
                self.register_buffer("bias", b)

            def forward(self, x: torch.Tensor) -> torch.Tensor:
                B, _, Fr, T = x.shape
                y = F.conv2d(x, self.weight, self.bias, stride=1, padding=(1, 0))
                return (
                    y.view(B, self.chout, self.sh, Fr + 1, T)
                    .permute(0, 1, 3, 2, 4)
                    .reshape(B, self.chout, (Fr + 1) * self.sh, T)
                )

        class _FastConvTranspose1d(nn.Module):
            """Reformula ConvTranspose1d(k=2*s, s) como Conv1d(k=2, s=1) acelerada por OneDNN."""

            def __init__(self, conv_tr: nn.ConvTranspose1d) -> None:
                super().__init__()
                chin, chout, k = conv_tr.weight.shape
                s = conv_tr.stride[0]
                self.chout = chout
                self.s = s
                w = (
                    conv_tr.weight.data.view(chin, chout, 2, s)
                    .flip(2)
                    .permute(1, 3, 0, 2)
                    .reshape(chout * s, chin, 2)
                    .contiguous()
                )
                b = conv_tr.bias.data.repeat_interleave(s).contiguous()
                self.register_buffer("weight", w)
                self.register_buffer("bias", b)

            def forward(self, x: torch.Tensor) -> torch.Tensor:
                B, _, L = x.shape
                y = F.conv1d(x, self.weight, self.bias, stride=1, padding=1)
                return (
                    y.view(B, self.chout, self.s, L + 1)
                    .permute(0, 1, 3, 2)
                    .reshape(B, self.chout, (L + 1) * self.s)
                )

        sub_models = getattr(bag_or_model, "models", [bag_or_model])
        for sub in sub_models:
            sub.eval()
            sub.requires_grad_(False)

            # 1. Fusionar LayerScale dentro de GroupNorm previo en bloques DConv
            for mod in sub.modules():
                if mod.__class__.__name__ == "DConv":
                    for seq in getattr(mod, "layers", []):
                        if len(seq) >= 3:
                            ls, gn = seq[-1], seq[-3]
                            if ls.__class__.__name__ == "LayerScale" and isinstance(gn, nn.GroupNorm):
                                ch = ls.scale.shape[0]
                                gn.weight.data[:ch].mul_(ls.scale.data)
                                gn.bias.data[:ch].mul_(ls.scale.data)
                                seq[-1] = nn.Identity()

            # 2. Sustituir ConvTranspose1d/2d por equivalentes exactos OneDNN en decoders
            for dec_list_name in ("decoder", "tdecoder"):
                for dec in getattr(sub, dec_list_name, []):
                    conv_tr = getattr(dec, "conv_tr", None)
                    if isinstance(conv_tr, nn.ConvTranspose2d):
                        kh, kw = conv_tr.weight.shape[2], conv_tr.weight.shape[3]
                        sh, sw = conv_tr.stride
                        if kw == 1 and sw == 1 and kh == 2 * sh:
                            dec.conv_tr = _FastConvTranspose2d(conv_tr)
                    elif isinstance(conv_tr, nn.ConvTranspose1d):
                        k = conv_tr.weight.shape[2]
                        s = conv_tr.stride[0]
                        if k == 2 * s:
                            dec.conv_tr = _FastConvTranspose1d(conv_tr)

    # Capas de primer nivel de los modelos Demucs (HDemucs/HTDemucs) en las que se mira la cancelación
    _CANCEL_HOOK_LAYERS: tuple[str, ...] = ("encoder", "decoder", "tencoder", "tdecoder")

    @staticmethod
    def _install_cancel_hooks(bag_or_model: Any) -> int:
        """Añade un punto de control de cancelación antes de cada capa del codificador/decodificador.

        Demucs solo llama a su callback al empezar y al terminar cada segmento (24 s de audio, ≈ 20 s
        de CPU aquí): cancelar podía tardar un segmento entero. Un forward pre-hook de PyTorch
        (nn.Module.register_forward_pre_hook) se ejecuta antes de cada capa, así que la comprobación
        ocurre decenas de veces por segmento. La excepción sale del forward igual que si la lanzara
        el callback, y demucs.apply la propaga del mismo modo (captura BaseException).
        Retorna cuántas capas quedaron vigiladas.
        """

        def check_cancelled(_module: Any, _inputs: Any) -> None:
            check = AudioService._active_cancel_check
            if check is not None:
                check()

        hooked = 0
        for sub in getattr(bag_or_model, "models", [bag_or_model]):
            for layer_list in AudioService._CANCEL_HOOK_LAYERS:
                for layer in getattr(sub, layer_list, None) or ():
                    layer.register_forward_pre_hook(check_cancelled)
                    hooked += 1
        return hooked

    @classmethod
    def is_model_loaded(cls) -> bool:
        """True si el modelo del perfil por defecto ya está en memoria (la próxima separación no lo carga)."""
        return PROFILES[settings.default_profile].model in cls._separator_cache

    @classmethod
    def preload_model(cls) -> None:
        """Carga el modelo y lo calienta con 1 s de silencio, para que la primera separación no espere.

        Pensado para un hilo en segundo plano al arrancar el servidor: si algo falla (p. ej. no hay
        red para descargar los pesos) se registra y no se lanza; la primera separación lo reintentará.
        """
        try:
            import torch

            t0 = time.perf_counter()
            model_name = PROFILES[settings.default_profile].model
            separator = cls._get_separator()
            t1 = time.perf_counter()
            # La primera inferencia de PyTorch reserva memoria y elige kernels: se paga aquí, con silencio
            # Si una separación ya ocupa el modelo (p. ej. reencolada al arrancar), ella misma lo calienta:
            # esperar a que termine solo retrasaría una pasada de silencio que ya no aporta nada
            if not cls._inference_lock.acquire(blocking=False):
                logger.info(f"Modelo {model_name} precargado en {t1 - t0:.2f}s (calentamiento omitido: ya hay una separación en curso)")
                return
            try:  # con el lock: ningún callback de sesión activo durante el calentamiento
                silence = torch.zeros((separator.audio_channels, separator.samplerate), dtype=torch.float32)
                separator.separate_tensor(silence)
            finally:
                cls._inference_lock.release()
            t2 = time.perf_counter()
            logger.info(
                f"Modelo {model_name} precargado: carga {t1 - t0:.2f}s | calentamiento {t2 - t1:.2f}s"
            )
        except Exception:
            logger.exception(f"No se pudo precargar el modelo del perfil {settings.default_profile.value}; se cargará al separar.")

    @classmethod
    def _shifts(cls, profile: SeparationProfile) -> int:
        """Pasadas desplazadas: multiplican el tiempo, así que en CPU nunca ("Don't use it unless you have a GPU")."""
        return profile.gpu_shifts if cls._device == "cuda" else 0

    @staticmethod
    def _segment_samples(separator: Any, profile: SeparationProfile) -> int:
        """Longitud en muestras de cada segmento que procesa Demucs (para el evento "end" del callback).

        Mismo criterio que demucs.apply.apply_model: el segment pasado al Separator o, si es None, el
        del modelo. Los modelos preentrenados en bolsa comparten segment; si difirieran, se toma el menor.
        """
        segment = profile.segment
        if segment is None:
            sub_models = getattr(separator.model, "models", [separator.model])
            segment = min(float(m.segment) for m in sub_models)
        return int(separator.samplerate * segment)

    @classmethod
    def _get_separator(cls, profile: Optional[SeparationProfile] = None) -> Any:
        """Carga, optimiza y mantiene en caché el modelo Demucs del perfil (None = el perfil por defecto).

        La caché guarda como máximo 2 modelos: el del perfil por defecto (precargado al arrancar) y el
        último usado. Cada uno ocupa entre 85 y 340 MB solo de pesos, y en una máquina con poca RAM
        tener los tres cargados a la vez podría dejar a la separación sin memoria.
        """
        profile = profile or PROFILES[settings.default_profile]
        import torch
        from demucs.api import Separator

        # La precarga del arranque y una separación pueden llegar a la vez: el candado garantiza
        # que el modelo se carga una sola vez y que update_parameter no se pisa entre hilos.
        with cls._separator_lock:
            torch.set_flush_denormal(True)
            torch.set_num_threads(settings.demucs_torch_threads)
            model_name = profile.model
            separator: Optional[Any] = cls._separator_cache.get(model_name)

            if separator is None:
                import huggingface_hub.constants

                device = resolve_device(settings.demucs_device, torch.cuda.is_available())
                cls._device = device
                options = dict(
                    model=model_name,
                    device=device,
                    shifts=cls._shifts(profile),
                    overlap=profile.overlap,
                    segment=profile.segment,
                    jobs=settings.demucs_jobs,
                    progress=False,
                )
                # Sin red solo si los pesos ya están en disco: así no hay consultas ni reintentos de
                # huggingface_hub. Si faltan, con red desde el principio: con HF_HUB_OFFLINE, Hugging Face
                # fallaría y Demucs los descargaría igualmente de su repositorio antiguo (dl.fbaipublicfiles.com)
                cached = weights_cached(model_name)
                if not cached:
                    logger.info(f"Descargando el modelo {model_name} (primera vez que se usa)")
                prev_offline = huggingface_hub.constants.HF_HUB_OFFLINE
                try:
                    huggingface_hub.constants.HF_HUB_OFFLINE = cached
                    separator = Separator(**options)
                except Exception:
                    if not cached:
                        raise
                    huggingface_hub.constants.HF_HUB_OFFLINE = False  # caché incompleta o dañada
                    separator = Separator(**options)
                finally:
                    huggingface_hub.constants.HF_HUB_OFFLINE = prev_offline

                # Reescrituras de capas para OneDNN: solo aceleran en CPU
                if device == "cpu":
                    cls._optimize_loaded_model(separator.model)
                logger.info(
                    f"Modelo {model_name} cargado en {device}; {settings.demucs_torch_threads} hilos de PyTorch "
                    f"({settings.demucs_torch_threads_reason})"
                )
                hooked = cls._install_cancel_hooks(separator.model)
                logger.info(f"Cancelación vigilada en {hooked} capas del modelo {model_name}")
                keep = {PROFILES[settings.default_profile].model, model_name}
                for cached in [name for name in cls._separator_cache if name not in keep]:
                    del cls._separator_cache[cached]
                    logger.info(f"Modelo {cached} liberado de la memoria (se guardan como máximo 2)")
                cls._separator_cache[model_name] = separator
            else:
                separator.update_parameter(
                    shifts=cls._shifts(profile),
                    overlap=profile.overlap,
                    segment=profile.segment,
                    jobs=settings.demucs_jobs,
                    progress=False,
                )
            return separator

    @staticmethod
    def _common_stem_gain(sources: dict[str, Any], stem_names: tuple[str, ...]) -> float:
        """Factor de ganancia ÚNICO para todos los stems, que evita el clipping sin romper su balance.

        Demucs entrena sus modelos para que la suma de los stems reconstruya la mezcla, así que
        cada stem conserva su nivel real y puede superar ±1.0. demucs.audio.prevent_clip(mode="rescale")
        normaliza cada stem contra SU PROPIO pico: sirve para la CLI (archivos independientes), pero
        aquí los stems se vuelven a mezclar en la sala, de modo que deben compartir la misma escala.
        Se usa el mismo margen de 1.01 que demucs.
        """
        peak = max(float(sources[name].abs().max()) for name in stem_names)
        return 1.0 / max(1.01 * peak, 1.0)

    def _run_demucs_engine(
        self, session_id: str, input_file: Path, stems_dir: Path, profile: SeparationProfile
    ) -> tuple[float, float]:
        """Ejecuta la separación neuronal en memoria y codifica los 4 stems MP3 en paralelo.
        Publica el avance en progress_registry (inferencia 0–90 %, codificación 90–100 %).
        Retorna la duración real del audio y los segundos que tardó la separación (sin la espera en
        la cola ni la carga del modelo: lo que se usa para estimar cuánto tardará la próxima).
        """
        import torch
        from demucs.audio import encode_mp3

        t0 = time.perf_counter()
        try:
            if profile.model not in self._separator_cache and not weights_cached(profile.model):
                progress_registry.set(session_id, 0.0, Phase.DOWNLOADING)
            separator = self._get_separator(profile)
            t_loaded = time.perf_counter()  # ≈ 0 salvo la primera vez (el modelo queda en caché)
            segment_samples = self._segment_samples(separator, profile)
            shifts = self._shifts(profile)
            # Demucs decodifica el archivo y luego empieza a inferir: su primer evento separa ambas fases
            first_event: list[float] = []

            def on_demucs_event(info: dict) -> None:
                if not first_event:
                    first_event.append(time.perf_counter())
                self._raise_if_cancelled(session_id)  # Demucs lo llama al empezar y al terminar cada segmento
                fraction = demucs_fraction(info, shifts, segment_samples)
                progress_registry.set(session_id, SEPARATING_SHARE * fraction, Phase.SEPARATING)

            progress_registry.set(session_id, 0.0, Phase.QUEUED)
            with self._inference_lock:
                progress_registry.set(session_id, 0.0, Phase.SEPARATING)
                separator.update_parameter(callback=on_demucs_event)
                AudioService._active_cancel_check = lambda: self._raise_if_cancelled(session_id)
                try:
                    t_started = time.perf_counter()
                    with torch.inference_mode():
                        _, sources = separator.separate_audio_file(input_file)
                    t_separated = time.perf_counter()
                finally:
                    separator.update_parameter(callback=None)
                    AudioService._active_cancel_check = None
        except Exception as exc:
            raise AudioProcessingError(
                f"Demucs falló al procesar el audio '{input_file.name}': {str(exc)}"
            ) from exc

        missing = [s for s in self.EXPECTED_STEMS if s not in sources]
        if missing:
            raise AudioProcessingError(
                f"Demucs finalizó pero no generó las pistas esperadas: {', '.join(missing)}"
            )

        # Una sola ganancia para los 4 stems: evita el clipping y conserva el balance entre pistas
        gain = self._common_stem_gain(sources, self.EXPECTED_STEMS)
        if gain < 0.999:
            logger.info(f"Stems atenuados en conjunto x{gain:.3f} para evitar clipping (balance intacto)")

        def _encode_single_stem(stem_name: str) -> Path:
            wav_tensor = sources[stem_name] * gain
            out_path = stems_dir / f"{stem_name}.mp3"
            encode_mp3(
                wav_tensor,
                out_path,
                samplerate=separator.samplerate,
                bitrate=profile.mp3_bitrate,
                quality=profile.mp3_preset,
                verbose=False,
            )
            if not out_path.is_file():
                raise AudioProcessingError(f"No se pudo escribir el stem codificado: {out_path.name}")
            return out_path

        # Codificación MP3 concurrente de las 4 pistas (lameenc libera el GIL en C)
        self._report_encoding(session_id, 0)
        t_encoding = time.perf_counter()
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(_encode_single_stem, name) for name in self.EXPECTED_STEMS]
            for done, future in enumerate(as_completed(futures), start=1):
                future.result()
                self._report_encoding(session_id, done)

        t_end = time.perf_counter()
        duration = sources["vocals"].shape[-1] / separator.samplerate
        t_inference = first_event[0] if first_event else t_started
        total = t_end - t0
        logger.info(
            f"Tiempos de {session_id} ({profile.key.value}: {profile.model}): carga del modelo {t_loaded - t0:.2f}s, "
            f"decodificación {t_inference - t_started:.2f}s, inferencia {t_separated - t_inference:.2f}s, "
            f"codificación {t_end - t_encoding:.2f}s, total {total:.2f}s; audio {duration:.1f}s, "
            f"RTF {total / max(duration, 1e-9):.2f} ({AudioService._device}, {torch.get_num_threads()} hilos)"
        )
        return duration, t_end - t_started
