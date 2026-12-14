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
from concurrent.futures import ThreadPoolExecutor
import logging
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Optional

from backend.config import settings
from backend.schemas import SessionResponse, SessionStatus, StemsInfo
from backend.storage_manager import StorageError, StorageManager

logger = logging.getLogger(__name__)


class AudioProcessingError(StorageError):
    """Lanzada cuando la separación o procesamiento de audio falla."""
    ...


class AudioService:
    """Encapsula operaciones de separación de audio manteniendo los endpoints desacoplados."""

    EXPECTED_STEMS: tuple[str, ...] = ("vocals", "drums", "bass", "other")
    _separator_cache: dict[str, Any] = {}
    _separator_lock = threading.Lock()

    def __init__(self, storage_manager: StorageManager) -> None:
        self.storage = storage_manager

    def separate_tracks(self, session_id: str) -> SessionResponse:
        """Punto de entrada principal: orquesta la separación del audio o reutiliza la caché SHA-256."""
        session = self.storage.get_session(session_id)
        session_dir = self.storage.storage_dir / session_id
        input_audio = session_dir / f"original{Path(session.original_filename).suffix.lower()}"

        if not input_audio.is_file():
            raise AudioProcessingError(
                f"El archivo original de la sesión '{session_id}' no existe en disco."
            )

        # 0. Idempotencia: una sesión ya separada no se vuelve a procesar
        if session.status == SessionStatus.READY and self.storage.has_complete_stems(session_id):
            return session

        # 1. Deduplicación instantánea por SHA-256: si esta misma canción ya fue separada antes,
        # se devuelve la sesión existente (con OTRO session_id) y se descarta la recién subida.
        existing_session = self.storage.reuse_existing_session(session_id)
        if existing_session is not None:
            logger.info(
                f"Audio duplicado: la sesión {session_id} se descarta y se reutiliza "
                f"{existing_session.session_id} (caché SHA-256)"
            )
            return existing_session

        # 2. Marcar estado como PROCESSING e iniciar separación
        self.storage.update_session(session_id, status=SessionStatus.PROCESSING)
        logger.info(
            f"Iniciando separación para {session_id} "
            f"(Modelo: {settings.demucs_model} | Mock: {settings.mock_demucs})"
        )

        # Las pistas se escriben en stems.tmp/ y solo se publican en stems/ si las 4 están completas:
        # un corte a mitad nunca deja una carpeta stems/ incompleta que parezca lista.
        stems_dir = session_dir / "stems"
        tmp_dir = session_dir / "stems.tmp"
        try:
            shutil.rmtree(tmp_dir, ignore_errors=True)  # restos de un intento anterior
            tmp_dir.mkdir(parents=True)
            duration_seconds: Optional[float] = None
            if settings.mock_demucs:
                self._run_mock_separation(tmp_dir)
            else:
                duration_seconds = self._run_demucs_engine(input_audio, tmp_dir)
            self._publish_stems(tmp_dir, stems_dir)

            updated_session = self.storage.update_session(
                session_id,
                status=SessionStatus.READY,
                stems=StemsInfo.for_session(session_id),
                duration_seconds=duration_seconds,
            )
            logger.info(f"Separación completada exitosamente para la sesión {session_id}")
            return updated_session
        except Exception as exc:
            error_msg = f"Falla durante la separación: {str(exc)}"
            logger.error(error_msg)
            self.storage.update_session(
                session_id,
                status=SessionStatus.ERROR,
                error_message=error_msg,
            )
            raise AudioProcessingError(error_msg) from exc
        finally:
            # Tras publicar, stems.tmp/ ya no existe; si algo falló, se descarta lo escrito a medias
            shutil.rmtree(tmp_dir, ignore_errors=True)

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

    def _run_mock_separation(self, stems_dir: Path) -> None:
        """Genera stems de prueba para validación rápida del flujo."""
        time.sleep(0.05)
        dummy_mp3 = b"ID3\x04\x00\x00\x00\x00\x00\x00Pista Libre Stem Mock"
        for stem_name in self.EXPECTED_STEMS:
            (stems_dir / f"{stem_name}.mp3").write_bytes(dummy_mp3)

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

    @classmethod
    def is_model_loaded(cls) -> bool:
        """True si el modelo configurado ya está cargado en memoria (la próxima separación no lo carga)."""
        return settings.demucs_model in cls._separator_cache

    @classmethod
    def preload_model(cls) -> None:
        """Carga el modelo y lo calienta con 1 s de silencio, para que la primera separación no espere.

        Pensado para un hilo en segundo plano al arrancar el servidor: si algo falla (p. ej. no hay
        red para descargar los pesos) se registra y no se lanza; la primera separación lo reintentará.
        """
        try:
            import torch

            t0 = time.perf_counter()
            separator = cls._get_separator()
            t1 = time.perf_counter()
            # La primera inferencia de PyTorch reserva memoria y elige kernels: se paga aquí, con silencio
            silence = torch.zeros((separator.audio_channels, separator.samplerate), dtype=torch.float32)
            separator.separate_tensor(silence)
            t2 = time.perf_counter()
            logger.info(
                f"Modelo {settings.demucs_model} precargado: carga {t1 - t0:.2f}s | calentamiento {t2 - t1:.2f}s"
            )
        except Exception:
            logger.exception(f"No se pudo precargar el modelo {settings.demucs_model}; se cargará al separar.")

    @classmethod
    def _get_separator(cls) -> Any:
        """Carga, optimiza y mantiene en caché el modelo Demucs en memoria."""
        import torch
        from demucs.api import Separator

        # La precarga del arranque y una separación pueden llegar a la vez: el candado garantiza
        # que el modelo se carga una sola vez y que update_parameter no se pisa entre hilos.
        with cls._separator_lock:
            torch.set_flush_denormal(True)
            torch.set_num_threads(settings.demucs_torch_threads)
            model_name = settings.demucs_model
            effective_segment = settings.demucs_segment if model_name == "hdemucs_mmi" else None
            separator: Optional[Any] = cls._separator_cache.get(model_name)

            if separator is None:
                import huggingface_hub.constants

                prev_offline = huggingface_hub.constants.HF_HUB_OFFLINE
                try:
                    huggingface_hub.constants.HF_HUB_OFFLINE = True
                    separator = Separator(
                        model=model_name,
                        shifts=settings.demucs_shifts,
                        overlap=settings.demucs_overlap,
                        segment=effective_segment,
                        jobs=settings.demucs_jobs,
                        progress=False,
                    )
                except Exception:
                    huggingface_hub.constants.HF_HUB_OFFLINE = False
                    separator = Separator(
                        model=model_name,
                        shifts=settings.demucs_shifts,
                        overlap=settings.demucs_overlap,
                        segment=effective_segment,
                        jobs=settings.demucs_jobs,
                        progress=False,
                    )
                finally:
                    huggingface_hub.constants.HF_HUB_OFFLINE = prev_offline

                cls._optimize_loaded_model(separator.model)
                cls._separator_cache[model_name] = separator
            else:
                separator.update_parameter(
                    shifts=settings.demucs_shifts,
                    overlap=settings.demucs_overlap,
                    segment=effective_segment,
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

    def _run_demucs_engine(self, input_file: Path, stems_dir: Path) -> float:
        """Ejecuta la separación neuronal en memoria y codifica los 4 stems MP3 en paralelo.
        Retorna la duración real del audio en segundos.
        """
        import torch
        from demucs.audio import encode_mp3

        t0 = time.perf_counter()
        try:
            separator = self._get_separator()
            with torch.inference_mode():
                _, sources = separator.separate_audio_file(input_file)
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
                bitrate=settings.demucs_mp3_bitrate,
                quality=settings.demucs_mp3_preset,
                verbose=False,
            )
            if not out_path.is_file():
                raise AudioProcessingError(f"No se pudo escribir el stem codificado: {out_path.name}")
            return out_path

        # Codificación MP3 concurrente de las 4 pistas (lameenc libera el GIL en C)
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(_encode_single_stem, name) for name in self.EXPECTED_STEMS]
            for future in futures:
                future.result()

        elapsed = time.perf_counter() - t0
        logger.info(f"Motor Demucs ({settings.demucs_model}) completó '{input_file.name}' en {elapsed:.2f}s")
        return sources["vocals"].shape[-1] / separator.samplerate
