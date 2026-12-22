"""Pruebas de la descarga por enlace (paso 12). yt-dlp se sustituye por un doble que reproduce lo medido
con yt-dlp 2026.12.12: llama a match_filter con la información incompleta y luego completa (formato
elegido y tamaño), emite eventos de progreso, escribe en paths/outtmpl y deja pasar las excepciones de
match_filter y de los hooks.

Riesgos mitigados:
- Descargar algo que luego se rechaza (demasiado largo, en directo, una lista): se decide antes.
- Un audio sin tamaño declarado (HLS) que llena el disco: se cuentan los bytes.
- Enlaces peligrosos (file://, con credenciales) o imposibles (DRM) que llegan a yt-dlp.
- Otra web usando la app del usuario para descargar.
- Restos en disco (archivos .part, sesiones sin audio) tras cancelar, fallar o reiniciar.
- Descargar otra vez una canción ya separada.
- Un título del sitio que rompe el nombre del proyecto o lo disfraza.
"""
import io
import threading
import time
from pathlib import Path
from typing import Any, Optional

import pytest
from fastapi.testclient import TestClient

from backend.api.deps import get_audio_service, get_link_import_service, get_storage_manager
from backend.audio_service import AudioService
from backend.config import settings
from backend.errors import ErrorCode
from backend.jobs import download_queue
from backend.link_download import LinkDownloader, LinkRejected, check_link, classify_download_error, clean_title
from backend.link_import import LinkImportService
from backend.main import app
from backend.schemas import SessionStatus
from backend.storage_manager import StorageManager

YT_URL = "https://www.youtube.com/watch?v=C_JOQDSTfpw"
AUDIO = b"\x00\x00\x00\x18ftypM4A " + b"audio" * 200


class FakeSite:
    """Lo que "responde" el sitio en cada prueba, y lo que pasó (cuántas descargas, con qué opciones)."""

    def __init__(self) -> None:
        self.info: dict[str, Any] = {
            "extractor_key": "Youtube", "id": "C_JOQDSTfpw", "title": "Kevin MacLeod ~ Pamgaea",
            "duration": 169, "live_status": "not_live", "ext": "m4a", "format_id": "140", "filesize": len(AUDIO),
        }
        self.payload = AUDIO
        self.chunks = 4
        self.declare_size = True
        self.error: Optional[BaseException] = None
        self.playlist = False
        self.downloads = 0
        self.chunks_sent = 0
        self.params: list[dict] = []
        self.pause_at_chunk: Optional[int] = None
        self.paused = threading.Event()
        self.release = threading.Event()

    def factory(self, params: dict[str, Any]) -> "FakeYoutubeDL":
        self.params.append(params)
        return FakeYoutubeDL(self, params)


