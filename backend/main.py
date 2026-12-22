"""Punto de entrada principal del servidor FastAPI para Pista Libre.

Responsabilidad:
- Inicializar la aplicación FastAPI.
- Configurar middleware de CORS para desarrollo local.
- Servir las vistas modulares del frontend como plantillas Jinja2.
- Servir recursos estáticos (CSS, JS) y almacenamiento local de audio.
- Exponer el endpoint de salud del sistema (/health).
- Al arrancar (lifespan): precargar el modelo de Demucs y reencolar las separaciones y descargas
  interrumpidas; al apagar, detener ambas colas.
"""
import io
import logging
import shutil
import threading
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from fastapi import FastAPI, HTTPException, Request, Response, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from jinja2.filters import do_title

from backend.asset_urls import make_asset_url
from backend.config import PROFILES, settings
from backend.model_cache import weights_cached
from backend.schemas import HealthResponse
from backend.api.routes.sessions import router as sessions_router
from backend.api.deps import get_storage_manager
from backend.api.errors import ApiError, api_error_handler
from backend.api.upload_limit import UploadSizeLimitMiddleware
from backend.audio_service import AudioService
from backend.jobs import download_queue, separation_queue
from backend.link_download import JS_RUNTIMES, link_download_available
from backend.link_import import LinkImportService
from backend.schemas import SessionResponse
from backend.storage_manager import StorageManager, SessionNotFoundError, ffprobe_available

logger = logging.getLogger(__name__)


# 0. Ciclo de vida: tareas de arranque antes de aceptar peticiones
@asynccontextmanager
async def lifespan(app: FastAPI):
    # Se respeta el override de dependencias: los tests arrancan la app con un almacenamiento aislado
    storage_factory = app.dependency_overrides.get(get_storage_manager, get_storage_manager)

    if not settings.mock_demucs:
        # Hilo daemon: el servidor responde ya y el apagado no espera a una descarga de pesos en curso
        threading.Thread(target=AudioService.preload_model, name="demucs-preload", daemon=True).start()

    # Las separaciones que un reinicio dejó a medias vuelven a la cola, en su orden de llegada
    try:
        storage = storage_factory()
        audio_service = AudioService(storage_manager=storage)
        for session_id in storage.recover_interrupted_sessions():
            separation_queue.submit(session_id, audio_service.run_queued_separation)
        LinkImportService(storage=storage, audio_service=audio_service).recover()
    except Exception:
        logger.exception("No se pudieron recuperar las sesiones interrumpidas al arrancar.")
    _log_link_download_support()

    yield

    # Lo que espera en las colas sigue como "queued"/"downloading" en la base y se retoma al arrancar
    separation_queue.shutdown()
    download_queue.shutdown()


def _log_link_download_support() -> None:
    """Avisa al arrancar de lo que falta para descargar desde enlaces (el detalle, en el README)."""
    if not link_download_available():
        logger.warning("yt-dlp no está instalado: la descarga por enlace está desactivada.")
        return
    found = [name for name in JS_RUNTIMES if shutil.which(name)]
    if found:
        logger.info("Descarga por enlace lista (JavaScript para YouTube: %s).", found[0])
    else:
        logger.warning(
            "No hay Deno ni Node.js: yt-dlp necesita uno para YouTube y sin él puede dejar de funcionar. "
            "Instala Deno (recomendado por yt-dlp) o Node.js."
        )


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
# Errores de la API con código estable: {"detail": mensaje, "code": código} (paso 09)
app.add_exception_handler(ApiError, api_error_handler)

# 2. Configuración de CORS para desarrollo local
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 2b. Límite de tamaño de la subida aplicado mientras llega el cuerpo, no después (ver upload_limit.py)
app.add_middleware(
    UploadSizeLimitMiddleware,
    path="/api/sessions/upload",
    max_file_bytes=lambda: settings.max_upload_size_bytes,
)

