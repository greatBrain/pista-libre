"""Punto de entrada principal del servidor FastAPI para Pista Libre.

Responsabilidad:
- Inicializar la aplicación FastAPI.
- Configurar middleware de CORS para desarrollo local.
- Servir las vistas modulares del frontend como plantillas Jinja2.
- Servir recursos estáticos (CSS, JS) y almacenamiento local de audio.
- Exponer el endpoint de salud del sistema (/health).
- Al arrancar (lifespan): recuperar las sesiones interrumpidas y precargar el modelo de Demucs.
"""
import io
import logging
import threading
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from fastapi import FastAPI, HTTPException, Request, Response, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from backend.config import settings
from backend.schemas import HealthResponse
from backend.api.routes.sessions import router as sessions_router
from backend.api.deps import get_storage_manager
from backend.audio_service import AudioService
from backend.storage_manager import StorageManager, SessionNotFoundError

logger = logging.getLogger(__name__)


# 0. Ciclo de vida: tareas de arranque antes de aceptar peticiones
@asynccontextmanager
async def lifespan(app: FastAPI):
    # Se respeta el override de dependencias: los tests arrancan la app con un almacenamiento aislado
    storage_factory = app.dependency_overrides.get(get_storage_manager, get_storage_manager)
    try:
        storage_factory().recover_interrupted_sessions()
    except Exception:
        logger.exception("No se pudieron recuperar las sesiones interrumpidas al arrancar.")

    if not settings.mock_demucs:
        # Hilo daemon: el servidor responde ya y el apagado no espera a una descarga de pesos en curso
        threading.Thread(target=AudioService.preload_model, name="demucs-preload", daemon=True).start()
    yield


# 1. Instancia base de la aplicación
app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
    description="Backend minimalista para práctica musical y separación de pistas.",
    docs_url="/docs",
    redoc_url=None,
    lifespan=lifespan,
)

# Registro de Routers
app.include_router(sessions_router, prefix="/api")

# 2. Configuración de CORS para desarrollo local
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 3. Motor de plantillas Jinja2
templates = Jinja2Templates(directory=str(settings.templates_dir))

# 4. Montaje de archivos estáticos y almacenamiento de audio
app.mount(
    "/static/css",
    StaticFiles(directory=settings.frontend_dir / "css"),
    name="css",
)

app.mount(
    "/static/js",
    StaticFiles(directory=settings.frontend_dir / "js"),
    name="js"
)

app.mount(
    "/assets",
    StaticFiles(directory=settings.frontend_dir / "assets"),
    name="assets",
)

app.mount(
    "/storage",
    StaticFiles(directory=settings.storage_dir, check_dir=False),
    name="storage",
)


# 5. Endpoint de salud operativo
@app.get("/health", response_model=HealthResponse, tags=["Sistema"])
async def health_check() -> HealthResponse:
    """Verifica la operatividad del backend de forma rápida y sin costo computacional."""
    return HealthResponse(
        status="ok",
        app_name=settings.app_name,
        version=settings.app_version,
        model_ready=settings.mock_demucs or AudioService.is_model_loaded(),
    )

# 6. Vistas del Frontend servidas por plantillas Jinja2

STEM_NAMES: tuple[str, ...] = ("vocals", "drums", "bass", "other")


def _format_duration(seconds: float | None) -> str:
    """Formatea segundos como M:SS. Sin dato (sesiones antiguas o modo mock) retorna '--:--'."""
    total = int(round(seconds or 0))
    if total <= 0:
        return "--:--"
    return f"{total // 60}:{total % 60:02d}"


def _empty_song_info(title: str, duration: str) -> dict:
    """Contrato de una sala sin audio (sin ?session= o con una sesión inexistente)."""
    return {
        "id": "custom",
        "title": title,
        "duration": duration,
        "stems": {name: "" for name in STEM_NAMES},
        "stems_ready": False,
        "real_stems": {name: False for name in STEM_NAMES},
    }


@app.get("/", response_class=HTMLResponse, tags=["Frontend"])
async def serve_home(
    request: Request,
    storage: StorageManager = Depends(get_storage_manager),
) -> HTMLResponse:
    """Pantalla 1: Inicio y subida de audio con selección de instrumento."""
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "active_tab": "home",
            "user_sessions": storage.list_ready_sessions(),
        },
    )


