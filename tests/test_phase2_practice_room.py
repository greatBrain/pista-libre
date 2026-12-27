"""Suite de pruebas automatizadas de la Fase 2: Salas de Ensayo Interactivas y Sesiones del Usuario.

Cobertura de riesgos (Regla 9 - Testing):
1. Pruebas de capa de servicio (StorageManager.list_ready_sessions):
   - Mitiga el riesgo de mostrar en la interfaz sesiones corruptas, en progreso o sin archivos de audio físicos.
   - Garantiza el ordenamiento cronológico inverso (las salas más recientes primero).
2. Pruebas de endpoints críticos de Sala de Ensayo (GET /, GET /practice, GET /download):
   - Garantiza que la vista principal liste dinámicamente las "Salas creadas por mí".
   - Garantiza que la vista /practice hidrate correctamente el contrato JSON (#song-config-data) para Howler.js.
   - Garantiza que las descargas funcionen para sesiones personalizadas (?session=).
"""
import io
import json
import re
import time
from pathlib import Path

import pytest
from fastapi import UploadFile
from fastapi.testclient import TestClient

from backend.api.deps import get_audio_service, get_storage_manager
from backend.audio_service import AudioService
from backend.config import settings
from backend.main import app
from backend.schemas import SessionStatus
from backend.storage_manager import SessionNotFoundError, StorageManager

VALID_MP3_BYTES = b"ID3\x04\x00\x00\x00\x00\x00\x00Pista Libre Phase 2 Stem"


def _make_upload(filename: str, content: bytes = VALID_MP3_BYTES) -> UploadFile:
    return UploadFile(filename=filename, file=io.BytesIO(content))


# ============================================================================
# 1. Pruebas de Servicio: Listado y Filtrado de Salas Creadas por el Usuario
# ============================================================================


def test_list_ready_sessions_filters_incomplete_and_sorts_newest_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "mock_demucs", True)
    storage = StorageManager(storage_dir=tmp_path)
    audio_service = AudioService(storage_manager=storage)

    # 1. Sesión que se queda en PENDING (no debe aparecer)
    pending_s = storage.create_session("borrador_incompleto.mp3")
    storage.save_upload_file(pending_s.session_id, _make_upload("borrador_incompleto.mp3"))

    # 2. Sesión en ERROR (no debe aparecer)
    error_s = storage.create_session("cancion_fallida.mp3")
    storage.update_session(error_s.session_id, status=SessionStatus.ERROR, error_message="Fallo")

    # 3. Primera sesión READY completa
    ready_old = storage.create_session("ensayo_antiguo.mp3")
    storage.save_upload_file(ready_old.session_id, _make_upload("ensayo_antiguo.mp3"))
    audio_service.separate_tracks(ready_old.session_id)

    time.sleep(0.05)

    # 4. Segunda sesión READY completa (más reciente). Contenido distinto: con el mismo
    # audio se deduplicaría contra la primera (ver test de caché SHA-256).
    ready_new = storage.create_session("ensayo_reciente.mp3")
    storage.save_upload_file(
        ready_new.session_id, _make_upload("ensayo_reciente.mp3", VALID_MP3_BYTES + b" otra toma")
    )
    audio_service.separate_tracks(ready_new.session_id)

    sessions = storage.list_ready_sessions()
    assert len(sessions) == 2
    assert sessions[0].session_id == ready_new.session_id
    assert sessions[1].session_id == ready_old.session_id


# ============================================================================
# 2. Pruebas de Endpoints Críticos: Vistas e Hidratación de Salas de Ensayo
# ============================================================================


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """Cliente de pruebas con almacenamiento aislado."""
    monkeypatch.setattr(settings, "mock_demucs", True)
    test_storage = StorageManager(storage_dir=tmp_path)
    test_audio_service = AudioService(storage_manager=test_storage)

    app.dependency_overrides[get_storage_manager] = lambda: test_storage
    app.dependency_overrides[get_audio_service] = lambda: test_audio_service
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_home_lists_user_created_rehearsal_rooms(client: TestClient, separate_and_wait) -> None:
    # Crear y separar una sesión real de usuario
    up_res = client.post(
        "/api/sessions/upload",
        files={"file": ("mi_blues_favorito.mp3", VALID_MP3_BYTES, "audio/mpeg")},
    )
    session_id = up_res.json()["session_id"]
    separate_and_wait(client, session_id)

    # Consultar la pantalla de inicio (/)
    home_res = client.get("/")
    assert home_res.status_code == 200
    html = home_res.text
    assert f"/practice?session={session_id}" in html
    assert "Mi Blues Favorito" in html


