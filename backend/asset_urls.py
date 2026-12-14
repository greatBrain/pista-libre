"""URLs versionadas para los archivos estáticos del frontend (cache busting).

Los estáticos se sirven sin `Cache-Control`, solo con `Last-Modified`/`ETag`. En ese caso HTTP permite al
navegador reutilizar su copia sin preguntar durante un tiempo heurístico (RFC 9111 §4.2.2, típicamente el
10 % de lo que lleva el archivo sin cambiar): tras editar `style.css`, el navegador podía seguir aplicando
el viejo junto al HTML nuevo y la página se veía rota.

`asset_url("/static/css/style.css")` devuelve `/static/css/style.css?v=<huella>`, con la huella del
contenido: cuando el archivo cambia, cambia la URL y el navegador lo pide de nuevo; mientras no cambia, la
caché sigue sirviendo. La huella se recalcula solo si cambian la fecha de modificación o el tamaño, así
que funciona también en desarrollo sin reiniciar el servidor.
"""

import hashlib
import os
from pathlib import Path
from typing import Callable

_FINGERPRINT_LENGTH = 10


def make_asset_url(mounts: dict[str, Path]) -> Callable[[str], str]:
    """Crea la función `asset_url` para las plantillas.

    `mounts` asocia cada prefijo de URL (p. ej. "/static/css/") con su directorio en disco, el mismo
    que sirve el `StaticFiles` montado en ese prefijo.
    """
    cache: dict[Path, tuple[int, int, str]] = {}

    def asset_url(url_path: str) -> str:
        file_path = _resolve(url_path, mounts)
        try:
            stat = os.stat(file_path)
        except OSError:
            # Un recurso que no existe no se versiona: el 404 se verá igual que sin la función
            return url_path
        cached = cache.get(file_path)
        if cached and cached[:2] == (stat.st_mtime_ns, stat.st_size):
            fingerprint = cached[2]
        else:
            fingerprint = hashlib.sha256(file_path.read_bytes()).hexdigest()[:_FINGERPRINT_LENGTH]
            cache[file_path] = (stat.st_mtime_ns, stat.st_size, fingerprint)
        return f"{url_path}?v={fingerprint}"

    return asset_url


def _resolve(url_path: str, mounts: dict[str, Path]) -> Path:
    for prefix, directory in mounts.items():
        if url_path.startswith(prefix):
            relative = url_path[len(prefix):]
            candidate = (directory / relative).resolve()
            # No salir del directorio montado (p. ej. "../config.py")
            if candidate.is_relative_to(directory.resolve()):
                return candidate
            raise ValueError(f"Ruta fuera del directorio de estáticos: {url_path}")
    raise ValueError(f"Prefijo de estáticos desconocido: {url_path}")
