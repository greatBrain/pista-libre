"""Mide el rendimiento de Demucs en esta máquina (paso 10 del plan).

Uso (desde la raíz del proyecto):
    python scripts/bench.py CANCION [--models hdemucs_mmi htdemucs] [--overlaps 0.02 0.1 0.25]
                            [--threads 4 6 8] [--seconds 60]

Carga cada modelo por el mismo camino que la app (AudioService._get_separator: mismo dispositivo,
segment y optimizaciones), así que las cifras son las de una separación real. De una canción completa
se usan los `--seconds` centrales. Por modelo mide la carga, la decodificación del archivo y la
codificación MP3 de las 4 pistas; por combinación overlap × hilos, la inferencia. Imprime una tabla
Markdown con el RTF (segundos de proceso ÷ segundos de audio): por debajo de 1, más rápido que la canción.
"""

import argparse
import dataclasses
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def clip_bounds(total: int, samplerate: int, seconds: float) -> tuple[int, int]:
    """Muestras [inicio, fin) del tramo central de `seconds`; si el audio es más corto, entero."""
    length = int(seconds * samplerate)
    if total <= length:
        return 0, total
    start = (total - length) // 2
    return start, start + length


def bench_profile(model: str, overlap: float):
    """Perfil de la app que usa ese modelo (mismo segment y MP3), con el overlap pedido. Un modelo que no
    usa ningún perfil se mide como los Transformer: con el segment propio del modelo."""
    from backend.config import PROFILES, ProfileKey

    by_model = {profile.model: profile for profile in PROFILES.values()}
    base = by_model.get(model) or dataclasses.replace(PROFILES[ProfileKey.BALANCED], model=model)
    return dataclasses.replace(base, overlap=overlap)


def _log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("audio", type=Path)
    parser.add_argument("--models", nargs="+", default=["hdemucs_mmi", "htdemucs"])
    parser.add_argument("--overlaps", nargs="+", type=float, default=[0.02, 0.1, 0.25])
    parser.add_argument("--threads", nargs="+", type=int, default=[4, 6, 8])
    parser.add_argument("--seconds", type=float, default=60.0)
    parser.add_argument("--repeats", type=int, default=2, help="pasadas por combinación; se toma la más rápida")
    args = parser.parse_args()

    import torch
    from demucs.audio import encode_mp3

    from backend.audio_service import AudioService
    from backend.config import settings

    rows: list[tuple] = []  # (modelo, overlap, hilos, inferencia, decodificación del tramo, codificación, carga)
    for model in args.models:
        profile = bench_profile(model, args.overlaps[0])
        settings.demucs_torch_threads = args.threads[0]

        t0 = time.perf_counter()
        separator = AudioService._get_separator(profile)
        load_s = time.perf_counter() - t0

        # separate_audio_file es separate_tensor(_load_audio(archivo)); aquí se separan para poder recortar
        t0 = time.perf_counter()
        wav = separator._load_audio(args.audio)
        decode_s = time.perf_counter() - t0
        sr = separator.samplerate
        start, end = clip_bounds(wav.shape[-1], sr, args.seconds)
        clip = wav[..., start:end]
        clip_s = clip.shape[-1] / sr
        decode_per_audio_s = decode_s / (wav.shape[-1] / sr)  # la decodificación es proporcional a la duración

        # Calentamiento con el tramo entero: OneDNN prepara sus núcleos por forma de tensor, y la primera
        # combinación (la de producción) no debe pagar esa preparación
        with torch.inference_mode():
            separator.separate_tensor(clip, sr)
        _log(f"{model} ({AudioService._device}): carga {load_s:.2f}s, decodificación {decode_s:.2f}s, tramo {clip_s:.0f}s")

        sources, timings = None, []
        for overlap in args.overlaps:
            for threads in args.threads:
                settings.demucs_torch_threads = threads
                # Aplica overlap y hilos al modelo ya cargado
                separator = AudioService._get_separator(bench_profile(model, overlap))
                passes = []
                for _ in range(max(1, args.repeats)):  # el mínimo es la medida con menos interferencias del sistema
                    t0 = time.perf_counter()
                    with torch.inference_mode():
                        _, sources = separator.separate_tensor(clip, sr)
                    passes.append(time.perf_counter() - t0)
                infer_s = min(passes)
                timings.append((overlap, threads, infer_s))
                _log(f"  overlap {overlap}, {threads} hilos: inferencia {infer_s:.2f}s (RTF {infer_s / clip_s:.2f})")

        # Codificación de las 4 pistas como en la app: en paralelo, 4 hilos (no depende de overlap ni hilos
        # de PyTorch: una vez por modelo)
        t0 = time.perf_counter()
        gain = AudioService._common_stem_gain(sources, AudioService.EXPECTED_STEMS)  # la misma que aplica la app
        with tempfile.TemporaryDirectory() as tmp, ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(
                lambda name: encode_mp3(sources[name] * gain, Path(tmp) / f"{name}.mp3", samplerate=sr,
                                        bitrate=profile.mp3_bitrate, quality=profile.mp3_preset,
                                        verbose=False),
                AudioService.EXPECTED_STEMS,
            ))
        encode_s = time.perf_counter() - t0
        rows += [(model, o, t, i, decode_per_audio_s * clip_s, encode_s, load_s) for o, t, i in timings]

    print(f"\nTramo de {clip_s:.0f} s de {args.audio.name}; PyTorch {torch.__version__}, dispositivo {AudioService._device}.")
    print("RTF total = (decodificación + inferencia + codificación) ÷ duración del tramo; no incluye la carga del modelo, que se hace una vez.\n")
    print("| Modelo | Overlap | Hilos | Inferencia (s) | RTF inferencia | RTF total | Carga del modelo (s) |")
    print("|---|---|---|---|---|---|---|")
    for model, overlap, threads, infer_s, decode_s, encode_s, load_s in rows:
        total_rtf = (decode_s + infer_s + encode_s) / clip_s
        print(f"| {model} | {overlap} | {threads} | {infer_s:.1f} | {infer_s / clip_s:.2f} | {total_rtf:.2f} | {load_s:.1f} |")


if __name__ == "__main__":
    main()