def test_practice_room_hydrates_real_stems_json_for_user_session(client: TestClient, separate_and_wait) -> None:
    up_res = client.post(
        "/api/sessions/upload",
        files={"file": ("funk_groove.mp3", VALID_MP3_BYTES, "audio/mpeg")},
    )
    session_id = up_res.json()["session_id"]
    separate_and_wait(client, session_id)

    practice_res = client.get(f"/practice?session={session_id}")
    assert practice_res.status_code == 200
    html = practice_res.text

    # Extraer y validar el contrato JSON inyectado en #song-config-data para Howler.js
    match = re.search(
        r'<script id="song-config-data" type="application/json">(.*?)</script>',
        html,
        re.DOTALL,
    )
    assert match is not None
    song_config = json.loads(match.group(1))

    assert song_config["id"] == session_id
    assert song_config["title"] == "Funk Groove"
    assert song_config["stems_ready"] is True
    assert song_config["real_stems"] == {
        "vocals": True,
        "drums": True,
        "bass": True,
        "other": True,
    }
    assert song_config["stems"]["drums"] == f"/storage/{session_id}/stems/drums.mp3"


def test_home_lists_more_than_ten_ready_projects(client: TestClient, separate_and_wait) -> None:
    """Con el antiguo límite de 10, el 11.º proyecto desaparecía de "Mis proyectos" sin aviso."""
    session_ids = []
    for i in range(12):
        # Contenido distinto en cada una: con el mismo audio se deduplicarían por SHA-256
        up_res = client.post(
            "/api/sessions/upload",
            files={"file": (f"tema_{i}.mp3", VALID_MP3_BYTES + f" toma {i}".encode(), "audio/mpeg")},
        )
        session_id = up_res.json()["session_id"]
        assert separate_and_wait(client, session_id)[1]["status"] == "ready"
        session_ids.append(session_id)

    html = client.get("/").text
    for session_id in session_ids:
        assert f"/practice?session={session_id}" in html

    sidebar = _projects_sidebar(html)
    assert re.search(r'<input type="search"[^>]*aria-label="Buscar en mis proyectos"', sidebar)


def _song_config(html: str) -> dict:
    match = re.search(
        r'<script id="song-config-data" type="application/json">(.*?)</script>', html, re.DOTALL
    )
    assert match is not None
    return json.loads(match.group(1))


def test_practice_room_links_original_audio_with_its_real_extension(client: TestClient) -> None:
    """Mientras faltan stems, la sala reproduce el original: un WAV debe enlazarse como original.wav."""
    wav_bytes = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 64
    up_res = client.post(
        "/api/sessions/upload", files={"file": ("ensayo.wav", wav_bytes, "audio/wav")}
    )
    session_id = up_res.json()["session_id"]

    song_config = _song_config(client.get(f"/practice?session={session_id}").text)

    expected = f"/storage/{session_id}/original.wav"
    assert song_config["stems_ready"] is False
    assert song_config["stems"] == {name: expected for name in ("vocals", "drums", "bass", "other")}


def test_practice_room_shows_projects_sidebar_and_marks_open_session(client: TestClient, separate_and_wait) -> None:
    """La sala incluye el panel "Mis proyectos" para cambiar de sesión sin volver al inicio."""
    ids = []
    for name, content in (("tema_uno.mp3", VALID_MP3_BYTES), ("tema_dos.mp3", VALID_MP3_BYTES + b" dos")):
        up = client.post("/api/sessions/upload", files={"file": (name, content, "audio/mpeg")})
        _, separated = separate_and_wait(client, up.json()["session_id"])
        ids.append(separated["session_id"])
    first_id, second_id = ids

    html = client.get(f"/practice?session={first_id}").text
    assert 'aria-label="Mis proyectos"' in html
    sidebar = _projects_sidebar(html)
    assert f'href="/practice?session={second_id}"' in sidebar  # se puede saltar a la otra sesión
    assert sidebar.count('aria-current="page"') == 1
    active_link = sidebar.split('aria-current="page"')[0].rsplit("<a ", 1)[1]
    assert f"/practice?session={first_id}" in active_link

    # Cabecera fija: el buscador está siempre desplegado (sin lupa que lo pliegue) y, con proyectos, activo
    search = re.search(r'<input type="search"[^>]*id="projects-search"[^>]*>', sidebar).group(0)
    assert not re.search(r"\sdisabled[\s>]", search)
    assert "invisible" not in search and 'aria-controls="projects-search"' not in sidebar
    # El "+" de la sala sobraba: la fila "Inicio" de la barra lateral lleva al mismo sitio
    assert 'aria-label="Separar una canción"' not in sidebar

    # Inicio y sala vacía: mismo panel, sin proyecto marcado (la marca es de la fila de la vista)
    for url, view in (("/", "Inicio"), ("/practice", "Sala de ensayo")):
        sidebar = _projects_sidebar(client.get(url).text)
        assert f"/practice?session={first_id}" in sidebar
        assert re.findall(r'aria-current="page"[^>]*>.*?<span>([^<]+)</span>', sidebar, re.S) == [view]


