"""Página de inicio (UI-03): lo que la interfaz promete coincide con lo que el servidor hace."""

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.api.deps import get_storage_manager
from backend.main import STEM_FILE_MAP, app
from backend.storage_manager import StorageManager


@pytest.fixture()
def home_html(tmp_path: Path) -> str:
    app.dependency_overrides[get_storage_manager] = lambda: StorageManager(storage_dir=tmp_path)
    try:
        return TestClient(app).get("/").text
    finally:
        app.dependency_overrides.clear()


def _decision_dialog(html: str) -> str:
    start = html.index('<dialog aria-labelledby="decision-title"')
    return html[start:html.index("</dialog>", start)]


@pytest.mark.parametrize("installed", [True, False])
def test_link_tab_depends_on_yt_dlp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, installed: bool) -> None:
    """Con yt-dlp, la pestaña "Desde enlace" funciona y tiene su campo y el aviso de derechos; sin él, se ve
    desactivada y dice por qué (no "Próximamente": el paso 12 ya existe)."""
    monkeypatch.setattr("backend.main.link_download_available", lambda: installed)
    import backend.main as main

    main.templates.env.globals["link_download_available"] = lambda: installed
    try:
        app.dependency_overrides[get_storage_manager] = lambda: StorageManager(storage_dir=tmp_path)
        html = TestClient(app).get("/").text
    finally:
        app.dependency_overrides.clear()
        main.templates.env.globals["link_download_available"] = main.link_download_available
    tab = re.search(r'<button[^>]*id="source-tab-url"[^>]*>', html).group(0)
    assert "Próximamente" not in html
    assert 'id="link-url"' in html and "Usa solo contenido que tengas derecho a descargar." in html
    if installed:
        assert not re.search(r"\sdisabled[\s>]", tab) and "selectSource('url')" in tab
    else:
        assert re.search(r"\sdisabled[\s>]", tab) and 'aria-disabled="true"' in tab
        assert "Requiere yt-dlp" in html


def test_every_download_in_the_result_dialog_is_served_by_the_server(home_html: str) -> None:
    dialog = _decision_dialog(home_html)
    files = re.findall(r"'/download/([^'?]+)'", dialog)
    assert sorted(files) == sorted([*STEM_FILE_MAP, "stems-completos.zip"])
    assert "Audio HQ" not in dialog  # nada de etiquetas que no corresponden a un dato real


def _stems_overview(html: str) -> str:
    start = html.index('<section aria-labelledby="stems-overview-title"')
    return html[start:html.index("</section>", start)]


def test_the_four_stems_are_information_outside_the_upload_card(home_html: str) -> None:
    """Las 4 pistas informan de lo que se obtiene: fuera de la tarjeta de subida (dentro parecían botones de
    ella), después de la acción principal, y sin nada que invite a pulsarlas."""
    overview = _stems_overview(home_html)
    card_start = home_html.index('<section aria-label="Canción a separar"')
    card = home_html[card_start:home_html.index("</section>", card_start)]
    assert "Voz" not in card and "Batería" not in card
    assert home_html.index("Separar pistas") < home_html.index('aria-labelledby="stems-overview-title"')
    assert ">Obtendrás 4 pistas separadas</h2>" in overview
    # Qué se puede hacer con ellas: solo lo que existe (volumen por pista en la sala y descarga en MP3)
    assert "Ajusta el volumen de cada una en la Sala de ensayo o descárgalas en MP3." in overview
    assert "Voz principal y coros" in overview  # qué contiene cada una, no solo su nombre
    assert not re.search(r"<(button|a)\b|cursor-pointer|hover:|shadow", overview)


def test_stems_use_one_name_each_across_the_page(home_html: str) -> None:
    """Las 4 pistas se llaman igual en la tarjeta y en el diálogo (antes: Voz / Voz Principal, Bajo / Bajo Eléctrico)."""
    dialog = _decision_dialog(home_html)
    overview = _stems_overview(home_html)
    for name in ("Voz", "Batería", "Bajo", "Otros"):
        assert f">{name}</span>" in overview
        assert f">{name}</span>" in dialog
    for old in ("Voz Principal", "Bajo Eléctrico", "Otros (Teclados/Guitarra)"):
        assert old not in home_html


