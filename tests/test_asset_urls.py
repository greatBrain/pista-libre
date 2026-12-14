"""URLs versionadas de los estáticos: un CSS/JS editado no puede quedarse en la caché del navegador."""

import os
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.api.deps import get_storage_manager
from backend.asset_urls import make_asset_url
from backend.main import app
from backend.storage_manager import StorageManager


def test_url_carries_a_content_fingerprint_that_changes_with_the_file(tmp_path: Path) -> None:
    css = tmp_path / "style.css"
    css.write_text("body { color: red; }")
    asset_url = make_asset_url({"/static/css/": tmp_path})

    first = asset_url("/static/css/style.css")
    assert re.fullmatch(r"/static/css/style\.css\?v=[0-9a-f]{10}", first)
    assert asset_url("/static/css/style.css") == first  # sin cambios, misma URL: la caché sigue sirviendo

    css.write_text("body { color: blue; }")
    stat = css.stat()
    os.utime(css, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))  # por si el reloj no avanzó
    assert asset_url("/static/css/style.css") != first


def test_missing_file_is_not_versioned(tmp_path: Path) -> None:
    asset_url = make_asset_url({"/static/css/": tmp_path})
    assert asset_url("/static/css/nope.css") == "/static/css/nope.css"


@pytest.mark.parametrize("url", ["/static/css/../secret.txt", "/otro/prefijo.css"])
def test_rejects_paths_outside_the_mounted_directories(tmp_path: Path, url: str) -> None:
    (tmp_path / "css").mkdir()
    (tmp_path / "secret.txt").write_text("x")
    asset_url = make_asset_url({"/static/css/": tmp_path / "css"})
    with pytest.raises(ValueError):
        asset_url(url)


def test_pages_link_versioned_css_and_js_that_the_server_serves(tmp_path: Path) -> None:
    app.dependency_overrides[get_storage_manager] = lambda: StorageManager(storage_dir=tmp_path)
    try:
        client = TestClient(app)
        html = client.get("/").text
    finally:
        app.dependency_overrides.clear()
    for prefix in ("/static/css/style.css", "/static/js/app.js"):
        match = re.search(re.escape(prefix) + r"\?v=[0-9a-f]{10}", html)
        assert match, prefix
        assert client.get(match.group(0)).status_code == 200