def _projects_sidebar(html: str) -> str:
    """El marcado del panel "Mis proyectos" (la cabecera marca aparte la vista actual)."""
    start = html.index('aria-label="Mis proyectos"')
    return html[start:html.index("</aside>", start)]


def test_practice_without_session_shows_an_empty_state_not_a_fake_console(client: TestClient) -> None:
    """Sin ?session= no hay audio: ni encabezado inventado ("Sesión de Ensayo"), ni consola con una duración
    ficticia que "reproduce" sin sonido; un estado vacío que lleva a elegir o separar una canción."""
    res = client.get("/practice")
    assert res.status_code == 200
    assert "Sesión de Ensayo" not in res.text
    assert "<title>Sala de ensayo – Pista Libre</title>" in res.text
    assert 'id="song-config-data"' not in res.text and "practiceRoom()" not in res.text
    assert "3:45" not in res.text
    headings = re.findall(r"<h1[^>]*>\s*([^<]+?)\s*</h1>", re.sub(r"<dialog\b.*?</dialog>", "", res.text, flags=re.S))
    assert headings == ["Elige un proyecto"]
    assert 'href="/"' in res.text.split("Elige un proyecto")[1]


def test_static_demo_sessions_are_gone(client: TestClient) -> None:
    """Las sesiones demo estáticas fueron retiradas: ni API, ni portadas, ni sala por ?demo=."""
    assert client.get("/api/demos").status_code == 404
    assert client.get("/demos/solution/Solution-hillsong.webp").status_code == 404

    # ?demo= ya no tiene significado: /practice cae en la sala vacía sin rutas a audios demo
    res = client.get("/practice?demo=solution")
    assert res.status_code == 200
    assert "Hillsong United" not in res.text
    assert "/storage/demos/" not in res.text