class FakeYoutubeDL:
    def __init__(self, site: FakeSite, params: dict[str, Any]) -> None:
        self.site, self.params = site, params

    def __enter__(self) -> "FakeYoutubeDL":
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def extract_info(self, url: str, download: bool = True) -> dict[str, Any]:
        site, params = self.site, self.params
        if site.error is not None:
            raise site.error
        if site.playlist:
            entry = {"_type": "url", "id": "otra", "url": "https://www.youtube.com/watch?v=otra"}
            params["match_filter"](entry, incomplete={"formats"})
            return {"_type": "playlist", "entries": [entry]}
        info = dict(site.info)
        params["match_filter"](info, incomplete={"formats"})
        params["match_filter"](info, incomplete=False)
        site.downloads += 1
        home = Path(params["paths"]["home"])
        target = home / params["outtmpl"]["default"].replace("%(ext)s", info["ext"])
        part = target.with_name(target.name + ".part")
        step = max(1, len(site.payload) // site.chunks)
        with open(part, "wb") as handle:
            for index, start in enumerate(range(0, len(site.payload), step), start=1):
                handle.write(site.payload[start:start + step])
                site.chunks_sent += 1
                event = {"status": "downloading", "downloaded_bytes": min(start + step, len(site.payload))}
                if site.declare_size:
                    event["total_bytes"] = len(site.payload)
                for hook in params["progress_hooks"]:
                    hook(event)
                if site.pause_at_chunk == index:
                    site.paused.set()
                    assert site.release.wait(timeout=10)
        part.replace(target)
        for hook in params["progress_hooks"]:
            hook({"status": "finished", "downloaded_bytes": len(site.payload)})
        info["requested_downloads"] = [{"filepath": str(target)}]
        return info


@pytest.fixture()
def site(monkeypatch: pytest.MonkeyPatch) -> FakeSite:
    fake = FakeSite()
    monkeypatch.setattr("backend.link_download._default_factory", fake.factory)
    monkeypatch.setattr("backend.link_import.link_download_available", lambda: True)
    return fake


@pytest.fixture()
def storage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> StorageManager:
    monkeypatch.setattr(settings, "mock_demucs", True)
    return StorageManager(storage_dir=tmp_path)


@pytest.fixture()
def client(storage: StorageManager, site: FakeSite) -> TestClient:
    service = AudioService(storage_manager=storage)
    app.dependency_overrides[get_storage_manager] = lambda: storage
    app.dependency_overrides[get_audio_service] = lambda: service
    app.dependency_overrides[get_link_import_service] = lambda: LinkImportService(storage, service)
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def _post(client: TestClient, url: str = YT_URL, **extra: Any):
    return client.post("/api/sessions/from-url", json={"url": url, **extra})


def _wait(client: TestClient, session_id: str, statuses=("ready", "error", "pending"), timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        session = client.get(f"/api/sessions/{session_id}").json()
        if session.get("status") in statuses:
            return session
        time.sleep(0.01)
    raise AssertionError(f"{session_id} no terminó")


def _session_dirs(storage: StorageManager) -> list[Path]:
    return [p for p in storage.storage_dir.iterdir() if p.is_dir()]


# ============================================================================
# 1. El enlace, antes de usar la red
# ============================================================================


@pytest.mark.parametrize("url", [
    "https://www.youtube.com/watch?v=C_JOQDSTfpw", "https://youtu.be/C_JOQDSTfpw",
    "https://soundcloud.com/user-231592479/kevin-macleod-hustle", "http://192.168.1.10/musica/tema.mp3",
    "https://open.spotify.com/episode/abc123",  # podcast: sin DRM
    "  https://youtu.be/C_JOQDSTfpw  ",
])
def test_valid_links_pass(url: str) -> None:
    assert check_link(url) == url.strip()


@pytest.mark.parametrize(("url", "code"), [
    ("", ErrorCode.INVALID_URL), ("hola", ErrorCode.INVALID_URL), ("youtube.com/watch?v=x", ErrorCode.INVALID_URL),
    ("file:///C:/Windows/win.ini", ErrorCode.INVALID_URL), ("javascript:alert(1)", ErrorCode.INVALID_URL),
    ("ftp://example.com/a.mp3", ErrorCode.INVALID_URL), ("https://user:secret@example.com/a.mp3", ErrorCode.INVALID_URL),
    ("https://token@example.com/a.mp3", ErrorCode.INVALID_URL),
    ("https://example.com/a b.mp3", ErrorCode.INVALID_URL), ("https://example.com:puerto/a.mp3", ErrorCode.INVALID_URL),
    ("https://example.com/" + "a" * 2100, ErrorCode.INVALID_URL),
    ("https://open.spotify.com/track/4u7EnebtmKWzUH433cf5Qv", ErrorCode.DRM_PROTECTED),
    ("https://open.spotify.com/intl-es/album/1", ErrorCode.DRM_PROTECTED),
    ("https://music.apple.com/es/album/x/1", ErrorCode.DRM_PROTECTED),
])
def test_invalid_links_are_rejected_with_their_reason(url: str, code: ErrorCode) -> None:
    with pytest.raises(LinkRejected) as caught:
        check_link(url)
    assert caught.value.code is code


def test_spotify_message_names_the_service() -> None:
    with pytest.raises(LinkRejected) as caught:
        check_link("https://open.spotify.com/track/1")
    assert "Spotify" in caught.value.message and "DRM" in caught.value.message


def test_title_cleaning() -> None:
    assert clean_title("Kevin MacLeod ~ Pamgaea", "x") == "Kevin MacLeod ~ Pamgaea"  # tal cual
    assert clean_title("AC/DC - Thunderstruck", "x") == "AC∕DC - Thunderstruck"  # sin barras de ruta
    assert clean_title("cancion\u202egpj.exe", "x") == "canciongpj.exe"  # sin inversión de dirección
    assert clean_title("  dos   espacios\n\t", "x") == "dos espacios"
    assert len(clean_title("x" * 500, "y")) == 120
    assert clean_title("\x00\x07", "youtube.com") == "youtube.com"
    assert clean_title(None, "youtube.com") == "youtube.com"


# ============================================================================
# 2. Camino feliz
# ============================================================================


def test_link_is_downloaded_named_after_its_title_and_separated(client: TestClient, storage: StorageManager, site: FakeSite) -> None:
    res = _post(client, profile="fast")
    assert res.status_code == 202
    created = res.json()
    assert created["status"] == "downloading" and created["source_url"] == YT_URL
    assert created["original_filename"] == "youtube.com"  # provisional: el sitio, sin "www."

    session = _wait(client, created["session_id"])
    assert session["status"] == "ready", session
    assert session["original_filename"] == "Kevin MacLeod ~ Pamgaea.m4a"
    session_dir = storage.storage_dir / session["session_id"]
    assert (session_dir / "original.m4a").read_bytes() == AUDIO  # tal cual, sin recodificar
    assert not (session_dir / "download.tmp").exists()
    assert storage.has_complete_stems(session["session_id"])
    # "Mis proyectos" lo muestra con el título del sitio exacto (no "Kevin Macleod ~ Pamgaea")
    assert "Kevin MacLeod ~ Pamgaea" in client.get("/partials/projects").text
    assert "Kevin MacLeod ~ Pamgaea" in client.get(f"/practice?session={session['session_id']}").text


def test_safe_yt_dlp_options(client: TestClient, site: FakeSite) -> None:
    _wait(client, _post(client).json()["session_id"])
    params = site.params[0]
    assert params["noplaylist"] is True and params["extract_flat"] == "in_playlist"
    assert params["enable_file_urls"] is False and params["cachedir"] is False
    assert params["format"] == "bestaudio/best" and "postprocessors" not in params  # sin recodificar
    assert params["outtmpl"]["default"] == "download.%(ext)s"  # el título nunca llega al disco
    assert set(params["js_runtimes"]) >= {"deno", "node"}
    assert params["socket_timeout"] == settings.download_socket_timeout_seconds


def test_progress_is_reported_while_downloading(client: TestClient, site: FakeSite) -> None:
    site.pause_at_chunk = 2
    session_id = _post(client).json()["session_id"]
    assert site.paused.wait(timeout=10)
    during = client.get(f"/api/sessions/{session_id}").json()
    assert during["status"] == "downloading" and during["phase"] == "fetching"
    assert 0 < during["progress"] <= 0.2  # la descarga ocupa el primer 20 %
    assert during["original_filename"].startswith("Kevin MacLeod ~ Pamgaea")  # el título, ya durante la descarga
    site.release.set()
    assert _wait(client, session_id)["status"] == "ready"


def test_webm_audio_is_kept_as_is(client: TestClient, storage: StorageManager, site: FakeSite) -> None:
    site.info.update(ext="webm", format_id="251")
    session = _wait(client, _post(client).json()["session_id"])
    assert session["status"] == "ready"
    assert storage.find_original_audio(session["session_id"]).name == "original.webm"


# ============================================================================
# 3. Rechazos: antes de descargar siempre que se pueda
# ============================================================================


@pytest.mark.parametrize(("url", "code"), [
    ("no es un enlace", "invalid_url"), ("https://open.spotify.com/track/1", "drm_protected"),
])
def test_invalid_link_creates_nothing(client: TestClient, storage: StorageManager, url: str, code: str) -> None:
    res = _post(client, url=url)
    assert res.status_code == 400 and res.json()["code"] == code
    assert _session_dirs(storage) == []


@pytest.mark.parametrize(("change", "code"), [
    ({"duration": 16 * 60}, "too_long"),
    ({"live_status": "is_live"}, "live_stream"),
    ({"live_status": "is_upcoming"}, "live_stream"),
    ({"filesize": 200 * 1024 * 1024}, "too_large"),
    ({"has_drm": True}, "drm_protected"),
])
def test_rejected_before_downloading(client: TestClient, storage: StorageManager, site: FakeSite, change: dict, code: str) -> None:
    site.info.update(change)
    session = _wait(client, _post(client).json()["session_id"])
    assert session["status"] == "error" and session["error_code"] == code
    assert site.downloads == 0  # no se descargó ni un byte
    assert storage.find_original_audio(session["session_id"]) is None


def test_too_long_message_gives_both_durations(client: TestClient, site: FakeSite) -> None:
    site.info["duration"] = 16 * 60
    session = _wait(client, _post(client).json()["session_id"])
    assert session["error_message"] == "La canción dura 16:00 min y el máximo es de 15:00 min."


def test_playlist_is_rejected_without_resolving_it(client: TestClient, site: FakeSite) -> None:
    site.playlist = True
    session = _wait(client, _post(client).json()["session_id"])
    assert session["error_code"] == "playlist" and site.downloads == 0


def test_size_is_enforced_while_downloading_when_not_declared(
    client: TestClient, storage: StorageManager, site: FakeSite, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Como HLS: sin tamaño ni estimación, el límite lo ponen los bytes que llegan."""
    monkeypatch.setattr(settings, "max_upload_size_bytes", 2000)
    site.info["filesize"] = None
    site.declare_size = False
    site.payload = b"x" * 5000
    session = _wait(client, _post(client).json()["session_id"])
    assert session["error_code"] == "too_large"
    # Se corta en cuanto se pasa (2.º trozo de 1250 bytes), no al terminar: un flujo sin fin no llena el disco
    assert site.chunks_sent == 2
    session_dir = storage.storage_dir / session["session_id"]
    assert list(session_dir.iterdir()) == []  # ni .part ni carpeta de trabajo


def test_audio_rejected_by_ffprobe_after_download(
    client: TestClient, storage: StorageManager, site: FakeSite, monkeypatch: pytest.MonkeyPatch
) -> None:
    """El sitio no dijo la duración: la validación de siempre (paso 08) la comprueba tras descargar."""
    from backend.storage_manager import AudioProbe

    site.info["duration"] = None
    monkeypatch.setattr(StorageManager, "probe_audio", lambda self, path: AudioProbe(True, 1000.0))
    session = _wait(client, _post(client).json()["session_id"])
    assert session["error_code"] == "too_long"
    assert storage.find_original_audio(session["session_id"]) is None


# ============================================================================
# 4. Errores del sitio y de la red (cadenas como las que produce yt-dlp)
# ============================================================================


def _download_error(cause: BaseException) -> BaseException:
    from yt_dlp.utils import DownloadError, ExtractorError

    extractor = ExtractorError("Unable to download webpage", cause=cause)
    return DownloadError("ERROR: algo", exc_info=(type(extractor), extractor, None))


def _http_error(status: int) -> BaseException:
    from yt_dlp.networking import Response
    from yt_dlp.networking.exceptions import HTTPError

    return HTTPError(Response(io.BytesIO(b""), "https://x", {}, status=status, reason="r"))


def test_error_classification() -> None:
    from yt_dlp.networking.exceptions import TransportError
    from yt_dlp.utils import DownloadError, ExtractorError, GeoRestrictedError, UnsupportedError

    cases = [
        (_download_error(TransportError(cause=ConnectionRefusedError())), ErrorCode.NETWORK),
        (_download_error(TransportError(cause=OSError("getaddrinfo failed"))), ErrorCode.NETWORK),
        (_download_error(_http_error(404)), ErrorCode.PRIVATE_OR_RESTRICTED),
        (_download_error(_http_error(503)), ErrorCode.NETWORK),
        (_download_error(_http_error(429)), ErrorCode.NETWORK),
        (DownloadError("x", exc_info=(UnsupportedError, UnsupportedError("https://example.com/"), None)), ErrorCode.INVALID_URL),
        (DownloadError("x", exc_info=(GeoRestrictedError, GeoRestrictedError("geo"), None)), ErrorCode.PRIVATE_OR_RESTRICTED),
        (DownloadError("x", exc_info=(ExtractorError, ExtractorError("Private video", expected=True), None)), ErrorCode.PRIVATE_OR_RESTRICTED),
        (DownloadError("x", exc_info=(ExtractorError, ExtractorError("bug del extractor"), None)), ErrorCode.DOWNLOAD_FAILED),
        (OSError(28, "No space left on device"), ErrorCode.DISK_FULL),
    ]
    for exc, code in cases:
        assert classify_download_error(exc).code is code, (exc, code)
    # Mensajes concretos según la respuesta, y la causa técnica solo para el log
    forbidden = classify_download_error(_download_error(_http_error(403)))
    assert "no permite descargar" in forbidden.message and "HTTP 403" in forbidden.detail
    assert "ya no existe" in classify_download_error(_download_error(_http_error(404))).message


def test_site_error_reaches_the_session(client: TestClient, storage: StorageManager, site: FakeSite) -> None:
    from yt_dlp.networking.exceptions import TransportError

    site.error = _download_error(TransportError(cause=ConnectionRefusedError()))
    session = _wait(client, _post(client).json()["session_id"])
    assert session["status"] == "error" and session["error_code"] == "network"
    assert "conexión" in session["error_message"]


def test_downloader_without_file_is_a_failure(tmp_path: Path) -> None:
    """Si yt-dlp termina sin archivo (p. ej. su max_filesize lo omite en silencio), no se da por bueno."""

    class NoFile(FakeYoutubeDL):
        def extract_info(self, url: str, download: bool = True) -> dict[str, Any]:
            return {"extractor_key": "Generic", "id": "x", "title": "t"}

    site = FakeSite()
    downloader = LinkDownloader(lambda params: NoFile(site, params))
    with pytest.raises(LinkRejected) as caught:
        downloader.fetch(YT_URL, tmp_path / "w", on_progress=lambda *a: None, check_cancel=lambda: None)
    assert caught.value.code is ErrorCode.DOWNLOAD_FAILED


# ============================================================================
# 5. Cancelar, cola llena, duplicados, seguridad y arranque
# ============================================================================


def test_cancel_during_download_leaves_nothing(client: TestClient, storage: StorageManager, site: FakeSite) -> None:
    site.pause_at_chunk = 1
    session_id = _post(client).json()["session_id"]
    assert site.paused.wait(timeout=10)
    assert client.post(f"/api/sessions/{session_id}/cancel").status_code == 202
    site.release.set()
    session = _wait(client, session_id)
    assert session["status"] == "pending"  # cancelada, no error
    assert list((storage.storage_dir / session_id).iterdir()) == []
    assert "Kevin MacLeod" not in client.get("/partials/projects").text


def test_cancel_while_waiting_and_queue_limit(
    client: TestClient, storage: StorageManager, site: FakeSite, monkeypatch: pytest.MonkeyPatch
) -> None:
    site.pause_at_chunk = 1
    monkeypatch.setattr(download_queue, "_max_pending", 3)
    first = _post(client).json()["session_id"]
    assert site.paused.wait(timeout=10)
    # El doble se detiene en todas: la 2.ª ocupa el otro worker y la 3.ª espera
    second = _post(client, url="https://youtu.be/b").json()["session_id"]
    third = _post(client, url="https://youtu.be/c").json()["session_id"]
    full = _post(client, url="https://youtu.be/d")
    assert full.status_code == 429 and full.json()["code"] == "too_many_downloads"
    assert len(_session_dirs(storage)) == 3  # la rechazada no deja sesión

    cancelled = client.post(f"/api/sessions/{third}/cancel")
    assert cancelled.status_code == 202 and cancelled.json()["status"] == "pending"  # al instante
    site.release.set()
    for session_id in (first, second):
        assert _wait(client, session_id)["status"] == "ready"


def test_same_content_is_not_downloaded_twice(client: TestClient, storage: StorageManager, site: FakeSite) -> None:
    first = _wait(client, _post(client).json()["session_id"])
    assert site.downloads == 1
    # Otra forma de enlazar el mismo vídeo: mismo extractor e id
    second_id = _post(client, url="https://youtu.be/C_JOQDSTfpw?t=10").json()["session_id"]
    second = _wait(client, second_id)
    assert site.downloads == 1  # no se volvió a descargar
    assert second["session_id"] == first["session_id"] and second["status"] == "ready"
    assert len(_session_dirs(storage)) == 1


def test_other_profile_is_downloaded_again(client: TestClient, storage: StorageManager, site: FakeSite) -> None:
    _wait(client, _post(client, profile="fast").json()["session_id"])
    _wait(client, _post(client, profile="balanced").json()["session_id"])
    assert site.downloads == 2 and len(_session_dirs(storage)) == 2


def test_same_audio_from_another_site_reuses_the_separation(client: TestClient, storage: StorageManager, site: FakeSite) -> None:
    first = _wait(client, _post(client).json()["session_id"])
    site.info.update(extractor_key="Generic", id="espejo")
    second = _wait(client, _post(client, url="https://mirror.example/tema.m4a").json()["session_id"])
    assert site.downloads == 2  # otro sitio: se descarga, y el hash descubre que es el mismo audio
    assert second["session_id"] == first["session_id"]
    assert len(_session_dirs(storage)) == 1


def test_other_websites_cannot_request_downloads(client: TestClient, storage: StorageManager) -> None:
    res = client.post("/api/sessions/from-url", json={"url": YT_URL}, headers={"Origin": "https://evil.example"})
    assert res.status_code == 403 and res.json()["code"] == "forbidden_origin"
    assert _session_dirs(storage) == []
    same = client.post("/api/sessions/from-url", json={"url": YT_URL}, headers={"Origin": "http://testserver"})
    assert same.status_code == 202


def test_disk_full_and_missing_yt_dlp(client: TestClient, storage: StorageManager, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "min_free_disk_bytes", 10**18)
    assert _post(client).status_code == 507
    monkeypatch.undo()
    monkeypatch.setattr(settings, "mock_demucs", True)
    monkeypatch.setattr("backend.link_import.link_download_available", lambda: False)
    res = _post(client)
    assert res.status_code == 503 and res.json()["code"] == "link_unavailable"
    assert _session_dirs(storage) == []


def test_restart_resumes_downloads_and_purges_failed_ones(storage: StorageManager, site: FakeSite) -> None:
    interrupted = storage.create_session("youtube.com", source_url=YT_URL)
    storage.update_session(interrupted.session_id, status=SessionStatus.DOWNLOADING)
    (storage.storage_dir / interrupted.session_id / "download.tmp").mkdir()
    (storage.storage_dir / interrupted.session_id / "download.tmp" / "download.m4a.part").write_bytes(b"a medias")
    failed = storage.create_session("youtube.com", source_url="https://youtu.be/x")
    storage.update_session(failed.session_id, status=SessionStatus.ERROR, error_message="m", error_code="network")
    # Cancelada durante la separación: ya tenía su audio, pero reintentar el enlace crea otra sesión
    cancelled = storage.create_session("Tema.m4a", source_url="https://youtu.be/y")
    (storage.storage_dir / cancelled.session_id / "original.m4a").write_bytes(AUDIO)
    uploaded = storage.create_session("mia.mp3")  # una subida en error no se toca
    storage.update_session(uploaded.session_id, status=SessionStatus.ERROR, error_message="m", error_code="unknown")

    service = AudioService(storage_manager=storage)
    app.dependency_overrides[get_storage_manager] = lambda: storage
    app.dependency_overrides[get_audio_service] = lambda: service
    app.dependency_overrides[get_link_import_service] = lambda: LinkImportService(storage, service)
    try:
        with TestClient(app) as client:
            assert _wait(client, interrupted.session_id)["status"] == "ready"
            assert client.get(f"/api/sessions/{failed.session_id}").status_code == 404
            assert client.get(f"/api/sessions/{cancelled.session_id}").status_code == 404
            assert not (storage.storage_dir / cancelled.session_id).exists()
            assert client.get(f"/api/sessions/{uploaded.session_id}").json()["status"] == "error"
    finally:
        app.dependency_overrides.clear()
