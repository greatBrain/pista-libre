"""Repositorio de persistencia en SQLite para sesiones de Pista Libre.

Responsabilidad:
- Desacoplar el almacenamiento de metadatos del sistema de archivos crudo (eliminando session.json dispersos).
- Proveer operaciones atómicas (ACID) usando la librería estándar sqlite3 sin dependencias externas.
- Indexar los archivos por su huella criptográfica SHA-256 (file_hash) para evitar reprocesar
  con Demucs canciones que ya fueron separadas previamente.
"""
import sqlite3
import statistics
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional

from backend.config import ProfileKey
from backend.schemas import SessionResponse, SessionStatus, StemsInfo


# Migraciones del esquema, versionadas con PRAGMA user_version.
# Cada posición i corresponde a la versión i+1. Solo se AÑADEN pasos al final;
# nunca se edita ni se reordena uno ya publicado.
MIGRATIONS: tuple[tuple[str, ...], ...] = (
    # v1: esquema inicial (idempotente para bases creadas antes del versionado)
    (
        """
        CREATE TABLE IF NOT EXISTS sessions (
            session_id TEXT PRIMARY KEY,
            original_filename TEXT NOT NULL,
            file_hash TEXT,
            status TEXT NOT NULL,
            vocals_url TEXT,
            drums_url TEXT,
            bass_url TEXT,
            other_url TEXT,
            error_message TEXT,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_sessions_file_hash ON sessions (file_hash, status)",
        "CREATE INDEX IF NOT EXISTS idx_sessions_status_updated ON sessions (status, updated_at DESC)",
    ),
    # v2: duración real de la canción (segundos), calculada al terminar Demucs
    ("ALTER TABLE sessions ADD COLUMN duration_seconds REAL",),
    # v3: veces que el worker empezó a separar la sesión desde que el usuario lo pidió; permite
    # no reencolar al arrancar una canción que ya interrumpió el proceso varias veces
    ("ALTER TABLE sessions ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0",),
    # v4: código estable del error (backend/errors.py), junto a su mensaje para el usuario
    ("ALTER TABLE sessions ADD COLUMN error_code TEXT",),
    # v5: perfil de calidad (las sesiones anteriores se separaron con el que hoy es "fast") y segundos
    # que tardó la última separación, para estimar cuánto tardará la próxima en esta máquina
    (
        "ALTER TABLE sessions ADD COLUMN profile TEXT NOT NULL DEFAULT 'fast'",
        "ALTER TABLE sessions ADD COLUMN separation_seconds REAL",
    ),
    # v6: descarga por enlace (paso 12). source_url: el enlace pegado (para reanudar la descarga tras un
    # reinicio). source_id: "<extractor>:<id>" del sitio (p. ej. "Youtube:C_JOQDSTfpw"), el mismo para
    # todas las formas de enlazar el mismo vídeo; permite no volver a descargar lo ya separado
    (
        "ALTER TABLE sessions ADD COLUMN source_url TEXT",
        "ALTER TABLE sessions ADD COLUMN source_id TEXT",
        "CREATE INDEX IF NOT EXISTS idx_sessions_source ON sessions (source_id, profile, status)",
    ),
)


class SessionRepository:
    """Gestiona la persistencia de sesiones en una base de datos SQLite local."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """Abre una conexión SQLite transaccional y garantiza el cierre del descriptor en Windows."""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        """Aplica, en orden y una sola vez, las migraciones pendientes del esquema."""
        with self._connect() as conn:
            current_version = conn.execute("PRAGMA user_version").fetchone()[0]
            for version, statements in enumerate(MIGRATIONS[current_version:], start=current_version + 1):
                # Transacción explícita: el DDL y el número de versión se confirman juntos o nada
                conn.execute("BEGIN")
                try:
                    for sql in statements:
                        conn.execute(sql)
                    conn.execute(f"PRAGMA user_version = {int(version)}")
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise

    def create(self, session: SessionResponse, file_hash: Optional[str] = None) -> SessionResponse:
        """Inserta una nueva sesión en SQLite."""
        now = time.time()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO sessions (
                    session_id, original_filename, file_hash, status,
                    vocals_url, drums_url, bass_url, other_url,
                    error_message, duration_seconds, profile, source_url, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session.session_id,
                    session.original_filename,
                    file_hash,
                    session.status.value,
                    session.stems.vocals,
                    session.stems.drums,
                    session.stems.bass,
                    session.stems.other,
                    session.error_message,
                    session.duration_seconds,
                    session.profile.value,
                    session.source_url,
                    now,
                    now,
                ),
            )
        return session

    def get(self, session_id: str) -> Optional[SessionResponse]:
        """Obtiene una sesión por su ID o retorna None si no existe."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        if row is None:
            return None
        return self._row_to_schema(row)

    def set_file_hash(self, session_id: str, file_hash: str) -> None:
        """Registra el hash SHA-256 del archivo de audio subido."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE sessions SET file_hash = ?, updated_at = ? WHERE session_id = ?",
                (file_hash, time.time(), session_id),
            )

    def get_file_hash(self, session_id: str) -> Optional[str]:
        """Recupera el hash SHA-256 asociado a una sesión."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT file_hash FROM sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        return row["file_hash"] if row and row["file_hash"] else None

    def find_ready_by_hash(self, file_hash: str, profile: ProfileKey, exclude_session_id: str) -> list[str]:
        """IDs de las sesiones READY con el mismo audio (hash SHA-256) separado con el mismo perfil."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT session_id FROM sessions
                WHERE file_hash = ? AND profile = ? AND status = ? AND session_id != ?
                ORDER BY updated_at DESC
                """,
                (file_hash, profile.value, SessionStatus.READY.value, exclude_session_id),
            ).fetchall()
        return [r["session_id"] for r in rows]

    def find_ready_by_source(self, source_id: str, profile: ProfileKey, exclude_session_id: str) -> list[str]:
        """IDs de las sesiones READY descargadas del mismo contenido (source_id) y separadas con el mismo perfil."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT session_id FROM sessions
                WHERE source_id = ? AND profile = ? AND status = ? AND session_id != ?
                ORDER BY updated_at DESC
                """,
                (source_id, profile.value, SessionStatus.READY.value, exclude_session_id),
            ).fetchall()
        return [r["session_id"] for r in rows]

    def set_source(self, session_id: str, source_id: str, original_filename: str) -> None:
        """Identidad del contenido descargado y nombre del proyecto (el título del sitio + la extensión real).
        No toca updated_at: el orden de las colas no cambia."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE sessions SET source_id = ?, original_filename = ? WHERE session_id = ?",
                (source_id, original_filename, session_id),
            )

    def set_profile(self, session_id: str, profile: ProfileKey) -> None:
        """Fija el perfil con el que se separará la sesión, sin tocar updated_at (orden de la cola)."""
        with self._connect() as conn:
            conn.execute("UPDATE sessions SET profile = ? WHERE session_id = ?", (profile.value, session_id))

    def measured_rtf(self, samples: int = 5) -> dict[ProfileKey, float]:
        """Mediana del RTF (segundos de separación ÷ segundos de audio) de las últimas `samples`
        separaciones de cada perfil. La mediana descarta una separación atípica (la máquina ocupada
        con otra cosa, o la primera, que además carga el modelo)."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT profile, separation_seconds / duration_seconds AS rtf FROM (
                    SELECT profile, separation_seconds, duration_seconds,
                           ROW_NUMBER() OVER (PARTITION BY profile ORDER BY updated_at DESC) AS n
                    FROM sessions
                    WHERE separation_seconds > 0 AND duration_seconds > 0
                ) WHERE n <= ?
                """,
                (samples,),
            ).fetchall()
        by_profile: dict[ProfileKey, list[float]] = {}
        for row in rows:
            try:
                by_profile.setdefault(ProfileKey(row["profile"]), []).append(row["rtf"])
            except ValueError:
                continue  # perfil que ya no existe
        return {profile: statistics.median(values) for profile, values in by_profile.items()}

    def update(
        self,
        session_id: str,
        status: SessionStatus,
        stems: Optional[StemsInfo] = None,
        error_message: Optional[str] = None,
        duration_seconds: Optional[float] = None,
        error_code: Optional[str] = None,
        separation_seconds: Optional[float] = None,
    ) -> Optional[SessionResponse]:
        """Actualiza el estado, rutas de stems, error o duración de una sesión.
        Los campos opcionales en None conservan su valor actual. El error (mensaje y código) solo
        existe en estado ERROR: al pasar a cualquier otro estado se borra, para que una sesión
        reintentada, cancelada o ya lista no arrastre el error de un intento anterior.
        """
        current = self.get(session_id)
        if current is None:
            return None

        new_stems = stems if stems is not None else current.stems
        if status == SessionStatus.ERROR:
            new_error = error_message if error_message is not None else current.error_message
            new_code = error_code if error_code is not None else current.error_code
        else:
            new_error = new_code = None
        new_duration = duration_seconds if duration_seconds is not None else current.duration_seconds

        with self._connect() as conn:
            conn.execute(
                """
                UPDATE sessions
                SET status = ?,
                    vocals_url = ?,
                    drums_url = ?,
                    bass_url = ?,
                    other_url = ?,
                    error_message = ?,
                    error_code = ?,
                    duration_seconds = ?,
                    separation_seconds = COALESCE(?, separation_seconds),
                    updated_at = ?
                WHERE session_id = ?
                """,
                (
                    status.value,
                    new_stems.vocals,
                    new_stems.drums,
                    new_stems.bass,
                    new_stems.other,
                    new_error,
                    new_code,
                    new_duration,
                    separation_seconds,
                    time.time(),
                    session_id,
                ),
            )
        return self.get(session_id)

    def delete(self, session_id: str) -> None:
        """Elimina el registro de una sesión (usado en auto-limpieza cuando se borra su carpeta física)."""
        with self._connect() as conn:
            conn.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))

    def list_by_status(self, status: SessionStatus, oldest_first: bool = False) -> list[SessionResponse]:
        """Lista todas las sesiones en un estado dado: desde la más reciente o, con oldest_first,
        en orden de llegada (FIFO, para reencolar)."""
        order = "ASC" if oldest_first else "DESC"  # solo estos dos literales: sin riesgo de inyección
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM sessions
                WHERE status = ?
                ORDER BY updated_at {order}, rowid {order}
                """,
                (status.value,),
            ).fetchall()
        return [self._row_to_schema(r) for r in rows]

    def get_attempts(self, session_id: str) -> int:
        with self._connect() as conn:
            row = conn.execute("SELECT attempts FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
        return int(row["attempts"]) if row else 0

    def set_attempts(self, session_id: str, attempts: int) -> None:
        """Fija el contador sin tocar updated_at (el orden de la cola no cambia)."""
        with self._connect() as conn:
            conn.execute("UPDATE sessions SET attempts = ? WHERE session_id = ?", (attempts, session_id))

    def increment_attempts(self, session_id: str) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE sessions SET attempts = attempts + 1 WHERE session_id = ?", (session_id,))

    @staticmethod
    def _row_to_schema(row: sqlite3.Row) -> SessionResponse:
        return SessionResponse(
            session_id=row["session_id"],
            original_filename=row["original_filename"],
            status=SessionStatus(row["status"]),
            stems=StemsInfo(
                vocals=row["vocals_url"],
                drums=row["drums_url"],
                bass=row["bass_url"],
                other=row["other_url"],
            ),
            error_message=row["error_message"],
            error_code=row["error_code"],
            duration_seconds=row["duration_seconds"],
            profile=ProfileKey(row["profile"]),
            source_url=row["source_url"],
        )

