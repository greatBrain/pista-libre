"""¿Están los pesos de un modelo de Demucs en disco, o cargarlo los descargará?

demucs.pretrained.get_model busca primero en Hugging Face (adefossez/<repo>: <nombre>.yaml y un
<firma>.safetensors por submodelo) y, si falla, en su repositorio antiguo (dl.fbaipublicfiles.com:
los .yaml de demucs/remote y un .th por submodelo, que torch.hub guarda en <hub>/checkpoints/ con
el nombre del final de la URL). Aquí se miran las dos cachés con las mismas reglas, sin red.
"""
import logging
import os
from pathlib import Path
from urllib.parse import urlparse

logger = logging.getLogger(__name__)


def _hf_cached(model_name: str) -> bool:
    import yaml
    from demucs.hf import DEFAULT_NAMESPACE, hf_repo_name
    from huggingface_hub import try_to_load_from_cache

    repo_id = f"{DEFAULT_NAMESPACE}/{hf_repo_name(model_name)}"
    bag_file = try_to_load_from_cache(repo_id, f"{model_name}.yaml")
    if not isinstance(bag_file, str):
        return False
    with open(bag_file) as file:
        signatures = yaml.safe_load(file)["models"]
    return all(isinstance(try_to_load_from_cache(repo_id, f"{sig}.safetensors"), str) for sig in signatures)


def _legacy_cached(model_name: str) -> bool:
    import torch.hub
    import yaml
    from demucs.pretrained import REMOTE_ROOT, _parse_remote_files

    bag_file = REMOTE_ROOT / f"{model_name}.yaml"
    if not bag_file.is_file():
        return False
    signatures = yaml.safe_load(bag_file.read_text())["models"]
    urls = _parse_remote_files(REMOTE_ROOT / "files.txt")
    checkpoints = Path(torch.hub.get_dir()) / "checkpoints"
    return all(
        sig in urls and (checkpoints / os.path.basename(urlparse(urls[sig]).path)).is_file() for sig in signatures
    )


def weights_cached(model_name: str) -> bool:
    """True si el modelo se puede cargar sin red desde alguna de las dos cachés."""
    try:
        return _hf_cached(model_name) or _legacy_cached(model_name)
    except Exception:
        # Una caché ilegible no debe impedir separar: se trata como no descargado (se intentará con red)
        logger.warning("No se pudo comprobar la caché del modelo %s", model_name, exc_info=True)
        return False