def test_projects_panel_partial_lists_the_new_project(tmp_path, monkeypatch, separate_and_wait) -> None:
    """Al terminar una separación, el Inicio pide /partials/projects para mostrar el proyecto sin recargar."""
    from fastapi.testclient import TestClient

    from backend.api.deps import get_audio_service, get_storage_manager
    from backend.audio_service import AudioService
    from backend.config import settings
    from backend.main import app
    from backend.storage_manager import StorageManager

    monkeypatch.setattr(settings, "mock_demucs", True)
    storage = StorageManager(storage_dir=tmp_path)
    app.dependency_overrides[get_storage_manager] = lambda: storage
    app.dependency_overrides[get_audio_service] = lambda: AudioService(storage_manager=storage)
    try:
        with TestClient(app) as client:
            empty = client.get("/partials/projects").text
            assert "No hay proyectos" in empty
            # Sin proyectos el buscador sigue en su sitio, pero desactivado
            search = re.search(r'<input type="search"[^>]*id="projects-search"[^>]*>', empty).group(0)
            assert re.search(r"\sdisabled[\s>]", search)
            up = client.post("/api/sessions/upload", files={"file": ("nueva_toma.mp3", b"ID3\x04\x00\x00\x00\x00\x00\x00toma", "audio/mpeg")})
            session_id = up.json()["session_id"]
            separate_and_wait(client, session_id)
            panel = client.get("/partials/projects").text
    finally:
        app.dependency_overrides.clear()

    assert '<aside id="projects-panel" aria-label="Mis proyectos"' in panel
    assert "<html" not in panel  # solo el panel, no la página
    assert f'href="/practice?session={session_id}"' in panel
    assert "Nueva Toma" in panel


def test_home_alpine_component_survives_html_parsing(home_html: str) -> None:
    """El componente del Inicio vive en un atributo x-data entre comillas dobles: una comilla doble dentro
    del código lo corta y el resto se pinta como texto. Se comprueba como lo lee el navegador."""
    from html.parser import HTMLParser

    values: list[str] = []

    class Collector(HTMLParser):
        def handle_starttag(self, tag, attrs):
            values.extend(v for k, v in attrs if k == "x-data" and v)

    Collector().feed(home_html)
    component = next((v for v in values if "startSeparation" in v), "")
    assert "async refreshProjects()" in component
    assert component.rstrip().endswith("}")
    assert "this.failSeparation(err);" in component.split("async startSeparation()")[1]
    panel = next((v for v in values if "confirmDelete" in v), "")
    assert "filter()" in panel and panel.rstrip().endswith("}")
    # Ningún componente de la página (cabecera, panel, inicio) queda cortado
    assert len(values) >= 3
    assert all(v.rstrip().endswith(("}", ")")) for v in values)


def test_storage_usage_counts_project_files_and_reports_the_disk(tmp_path: Path) -> None:
    """Lo que ocupan los proyectos es la suma real de sus archivos; libre y total, los del disco."""
    session_dir = tmp_path / "abc" / "stems"
    session_dir.mkdir(parents=True)
    (tmp_path / "abc" / "original.mp3").write_bytes(b"x" * 300)
    (session_dir / "vocals.mp3").write_bytes(b"x" * 700)

    usage = StorageManager(storage_dir=tmp_path).storage_usage()

    assert usage.projects_bytes >= 1000  # la base SQLite, si vive aquí, también cuenta: es espacio de la app
    assert 0 < usage.free_bytes <= usage.total_bytes
    assert usage.can_upload is True


def test_projects_panel_shows_storage_and_warns_when_uploads_are_blocked(tmp_path: Path, monkeypatch) -> None:
    """El pie del panel dice cuánto ocupa la app y cuánto queda; si no hay sitio para subir, lo dice antes de
    que el usuario lo descubra con un error (mismo umbral que el 507 de la subida)."""
    from backend.config import settings

    app.dependency_overrides[get_storage_manager] = lambda: StorageManager(storage_dir=tmp_path)
    try:
        with TestClient(app) as client:
            panel = client.get("/partials/projects").text
            assert "Pista Libre ocupa" in panel and "libres de" in panel
            assert "Borra proyectos antiguos" not in panel

            monkeypatch.setattr(settings, "min_free_disk_bytes", 10**18)
            panel = client.get("/partials/projects").text
    finally:
        app.dependency_overrides.clear()

    assert "Sin espacio para subir canciones. Borra proyectos antiguos." in panel



def test_main_component_reaches_the_browser_whole(home_html: str) -> None:
    """El componente de la página vive dentro del atributo x-data="{...}": unas comillas dobles en su código
    (un comentario basta) cortan el atributo y Alpine no arranca, sin ningún error en la consola."""
    from html.parser import HTMLParser

    found: list[str] = []

    class Finder(HTMLParser):
        def handle_starttag(self, tag, attrs):
            for name, value in attrs:
                if name == "x-data" and value and "selectSource" in value:
                    found.append(value)

    Finder().feed(home_html)
    assert len(found) == 1
    component = found[0].strip()
    assert component.startswith("{") and component.endswith("}")
    assert "startLinkSeparation" in component and "applyServerProgress" in component
