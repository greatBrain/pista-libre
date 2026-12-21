"""Paso 11: perfiles de calidad (Rápido / Equilibrado / Máxima).

Cobertura:
1. La migración v5 deja las sesiones anteriores como "fast", el perfil con el que se separaron.
2. La reutilización por SHA-256 exige el mismo perfil: dos versiones de una canción conviven.
3. El perfil por defecto, el que pide POST /separate y el que conserva una sesión ya separada.
4. El RTF medido por perfil (mediana de las últimas separaciones) con el que se estima el tiempo.
5. Cada perfil llega a Demucs con su modelo y sus parámetros, y la caché guarda como máximo 2 modelos.
6. La primera vez, el modelo se descarga con red y la barra lo dice; el selector avisa de la descarga.
7. Separar en otra calidad una canción ya separada crea una versión nueva sin tocar la original.
"""
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.api.deps import get_audio_service, get_storage_manager
from backend.audio_service import AudioService
from backend.config import PROFILES, ProfileKey, settings
from backend.main import app
from backend.repository import MIGRATIONS, SessionRepository
from backend.schemas import SessionResponse, SessionStatus
from backend.storage_manager import StorageManager

SONG = b"ID3\x04\x00\x00\x00\x00\x00\x00Pista Libre Profiles Test"


@pytest.fixture()
def storage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> StorageManager:
    monkeypatch.setattr(settings, "mock_demucs", True)
    return StorageManager(storage_dir=tmp_path)


@pytest.fixture()
def client(storage: StorageManager) -> TestClient:
    audio_service = AudioService(storage_manager=storage)
    app.dependency_overrides[get_storage_manager] = lambda: storage
    app.dependency_overrides[get_audio_service] = lambda: audio_service
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def _upload(client: TestClient, content: bytes = SONG) -> str:
    res = client.post("/api/sessions/upload", files={"file": ("tema.mp3", content, "audio/mpeg")})
    assert res.status_code == 201
    return res.json()["session_id"]


def _separate(client: TestClient, session_id: str, profile: str | None, separate_and_wait) -> dict:
    """POST /separate?profile=… y espera a que termine."""
    _, session = separate_and_wait(client, session_id, profile=profile)
    assert session["status"] == "ready"
    return session


# --- 1. Migración ------------------------------------------------------------------------------------

def test_migration_v5_marks_previous_sessions_as_fast(tmp_path: Path) -> None:
    db_path = tmp_path / "v4.db"
    with sqlite3.connect(db_path) as conn:
        for statements in MIGRATIONS[:4]:
            for sql in statements:
                conn.execute(sql)
        conn.execute("PRAGMA user_version = 4")
        conn.execute(
            "INSERT INTO sessions (session_id, original_filename, file_hash, status, created_at, updated_at)"
            " VALUES ('s1', 'tema.mp3', 'abc', 'ready', 1, 1)"
        )
    conn.close()

    repo = SessionRepository(db_path=db_path)

    assert repo.get("s1").profile is ProfileKey.FAST
    assert repo.find_ready_by_hash("abc", ProfileKey.FAST, exclude_session_id="") == ["s1"]
    assert repo.measured_rtf() == {}  # sin tiempo de separación guardado no hay medida


# --- 2. Reutilización por (hash, perfil) -------------------------------------------------------------

def test_same_song_in_two_profiles_coexists_and_each_is_reused(
    client: TestClient, storage: StorageManager, separate_and_wait
) -> None:
    fast = _separate(client, _upload(client), "fast", separate_and_wait)

    # La misma canción con otro perfil se separa de nuevo, como otro proyecto
    balanced_id = _upload(client)
    balanced = _separate(client, balanced_id, "balanced", separate_and_wait)
    assert balanced["session_id"] == balanced_id != fast["session_id"]
    assert balanced["profile"] == "balanced"

    # Con un perfil ya separado, se reutiliza esa versión y la subida nueva se descarta
    again_id = _upload(client)
    reused = _separate(client, again_id, "balanced", separate_and_wait)
    assert reused["session_id"] == balanced_id
    assert client.get(f"/api/sessions/{again_id}").status_code == 404

    listed = {s.session_id: s.profile for s in storage.list_ready_sessions()}
    assert listed == {fast["session_id"]: ProfileKey.FAST, balanced_id: ProfileKey.BALANCED}
    page = client.get("/").text
    assert "Rápido" in page and "Equilibrado" in page  # "Mis proyectos" distingue las dos versiones


# --- 3. Perfil por defecto, perfil pedido y perfil de una sesión ya separada --------------------------

