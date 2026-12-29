"""Dónde viven los datos: en la carpeta de la cuenta según el sistema, nunca junto al código, y el traslado
desde la ubicación antigua (backend/data y backend/storage)."""
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest

from backend.config import default_data_root
from backend.storage_manager import StorageManager
from scripts.move_data import move_data

ROOT = Path(__file__).resolve().parent.parent


def _storage(root: Path) -> StorageManager:
    return StorageManager(storage_dir=root / "storage", db_path=root / "data" / "pista_libre.db")


def test_default_data_folder_is_the_accounts_not_the_projects() -> None:
    folder = default_data_root()
    assert folder.is_absolute() and not folder.resolve().is_relative_to(ROOT)
    assert folder.name == ("pista-libre" if sys.platform.startswith("linux") else "Pista Libre")


def test_projects_move_over_the_empty_folder_a_new_server_created(tmp_path: Path) -> None:
    old, new = tmp_path / "backend", tmp_path / "nueva"
    session_id = _storage(old).create_session("cancion.mp3").session_id
    (old / "storage" / session_id / "original.mp3").write_bytes(b"audio")
    _storage(new)  # el servidor nuevo arrancó antes del traslado: base vacía y storage vacío

    assert move_data(old, new) == [new / "data", new / "storage"]

    assert _storage(new).get_session(session_id).original_filename == "cancion.mp3"
    assert (new / "storage" / session_id / "original.mp3").read_bytes() == b"audio"
    assert not (old / "data").exists() and not (old / "storage").exists()


def test_never_mixes_with_a_folder_that_already_has_projects(tmp_path: Path) -> None:
    old, new = tmp_path / "backend", tmp_path / "nueva"
    old_id = _storage(old).create_session("vieja.mp3").session_id
    new_id = _storage(new).create_session("nueva.mp3").session_id

    with pytest.raises(SystemExit, match="ya tiene proyectos"):
        move_data(old, new)
    assert _storage(old).get_session(old_id).original_filename == "vieja.mp3"
    assert _storage(new).get_session(new_id).original_filename == "nueva.mp3"


@pytest.mark.skipif(sys.platform != "win32", reason="solo Windows impide renombrar una carpeta con un archivo abierto")
def test_an_open_database_stops_the_move_without_losing_anything(tmp_path: Path) -> None:
    old, new = tmp_path / "backend", tmp_path / "nueva"
    _storage(old).create_session("cancion.mp3")

    with closing(sqlite3.connect(old / "data" / "pista_libre.db")):  # el servidor en marcha
        with pytest.raises(SystemExit, match="Para el servidor"):
            move_data(old, new)
    assert (old / "data" / "pista_libre.db").is_file() and not (new / "data").exists()


def test_the_suite_never_uses_the_real_data_folder() -> None:
    from backend.config import settings

    assert settings.data_root.name.startswith("pista-tests-") and settings.data_root != default_data_root().resolve()
