"""Shared MFLUX download presets and discovery of complete TTYTools snapshots."""
from pathlib import Path

import model_download_hf as hf
import model_download_queue as queue
import model_repository as common


IMAGE_MODELS = (
    ("FLUX.2 Klein 4B", "flux2-klein-4b", "q8"),
    ("FLUX.2 Klein 9B", "flux2-klein-9b", "q6"),
    ("FLUX 3 Image Klein", "flux-3-image-klein", "q8"),
    ("Qwen-Image 2.1", "qwen-image-2-1", "q6"),
    ("Qwen-Image 2.1 Turbo", "qwen-image-2-1-turbo", "q6"),
)
IMAGE_PRECISIONS = ("q3", "q4", "q5", "q6", "q8", "bf16")

# Repository slugs and CLI --base-model values differ for FLUX 3 and Qwen.
_CLI = {
    "flux2-klein-4b": ("flux2-klein-4b", "mflux-generate-flux2"),
    "flux2-klein-9b": ("flux2-klein-9b", "mflux-generate-flux2"),
    "flux-3-image-klein": ("flux3-image-klein", "mflux-generate-flux3"),
    "qwen-image-2-1": ("qwen-image-2.1", "mflux-generate-qwen-2.1"),
    "qwen-image-2-1-turbo": ("qwen-image-2.1-turbo", "mflux-generate-qwen-2.1"),
}


def _presets():
    for title, slug, _ in IMAGE_MODELS:
        base, command = _CLI[slug]
        for precision in IMAGE_PRECISIONS:
            name = f"{slug}-mflux-{precision}"
            relative = Path("mflux-community") / name / f"IMAGE-{precision.upper()}"
            yield relative, (f"{title} · {precision.upper()}", base, command)


# Publication and service discovery must agree on the exact repo and precision.
PRESETS = dict(_presets())


def valid_snapshot(folder: Path) -> bool:
    try:
        return (folder.is_dir() and folder.resolve() == folder
                and (folder / "transformer").is_dir() and not (folder / "unet").exists()
                and not hf.check_image_folder(folder) and not any(folder.rglob("*.aria2")))
    except (OSError, RuntimeError, ValueError):
        return False


def _roots():
    try:
        yield "内置", common.configured_path(common.LOCAL_MODELS_CONFIG, common.DEFAULT_LOCAL_MODELS)
    except (OSError, ValueError):
        pass
    try:
        external = queue.configured_repository()
        if external is not None:
            yield "外置", external
    except (OSError, RuntimeError, ValueError):
        pass  # An offline or unverified volume must not hide local snapshots.


def list_models(model_id=None) -> list[dict]:
    """Return local CLI targets only. Check indexes and filenames, not weight contents."""
    models = {}
    for origin, root in _roots():
        for relative, (label, base, command) in PRESETS.items():
            name = relative.parent.name
            if name in models or (model_id is not None and model_id != name):
                continue
            folder = root / relative
            if not valid_snapshot(folder):
                continue
            models[name] = {
                "id": name, "label": f"{label} · {origin}",
                "path": str(folder), "base": base, "command": command,
            }
            if model_id is not None:
                return [models[name]]
    return list(models.values())
