"""Lo que hace falta para distribuir la app: funciona sin internet, solo atiende a su propia página y
el entorno (desarrollo o producción) y la carpeta de datos se eligen sin tocar el código."""
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.config import parse_environment, parse_hosts, settings
from backend.main import app, log_config

ROOT = Path(__file__).resolve().parents[1]
EXTERNAL = re.compile(r"""(?:src|href)=["'](?:https?:)?//""")
LOCAL_REF = re.compile(r"""(?:src|href)=["'](/[^"'?#]*)""")


@pytest.fixture
def web() -> TestClient:
    return TestClient(app)


@pytest.mark.parametrize("path", ["/", "/practice", "/practice?session=no-existe"])
def test_pages_load_nothing_from_the_internet(web: TestClient, path: str) -> None:
    html = web.get(path).text
    assert not EXTERNAL.findall(html)
    # Y todo lo local existe: un archivo de vendor/ olvidado rompería la página sin internet
    for ref in set(LOCAL_REF.findall(html)):
        assert web.get(ref).status_code == 200, ref


def test_stylesheets_load_nothing_from_the_internet() -> None:
    for css in (ROOT / "frontend" / "css").glob("*.css"):
        assert not re.search(r"url\(\s*['\"]?(?:https?:)?//", css.read_text(encoding="utf-8")), css.name


def test_compiled_tailwind_css_is_up_to_date() -> None:
    """El CSS versionado es el que sale de las plantillas actuales: una clase nueva sin recompilar no
    tendría estilo. Necesita la CLI de Tailwind (requirements-dev.txt y una primera compilación)."""
    pytailwindcss = pytest.importorskip("pytailwindcss")
    from pytailwindcss.utils import get_bin_path

    sys.path.insert(0, str(ROOT / "scripts"))
    from build_css import OUTPUT, TAILWIND_VERSION

    if not get_bin_path(TAILWIND_VERSION).exists():
        pytest.skip("Sin la CLI de Tailwind: python scripts/build_css.py la descarga")
    with tempfile.TemporaryDirectory() as tmp:
        fresh = Path(tmp) / "tailwind.css"
        pytailwindcss.run(
            ["--config", "tailwind.config.js", "--output", str(fresh), "--minify"],
            cwd=ROOT,
            version=TAILWIND_VERSION,
        )
        assert fresh.read_text(encoding="utf-8") == (ROOT / OUTPUT).read_text(encoding="utf-8"), (
            "frontend/css/tailwind.css no está al día: ejecuta python scripts/build_css.py"
        )


def test_unknown_host_header_is_rejected() -> None:
    """DNS rebinding: una web cuyo dominio apunta a 127.0.0.1 llega con su propio nombre en Host."""
    assert TestClient(app, base_url="http://evil.example").get("/").status_code == 400
    assert TestClient(app, base_url="http://testserver").get("/").status_code == 200


def test_other_websites_cannot_change_data(client: TestClient) -> None:
    files = {"file": ("tema.mp3", b"ID3" + b"\x00" * 64, "audio/mpeg")}
    evil = {"Origin": "https://evil.example"}
    assert client.post("/api/sessions/upload", files=files, headers=evil).status_code == 403
    session_id = client.post("/api/sessions/upload", files=files).json()["session_id"]

    deleted = client.delete(f"/api/sessions/{session_id}", headers=evil)
    assert deleted.status_code == 403 and deleted.json()["code"] == "forbidden_origin"
    assert client.post(f"/api/sessions/{session_id}/separate", headers=evil).status_code == 403

    # Leer no cambia nada; y la API no se abre a otras webs con CORS
    read = client.get(f"/api/sessions/{session_id}", headers=evil)
    assert read.status_code == 200 and "access-control-allow-origin" not in read.headers
    assert client.delete(f"/api/sessions/{session_id}", headers={"Origin": "http://testserver"}).status_code == 204


def test_environment_and_hosts_parsing() -> None:
    assert parse_environment(None) == "development"
    assert parse_environment(" Production ") == "production"
    with pytest.raises(ValueError):
        parse_environment("prod")  # un error de tecleo no arranca en modo desarrollo
    assert parse_hosts(None) == ["localhost", "127.0.0.1"]
    assert parse_hosts("Pista.Example, 192.168.1.20,") == ["pista.example", "192.168.1.20"]


def test_development_serves_api_docs(web: TestClient) -> None:
    assert settings.is_development and web.get("/docs").status_code == 200


def test_production_and_data_dir_come_from_the_environment(tmp_path: Path) -> None:
    """Se comprueba en un proceso aparte: la configuración se lee al importar la app."""
    code = (
        "import json; from backend.main import app; from backend.config import settings as s; "
        "print(json.dumps([app.docs_url, app.openapi_url, str(s.storage_dir), str(s.db_path)]))"
    )
    env = {"PISTA_ENV": "production", "PISTA_DATA_DIR": str(tmp_path)}
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=120,
        env={**__import__("os").environ, **env},
    )
    assert result.returncode == 0, result.stderr
    docs, openapi, storage_dir, db_path = json.loads(result.stdout.strip().splitlines()[-1])
    assert docs is None and openapi is None
    assert Path(storage_dir) == tmp_path / "storage" and Path(db_path) == tmp_path / "data" / "pista_libre.db"


def test_app_logs_reach_the_console() -> None:
    assert log_config()["loggers"]["backend"]["level"] == "INFO"