def test_sha256_cache_reuses_existing_session_without_rerunning_demucs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Subir el mismo audio dos veces devuelve la sesión existente: sin Demucs, sin copiar stems
    y sin dejar la sesión duplicada en disco ni en SQLite."""
    monkeypatch.setattr(settings, "mock_demucs", True)
    storage = StorageManager(storage_dir=tmp_path)
    audio_service = AudioService(storage_manager=storage)

    # 1. Primera subida y separación completa
    first = storage.create_session("primera_toma.mp3")
    storage.save_upload_file(first.session_id, _make_upload("primera_toma.mp3"))
    audio_service.separate_tracks(first.session_id)

    # 2. Segunda subida del MISMO contenido binario (incluso con distinto nombre)
    second = storage.create_session("misma_cancion_otro_nombre.mp3")
    storage.save_upload_file(second.session_id, _make_upload("misma_cancion_otro_nombre.mp3"))

    # Si intentara correr el motor de separación de nuevo, lanzaría excepción
    def fail_if_called(*args, **kwargs):
        raise AssertionError("No debía re-ejecutar la separación si el hash SHA-256 ya existe en caché")

    monkeypatch.setattr(audio_service, "_run_mock_separation", fail_if_called)

    reused = audio_service.separate_tracks(second.session_id)
    assert reused.status == SessionStatus.READY
    assert reused.session_id == first.session_id
    for stem in ("vocals.mp3", "drums.mp3", "bass.mp3", "other.mp3"):
        assert (tmp_path / first.session_id / "stems" / stem).is_file()

    # El duplicado se descarta por completo
    assert not (tmp_path / second.session_id).exists()
    with pytest.raises(SessionNotFoundError):
        storage.get_session(second.session_id)
    assert [s.session_id for s in storage.list_ready_sessions()] == [first.session_id]


def test_manual_deletion_of_storage_directories_self_heals_without_500(
    client: TestClient, tmp_path: Path, separate_and_wait
) -> None:
    """Simula el borrado manual de carpetas dentro de /storage y verifica que refrescar no lance 500."""
    import shutil

    up_res = client.post(
        "/api/sessions/upload",
        files={"file": ("cancion_borrada.mp3", VALID_MP3_BYTES, "audio/mpeg")},
    )
    session_id = up_res.json()["session_id"]
    separate_and_wait(client, session_id)

    # El usuario borra manualmente el directorio de la sesión en /storage
    shutil.rmtree(tmp_path / session_id, ignore_errors=True)

    # Al refrescar Inicio (/) o la Sala (/practice?session=...), debe auto-reconciliar SQLite y responder 200 OK
    home_res = client.get("/")
    assert home_res.status_code == 200
    assert session_id not in home_res.text

    practice_res = client.get(f"/practice?session={session_id}")
    assert practice_res.status_code == 200
    assert "Proyecto no encontrado" in practice_res.text


def test_storage_auto_indexes_preexisting_disk_sessions_for_sha256_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verifica que una carpeta ya separada en disco (sin registro previo en SQLite) sea auto-indexada y reutilizada por SHA-256."""
    monkeypatch.setattr(settings, "mock_demucs", True)
    legacy_id = "11111111-2222-3333-4444-555555555555"
    legacy_dir = tmp_path / legacy_id
    stems_dir = legacy_dir / "stems"
    stems_dir.mkdir(parents=True, exist_ok=True)
    (legacy_dir / "original.mp3").write_bytes(VALID_MP3_BYTES)
    for stem in ("vocals.mp3", "drums.mp3", "bass.mp3", "other.mp3"):
        (stems_dir / stem).write_bytes(VALID_MP3_BYTES)

    # Inicializar StorageManager sobre el directorio donde ya existía esa carpeta
    storage = StorageManager(storage_dir=tmp_path)
    audio_service = AudioService(storage_manager=storage)

    # Subir el mismo archivo en una nueva sesión
    new_session = storage.create_session("copia_de_legacy.mp3")
    storage.save_upload_file(new_session.session_id, _make_upload("copia_de_legacy.mp3"))

    def fail_if_called(*args, **kwargs):
        raise AssertionError("Debió reutilizar los stems de la carpeta preexistente en disco")

    monkeypatch.setattr(audio_service, "_run_mock_separation", fail_if_called)

    reused = audio_service.separate_tracks(new_session.session_id)
    assert reused.status == SessionStatus.READY
    assert reused.session_id == legacy_id
    for stem in ("vocals.mp3", "drums.mp3", "bass.mp3", "other.mp3"):
        assert (stems_dir / stem).is_file()
    assert not (tmp_path / new_session.session_id).exists()




@pytest.mark.parametrize(
    ("url", "current_label", "menu_hidden", "sidebar_nav"),
    [("/", "Inicio", "lg:hidden", "lg:flex"), ("/practice", "Sala de ensayo", "xl:hidden", "xl:flex")],
)
def test_views_live_in_the_sidebar_and_in_a_menu_only_while_it_is_not_beside(
    client: TestClient, url: str, current_label: str, menu_hidden: str, sidebar_nav: str
) -> None:
    """Las vistas están en la barra lateral (como en las apps GNOME con panel lateral), no en la cabecera.
    Mientras la barra lateral no está al lado del contenido (lg en Inicio, xl en la sala), las ofrece el menú
    de la cabecera: nunca hay dos navegaciones visibles a la vez. Ambas marcan la vista actual."""
    html = client.get(url).text
    header = html[html.index("<header"):html.index("</header>")]
    menu_button = re.search(r'<button[^>]*aria-controls="mobile-nav"', header).group(0)
    assert menu_hidden in menu_button
    marked = lambda part: re.findall(r'aria-current="page"[^>]*>.*?<span>([^<]+)</span>', part, re.S)
    assert marked(header) == [current_label]  # solo el menú: la cabecera ya no tiene selector de vistas

    sidebar = _projects_sidebar(html)
    nav = re.search(r'<nav aria-label="Navegación principal" class="([^"]+)"', sidebar)
    assert nav and {"hidden", sidebar_nav} <= set(nav.group(1).split())
    assert marked(sidebar) == [current_label]