def test_separate_without_profile_uses_the_default(client: TestClient, separate_and_wait) -> None:
    assert settings.default_profile is ProfileKey.FAST  # el de siempre: la app no se vuelve más lenta
    session_id = _upload(client)
    assert client.get(f"/api/sessions/{session_id}").json()["profile"] == "fast"
    assert _separate(client, session_id, None, separate_and_wait)["profile"] == "fast"


def test_configured_default_profile_applies_to_new_sessions(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, separate_and_wait
) -> None:
    """DEMUCS_PROFILE cambia el perfil de las canciones que no piden otro."""
    monkeypatch.setattr(settings, "default_profile", ProfileKey.BALANCED)
    assert _separate(client, _upload(client), None, separate_and_wait)["profile"] == "balanced"


@pytest.mark.parametrize(("value", "expected"), [(None, ProfileKey.FAST), (" MAX ", ProfileKey.MAX), ("ultra", ProfileKey.FAST)])
def test_default_profile_setting(value: str | None, expected: ProfileKey) -> None:
    from backend.config import _default_profile

    assert _default_profile(value) is expected


def test_separate_endpoint_saves_the_requested_profile(
    client: TestClient, storage: StorageManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Sin worker: solo interesa lo que se guarda al encolar
    monkeypatch.setattr("backend.audio_service.separation_queue.submit", lambda *args: None)
    session_id = _upload(client)

    res = client.post(f"/api/sessions/{session_id}/separate?profile=max")

    assert res.status_code == 202
    assert res.json()["profile"] == "max"
    assert storage.get_session(session_id).profile is ProfileKey.MAX


def test_unknown_profile_is_rejected(client: TestClient) -> None:
    session_id = _upload(client)
    assert client.post(f"/api/sessions/{session_id}/separate?profile=ultra").status_code == 422


def test_ready_session_keeps_its_profile(client: TestClient, separate_and_wait) -> None:
    """Sus pistas son de un perfil: pedir otro no puede cambiar la etiqueta sin volver a separarlas."""
    session_id = _upload(client)
    _separate(client, session_id, "fast", separate_and_wait)

    res = client.post(f"/api/sessions/{session_id}/separate?profile=max")

    assert res.status_code == 200
    assert res.json()["profile"] == "fast"


# --- 4. RTF medido para estimar el tiempo ------------------------------------------------------------

def _finished(repo: SessionRepository, session_id: str, profile: ProfileKey, audio: float, took: float) -> None:
    repo.create(SessionResponse(session_id=session_id, original_filename="x.mp3", profile=profile))
    repo.update(session_id, SessionStatus.READY, duration_seconds=audio, separation_seconds=took)


def test_measured_rtf_is_the_median_of_the_last_five_per_profile(tmp_path: Path) -> None:
    repo = SessionRepository(db_path=tmp_path / "db.sqlite")
    # La más antigua (RTF 9, una separación con la máquina ocupada) queda fuera de las 5 últimas
    for i, rtf in enumerate([9.0, 0.5, 0.6, 3.0, 0.55, 0.7]):
        _finished(repo, f"f{i}", ProfileKey.FAST, audio=100.0, took=100.0 * rtf)
    _finished(repo, "b0", ProfileKey.BALANCED, audio=200.0, took=180.0)

    measured = repo.measured_rtf()

    assert measured[ProfileKey.FAST] == pytest.approx(0.6)  # mediana de 0.5, 0.6, 3.0, 0.55, 0.7
    assert measured[ProfileKey.BALANCED] == pytest.approx(0.9)
    assert ProfileKey.MAX not in measured


def test_home_page_estimates_with_measured_rtf_or_reference(client: TestClient, storage: StorageManager) -> None:
    _finished(storage.repository, "medida", ProfileKey.BALANCED, audio=100.0, took=150.0)

    page = client.get("/").text

    assert "&#34;rtf&#34;: 1.5" in page  # Equilibrado: el medido en esta máquina
    assert f"&#34;rtf&#34;: {PROFILES[ProfileKey.MAX].reference_rtf}" in page  # Máxima: sin medidas, la referencia


def test_separation_time_is_saved_only_when_it_is_known(storage: StorageManager) -> None:
    """El modo simulado no mide nada: no debe contaminar la estimación."""
    session = storage.create_session("tema.mp3")
    storage.update_session(session.session_id, SessionStatus.READY, duration_seconds=100.0, separation_seconds=50.0)
    storage.update_session(session.session_id, SessionStatus.READY)  # sin dato: conserva el anterior

    assert storage.repository.measured_rtf() == {settings.default_profile: pytest.approx(0.5)}


# --- 5. Del perfil a Demucs ----------------------------------------------------------------------------

class _FakeSeparator:
    created: list[dict] = []

    def __init__(self, **kwargs) -> None:
        _FakeSeparator.created.append(kwargs)
        self.model = object()
        self.updates: list[dict] = []

    def update_parameter(self, **kwargs) -> None:
        self.updates.append(kwargs)


@pytest.fixture()
def fake_demucs(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    import demucs.api
    import torch

    _FakeSeparator.created = []
    monkeypatch.setattr(demucs.api, "Separator", _FakeSeparator)
    monkeypatch.setattr(torch.cuda, "is_available", lambda: False)
    monkeypatch.setattr(AudioService, "_separator_cache", {})
    monkeypatch.setattr(AudioService, "_device", "cpu")
    monkeypatch.setattr(AudioService, "_optimize_loaded_model", staticmethod(lambda model: None))
    monkeypatch.setattr(AudioService, "_install_cancel_hooks", staticmethod(lambda model: 0))
    monkeypatch.setattr(settings, "demucs_device", "auto")
    return _FakeSeparator.created


@pytest.mark.parametrize("key", list(ProfileKey))
def test_each_profile_reaches_demucs_with_its_model_and_parameters(fake_demucs: list[dict], key: ProfileKey) -> None:
    profile = PROFILES[key]

    AudioService._get_separator(profile)

    created = fake_demucs[0]
    assert (created["model"], created["overlap"], created["segment"]) == (profile.model, profile.overlap, profile.segment)
    assert created["shifts"] == 0  # en CPU nunca: multiplican el tiempo


def test_separator_cache_keeps_the_default_model_and_the_last_one(fake_demucs: list[dict]) -> None:
    default = PROFILES[settings.default_profile]
    others = [p for p in PROFILES.values() if p.model != default.model]

    AudioService._get_separator(default)
    AudioService._get_separator(others[0])
    AudioService._get_separator(others[1])

    assert set(AudioService._separator_cache) == {default.model, others[1].model}
    # Volver a un modelo en caché no lo recarga: solo le aplica los parámetros de su perfil
    cached = AudioService._separator_cache[default.model]
    AudioService._get_separator(default)
    assert len(fake_demucs) == 3
    assert cached.updates[-1]["overlap"] == default.overlap


# --- 6. Descarga del modelo la primera vez ----------------------------------------------------------------

def test_weights_cached_finds_the_legacy_cache_and_needs_every_submodel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """htdemucs_ft: 4 submodelos .th en <torch hub>/checkpoints (el repositorio antiguo de Demucs)."""
    import torch.hub
    import yaml
    from demucs.pretrained import REMOTE_ROOT, _parse_remote_files

    from backend import model_cache

    monkeypatch.setattr(model_cache, "_hf_cached", lambda name: False)
    monkeypatch.setattr(torch.hub, "get_dir", lambda: str(tmp_path))
    urls = _parse_remote_files(REMOTE_ROOT / "files.txt")
    files = [tmp_path / "checkpoints" / urls[sig].rsplit("/", 1)[1]
             for sig in yaml.safe_load((REMOTE_ROOT / "htdemucs_ft.yaml").read_text())["models"]]
    (tmp_path / "checkpoints").mkdir()
    for file in files[:-1]:
        file.write_bytes(b"x")

    assert model_cache.weights_cached("htdemucs_ft") is False  # falta un submodelo
    files[-1].write_bytes(b"x")
    assert model_cache.weights_cached("htdemucs_ft") is True
    assert model_cache.weights_cached("modelo_que_no_existe") is False


@pytest.mark.parametrize("cached", [True, False])
def test_model_loads_offline_only_when_its_weights_are_on_disk(
    fake_demucs: list[dict], monkeypatch: pytest.MonkeyPatch, cached: bool
) -> None:
    """Sin red con los pesos en disco (sin consultas ni reintentos); con red si faltan. Si faltan y se
    cargara sin red, Hugging Face fallaría y Demucs los bajaría igualmente de su repositorio antiguo."""
    import huggingface_hub.constants

    import demucs.api

    offline_at_load: list[bool] = []

    class _OfflineRecorder(_FakeSeparator):
        def __init__(self, **kwargs) -> None:
            offline_at_load.append(huggingface_hub.constants.HF_HUB_OFFLINE)
            super().__init__(**kwargs)

    monkeypatch.setattr(demucs.api, "Separator", _OfflineRecorder)
    monkeypatch.setattr("backend.audio_service.weights_cached", lambda model: cached)

    AudioService._get_separator(PROFILES[ProfileKey.MAX])

    assert offline_at_load == [cached]


def test_engine_announces_the_download_phase(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """La barra dice "Descargando el modelo" mientras se descarga, no "Separando"."""
    from backend.progress import Phase, progress_registry

    phases: list[Phase] = []

    def loader(cls, profile=None):
        phases.append(progress_registry.get("sesion").phase)
        raise RuntimeError("fin de la prueba")

    monkeypatch.setattr(AudioService, "_separator_cache", {})
    monkeypatch.setattr("backend.audio_service.weights_cached", lambda model: False)
    monkeypatch.setattr(AudioService, "_get_separator", classmethod(loader))
    service = AudioService(storage_manager=StorageManager(storage_dir=tmp_path))

    with pytest.raises(Exception):
        service._run_demucs_engine("sesion", tmp_path / "x.mp3", tmp_path, PROFILES[ProfileKey.MAX])
    progress_registry.clear("sesion")

    assert phases == [Phase.DOWNLOADING]


def test_selector_says_which_profiles_need_a_download(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "mock_demucs", False)
    monkeypatch.setattr("backend.main.weights_cached", lambda model: model != PROFILES[ProfileKey.MAX].model)

    page = client.get("/").text

    assert page.count("&#34;cached&#34;: true") == 2
    assert page.count("&#34;cached&#34;: false") == 1


# --- 7. Separar en otra calidad una canción ya separada -----------------------------------------------

def test_reseparate_creates_a_new_version_and_keeps_the_original(
    client: TestClient, storage: StorageManager, monkeypatch: pytest.MonkeyPatch, separate_and_wait, tmp_path: Path
) -> None:
    source = _separate(client, _upload(client), "fast", separate_and_wait)
    monkeypatch.setattr("backend.audio_service.separation_queue.submit", lambda *args: None)  # sin worker

    res = client.post(f"/api/sessions/{source['session_id']}/reseparate?profile=max")

    assert res.status_code == 202
    copy = res.json()
    assert copy["session_id"] != source["session_id"]
    assert (copy["profile"], copy["status"], copy["original_filename"]) == ("max", "queued", "tema.mp3")
    assert (tmp_path / copy["session_id"] / "original.mp3").read_bytes() == SONG  # su propia copia
    assert storage.repository.get_file_hash(copy["session_id"]) == storage.repository.get_file_hash(source["session_id"])
    unchanged = client.get(f"/api/sessions/{source['session_id']}").json()
    assert (unchanged["status"], unchanged["profile"]) == ("ready", "fast")


def test_reseparate_into_an_existing_version_opens_it(
    client: TestClient, storage: StorageManager, separate_and_wait
) -> None:
    fast = _separate(client, _upload(client), "fast", separate_and_wait)
    balanced = _separate(client, _upload(client), "balanced", separate_and_wait)

    res = client.post(f"/api/sessions/{fast['session_id']}/reseparate?profile=balanced")

    assert res.status_code == 200
    assert res.json()["session_id"] == balanced["session_id"]
    assert len(storage.list_ready_sessions()) == 2  # la copia se descartó
    assert len([d for d in storage.storage_dir.iterdir() if d.is_dir()]) == 2


def test_reseparate_errors(client: TestClient, storage: StorageManager, monkeypatch: pytest.MonkeyPatch) -> None:
    session_id = _upload(client)
    assert client.post("/api/sessions/no-existe/reseparate?profile=max").status_code == 404
    assert client.post(f"/api/sessions/{session_id}/reseparate").status_code == 422  # el perfil es obligatorio

    monkeypatch.setattr(settings, "min_free_disk_bytes", 2**62)
    res = client.post(f"/api/sessions/{session_id}/reseparate?profile=max")
    assert (res.status_code, res.json()["code"]) == (507, "disk_full")
    assert len([d for d in storage.storage_dir.iterdir() if d.is_dir()]) == 1  # sin sesión a medias


def test_practice_room_offers_the_other_profiles(client: TestClient, separate_and_wait) -> None:
    session = _separate(client, _upload(client), "balanced", separate_and_wait)

    page = client.get(f"/practice?session={session['session_id']}").text

    assert "Separada en calidad Equilibrado" in page
    assert "Separar en Rápido" in page and "Separar en Máxima" in page
    assert "Separar en Equilibrado" not in page
