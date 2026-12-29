"""Compila el CSS de Tailwind (frontend/css/tailwind.css) con su CLI standalone: sin Node ni CDN.

Uso:  python scripts/build_css.py           (una vez, minificado)
      python scripts/build_css.py --watch   (recompila al guardar plantillas o app.js)

La primera vez descarga el ejecutable de Tailwind de su release en GitHub y verifica su suma SHA-256
(pytailwindcss, en requirements-dev.txt). El CSS compilado se versiona: ejecutar la app no requiere esto.
"""
import sys
from pathlib import Path

import pytailwindcss

TAILWIND_VERSION = "v3.4.17"  # la que servía el CDN; tailwind.config.js usa la sintaxis de la v3
ROOT = Path(__file__).resolve().parents[1]
OUTPUT = "frontend/css/tailwind.css"


def main() -> int:
    args = ["--config", "tailwind.config.js", "--output", OUTPUT, "--minify", *sys.argv[1:]]
    return pytailwindcss.run(args, cwd=ROOT, live_output=True, auto_install=True, version=TAILWIND_VERSION).returncode


if __name__ == "__main__":
    sys.exit(main())