# 3. Motor de plantillas Jinja2
templates = Jinja2Templates(directory=str(settings.templates_dir))
# Límites de subida para la interfaz: salen de la configuración (MAX_DURATION_SECONDS) y no se duplican
templates.env.globals["upload_limits"] = {
    "max_minutes": settings.max_duration_seconds // 60,
    "max_bytes": settings.max_upload_size_bytes,
    "max_mb": settings.max_upload_size_bytes // (1024 * 1024),
}
# Nombre de cada perfil de calidad, para "Mis proyectos" (dos versiones de una canción se distinguen por él)
templates.env.globals["profile_labels"] = {key.value: profile.label for key, profile in PROFILES.items()}
# URLs de estáticos con la huella de su contenido: un CSS/JS editado no se queda en la caché del navegador
templates.env.globals["asset_url"] = make_asset_url({
    "/static/css/": settings.frontend_dir / "css",
    "/static/js/": settings.frontend_dir / "js",
    "/assets/": settings.frontend_dir / "assets",
})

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
        ffmpeg_available=ffprobe_available(),
        link_download_available=link_download_available(),
    )

# 6. Vistas del Frontend servidas por plantillas Jinja2

STEM_NAMES: tuple[str, ...] = ("vocals", "drums", "bass", "other")


def project_title(session: SessionResponse) -> str:
    """Nombre del proyecto. Una canción descargada usa el título del sitio tal cual ("AC∕DC", "MacLeod");
    un archivo subido, su nombre arreglado ("you_rock_my_world.mp3" → "You Rock My World")."""
    stem = Path(session.original_filename).stem
    if session.source_url:
        return stem
    # El filtro "title" de Jinja, el que usaba la barra lateral: respeta los apóstrofos ("Don't", no "Don'T")
    return do_title(stem.replace("_", " "))


templates.env.globals["project_title"] = project_title
templates.env.globals["link_download_available"] = link_download_available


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


def _projects_panel_context(storage: StorageManager) -> dict:
    """Lo que necesita el panel "Mis proyectos" en cualquier página que lo incluya."""
    return {"user_sessions": storage.list_ready_sessions(), "storage_usage": storage.storage_usage()}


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
            "separation_profiles": _separation_profiles(storage),
            "default_profile": settings.default_profile.value,
            **_projects_panel_context(storage),
        },
    )


def _separation_profiles(storage: StorageManager) -> list[dict]:
    """Perfiles para el selector, con el RTF con el que la página estima cuánto tardará cada uno: el de las
    últimas separaciones del perfil en esta máquina o, si aún no hay ninguna, el de referencia. `cached`
    dice si el modelo ya está en disco; si no, la primera separación con ese perfil lo descarga."""
    measured = storage.repository.measured_rtf()
    return [
        {
            "key": key.value,
            "label": profile.label,
            "rtf": round(measured.get(key, profile.reference_rtf), 3),
            "cached": settings.mock_demucs or weights_cached(profile.model),
        }
        for key, profile in PROFILES.items()
    ]


@app.get("/partials/projects", response_class=HTMLResponse, include_in_schema=False)
async def serve_projects_panel(
    request: Request,
    storage: StorageManager = Depends(get_storage_manager),
) -> HTMLResponse:
    """Solo el panel "Mis proyectos" del Inicio: la página lo pide al terminar una separación para mostrar
    el proyecto nuevo sin recargar (el panel se pinta en el servidor, con la misma plantilla)."""
    return templates.TemplateResponse(
        request=request,
        name="components/demo_sessions.html",
        context={"active_tab": "home", **_projects_panel_context(storage)},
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
            title = project_title(user_session)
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
                "profile": user_session.profile.value,
                "duration_seconds": user_session.duration_seconds,
            }
        except (SessionNotFoundError, OSError):
            song_info = _empty_song_info(title="Proyecto no encontrado", duration="0:00")
    else:
        # Sin sesión seleccionada: sin título; la plantilla muestra "Elige un proyecto" (sin audio ni duración)
        song_info = _empty_song_info(title="", duration="0:00")

    return templates.TemplateResponse(
        request=request,
        name="practice.html",
        context={
            "active_tab": "practice",
            "song_info": song_info,
            # Separar la canción en otra calidad (como un proyecto nuevo), con el tiempo estimado de cada una
            "separation_profiles": _separation_profiles(storage),
            # Panel lateral "Mis proyectos": cambiar de sesión sin volver al inicio
            **_projects_panel_context(storage),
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
