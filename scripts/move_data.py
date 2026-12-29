"""Traslada los proyectos de la ubicación antigua, junto al código (backend/data y backend/storage), a la
carpeta de datos actual (la de la cuenta según el sistema, o PISTA_DATA_DIR). Con el servidor parado:

    python scripts/move_data.py

Mueve cada carpeta entera con un renombrado: o se mueve completa o no se mueve. Si algo falla (el servidor
en marcha bloquea la base; otra unidad de disco no admite renombrar), no se pierde nada y se puede repetir.
"""
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend.config import settings  # noqa: E402

LEGACY_ROOT = ROOT / "backend"


def _has_content(folder: Path) -> bool:
    """Proyectos de verdad: una base con sesiones o archivos de audio. Una base vacía no cuenta, porque la
    crea el servidor nuevo en cuanto arranca."""
    if folder.name == "data":
        db = folder / "pista_libre.db"
        if not db.is_file():
            return False
        with closing(sqlite3.connect(db)) as conn:
            return conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] > 0
    return folder.is_dir() and any(entry.name != ".gitkeep" for entry in folder.iterdir())


def move_data(source: Path, target: Path) -> list[Path]:
    """Mueve source/data y source/storage a target; devuelve lo movido. Nunca mezcla ni sobrescribe."""
    moved = []
    for name in ("data", "storage"):  # la base primero: si está abierta, falla antes de mover el audio
        src, dst = source / name, target / name
        if not _has_content(src):
            continue
        if _has_content(dst):
            raise SystemExit(f"{dst} ya tiene proyectos: no se mezclan. Nada más se ha movido.")
        try:
            if dst.exists():  # lo que creó el servidor nuevo al arrancar: vacío, se sustituye
                for entry in sorted(dst.rglob("*"), reverse=True):
                    entry.unlink() if entry.is_file() else entry.rmdir()
                dst.rmdir()
            dst.parent.mkdir(parents=True, exist_ok=True)
            src.rename(dst)
        except OSError as error:
            raise SystemExit(
                f"No se pudo mover {src} ({error}). Para el servidor y repítelo; si está en otra unidad de "
                f"disco, copia la carpeta a mano a {dst}."
            ) from error
        moved.append(dst)
    return moved


if __name__ == "__main__":
    if settings.data_root == LEGACY_ROOT:
        raise SystemExit("PISTA_DATA_DIR apunta a backend/: los datos ya están ahí.")
    moved = move_data(LEGACY_ROOT, settings.data_root)
    print("\n".join(f"Movido a {path}" for path in moved) or "No había proyectos que mover.")