@app.get("/practice", response_class=HTMLResponse, tags=["Frontend"])
async def serve_practice(
    request: Request,
    session: str | None = None,
    storage: StorageManager = Depends(get_storage_manager),
) -> HTMLResponse:
    """Pantalla 2: Sala de ensayo con reproductor multitrack y práctica solista."""
    if session:
        try:
            user_session = storage.get_session(session)
            title = Path(user_session.original_filename).stem.replace("_", " ").title()
            stems_dir = storage.storage_dir / user_session.session_id / "stems"
            # Reserva mientras falten stems: el original conserva su formato (WAV, FLAC...), no siempre MP3
            original_file = storage.find_original_audio(user_session.session_id)
            original_url = (
                f"/storage/{user_session.session_id}/{original_file.name}" if original_file else ""
            )
            stem_urls = user_session.stems.model_dump()
            real_stems = {name: (stems_dir / f"{name}.mp3").is_file() for name in STEM_NAMES}
            song_info = {
                "id": user_session.session_id,
                "title": title,
                "duration": _format_duration(user_session.duration_seconds),
                "stems": {name: stem_urls[name] or original_url for name in STEM_NAMES},
                "stems_ready": all(real_stems.values()),
                "real_stems": real_stems,
            }
        except (SessionNotFoundError, OSError):
            song_info = _empty_song_info(title="Sesión no encontrada", duration="0:00")
    else:
        # Sin sesión seleccionada: sin título (la plantilla omite el encabezado)
        song_info = _empty_song_info(title="", duration="3:45")

    return templates.TemplateResponse(
        request=request,
        name="practice.html",
        context={
            "active_tab": "practice",
            "song_info": song_info,
            # Panel lateral "Mis proyectos": cambiar de sesión sin volver al inicio
            "user_sessions": storage.list_ready_sessions(),
            "active_session_id": None if song_info["id"] == "custom" else song_info["id"],
        },
    )



# 7. Endpoint de Descarga Directa de Stems (batería, bajo, voz, otros o ZIP)

STEM_FILE_MAP = {
    "voz.mp3": "vocals.mp3",
    "bateria.mp3": "drums.mp3",
    "bajo.mp3": "bass.mp3",
    "otros.mp3": "other.mp3",
}


@app.get("/download/{filename}", tags=["Audio"])
async def download_stem(
    filename: str,
    session: str | None = None,
    storage: StorageManager = Depends(get_storage_manager),
) -> Response:
    """Permite descargar las pistas individuales o el paquete ZIP completo de la sesión."""
    valid_files = set(STEM_FILE_MAP.keys()) | {"stems-completos.zip"}
    if filename not in valid_files:
        raise HTTPException(status_code=404, detail="Pista no encontrada.")

    stems_dir: Path | None = None
    if session:
        try:
            storage.get_session(session)
            candidate_dir = storage.storage_dir / session / "stems"
            if candidate_dir.is_dir():
                stems_dir = candidate_dir
        except SessionNotFoundError:
            raise HTTPException(status_code=404, detail="Sesión no encontrada.")

    # Descarga del paquete completo comprimido (.ZIP)
    if filename == "stems-completos.zip":
        zip_buffer = io.BytesIO()
        with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zip_file:
            for friendly_name, disk_name in STEM_FILE_MAP.items():
                stem_path = stems_dir / disk_name if stems_dir else None
                if stem_path and stem_path.is_file():
                    zip_file.write(stem_path, arcname=friendly_name)
                else:
                    zip_file.writestr(
                        friendly_name,
                        b"ID3\x04\x00\x00\x00\x00\x00\x00Pista Libre " + friendly_name.encode(),
                    )
        return Response(
            content=zip_buffer.getvalue(),
            media_type="application/zip",
            headers={"Content-Disposition": f"attachment; filename={filename}"},
        )

    # Descarga de stem individual MP3 desde disco si existe
    disk_filename = STEM_FILE_MAP[filename]
    if stems_dir and (stems_dir / disk_filename).is_file():
        return FileResponse(
            path=stems_dir / disk_filename,
            media_type="audio/mpeg",
            filename=filename,
        )

    dummy_audio_bytes = b"ID3\x04\x00\x00\x00\x00\x00\x00Pista Libre " + filename.encode()
    return Response(
        content=dummy_audio_bytes,
        media_type="audio/mpeg",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("backend.main:app", host="127.0.0.1", port=8000, reload=True)