def test_projects_sidebar_rows_and_delete_confirmation(client: TestClient, separate_and_wait) -> None:
    """Cada fila: monograma y nombre; borrar pide confirmación en un <dialog> propio, no con confirm()."""
    up = client.post("/api/sessions/upload", files={"file": ("you_rock_my_world.mp3", VALID_MP3_BYTES, "audio/mpeg")})
    _, separated = separate_and_wait(client, up.json()["session_id"])
    session_id = separated["session_id"]

    sidebar = _projects_sidebar(client.get(f"/practice?session={session_id}").text)
    assert "You Rock My World" in sidebar
    assert re.search(r'aria-hidden="true"\s+class="[^"]*">Y</span>', sidebar)  # monograma: la inicial de la canción
    assert "4 pistas" not in sidebar.split("<dialog")[0]  # en la fila es un dato constante: no informa
    assert 'aria-label="Eliminar proyecto You Rock My World"' in sidebar
    assert f'data-session-id="{session_id}"' in sidebar
    assert "<dialog" in sidebar and "showModal()" in sidebar
    assert "confirm(" not in sidebar and "alert(" not in sidebar


def test_practice_tracks_follow_the_single_stem_source(client: TestClient, separate_and_wait) -> None:
    """Las 4 pistas de la sala usan los mismos nombres que el inicio y sus controles se anuncian bien."""
    up = client.post("/api/sessions/upload", files={"file": ("tema.mp3", VALID_MP3_BYTES, "audio/mpeg")})
    _, separated = separate_and_wait(client, up.json()["session_id"])
    html = client.get(f"/practice?session={separated['session_id']}").text

    assert re.findall(r'role="group" aria-label="Pista ([^"]+)"', html) == ["Voz", "Batería", "Bajo", "Otros"]
    for name in ("Voz", "Batería", "Bajo", "Otros"):
        assert f'aria-label="Silenciar {name}"' in html and f'aria-label="Solo de {name}"' in html
        assert f'aria-label="Volumen de {name}"' in html
    assert html.count(':aria-pressed="tracks.') == 8  # M y S de cada pista
    assert re.findall(r'data-waveform data-stem="(\w+)"', html) == ["vocals", "drums", "bass", "other"]
    for old in ("Voces", "Guitarras,teclados", "MUTE"):
        assert old not in html


def test_practice_room_offers_an_ab_loop(client: TestClient, separate_and_wait) -> None:
    """Bucle A-B (paso 13): A y B marcan la posición, un interruptor accesible y una franja sobre las pistas."""
    up = client.post("/api/sessions/upload", files={"file": ("tema.mp3", VALID_MP3_BYTES, "audio/mpeg")})
    _, separated = separate_and_wait(client, up.json()["session_id"])
    html = client.get(f"/practice?session={separated['session_id']}").text

    group = re.search(r'role="group" aria-label="Bucle A-B">(.*?)</div>', html, re.S)
    assert group is not None
    controls = group.group(1)
    assert "markLoopPoint('A')" in controls and "markLoopPoint('B')" in controls
    assert ':disabled="loopA === null"' in controls  # B solo después de A
    assert '@click="toggleLoop()"' in controls and ':aria-pressed="loopOn.toString()"' in controls
    assert ':style="loopBandStyle"' in html  # franja sobre la regla y los carriles


def test_practice_position_is_a_keyboard_ruler_not_a_second_scrubber(client: TestClient, separate_and_wait) -> None:
    """La posición se elige en la regla de tiempo de las pistas (sin deslizador aparte), accesible por teclado."""
    up = client.post("/api/sessions/upload", files={"file": ("tema.mp3", VALID_MP3_BYTES, "audio/mpeg")})
    _, separated = separate_and_wait(client, up.json()["session_id"])
    html = client.get(f"/practice?session={separated['session_id']}").text

    ruler = re.search(r'<div role="slider"[^>]*>', html, re.S)
    assert ruler is not None
    tag = ruler.group(0)
    for attr in ('tabindex="0"', 'aria-label="Posición en la canción"', 'aria-valuemin="0"',
                 ":aria-valuemax=", ":aria-valuenow=", ":aria-valuetext=", '@keydown="onRulerKey($event)"'):
        assert attr in tag
    assert html.count('role="slider"') == 1
    assert 'x-model="playbackProgress"' not in html  # el antiguo deslizador de posición
    assert 'aria-label="Volumen general"' in html and 'aria-label="Volver al inicio"' in html
