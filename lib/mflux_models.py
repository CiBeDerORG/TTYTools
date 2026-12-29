"""Shared MFLUX download presets and discovery of complete TTYTools snapshots."""
import json
from pathlib import Path

import model_download_hf as hf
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


def _external_root():
    saved = common.configured_path(common.REPOSITORY_CONFIG)
    if saved is None or saved.parts[:2] != ("/", "Volumes"):
        return saved

    # A different disk may now have the same name. Only use the saved volume
    # identity, and never mount a disk on behalf of a model listing request.
    from model_download_queue import mounted_repository

    record = json.loads(common.REPOSITORY_CONFIG.with_suffix(".volume.json").read_text(encoding="utf-8"))
    if (not isinstance(record, dict) or record.get("saved_path") != str(saved)
            or not isinstance(record.get("uuid"), str) or not record["uuid"]
            or record.get("relative") != str(Path(*saved.parts[3:]))):
        return None
    return mounted_repository(record, mount_if_needed=False)


def _roots():
    try:
        yield "内置", common.configured_path(common.LOCAL_MODELS_CONFIG, common.DEFAULT_LOCAL_MODELS)
    except (OSError, ValueError):
        pass
    try:
        external = _external_root()
        if external is not None:
            yield "外置", external
    except (OSError, RuntimeError, ValueError):
        pass  # An offline or unverified volume must not hide local snapshots.


def list_models(model_id=None) -> list[dict]:
    """Return local CLI targets only. Check indexes and filenames, not weight contents."""
    models = {}
    for origin, root in _roots():
        for title, slug, _ in IMAGE_MODELS:
            base, command = _CLI[slug]
            for precision in IMAGE_PRECISIONS:
                name = f"{slug}-mflux-{precision}"
                if name in models or (model_id is not None and model_id != name):
                    continue
                folder = root / "mflux-community" / name / f"IMAGE-{precision.upper()}"
                try:
                    if (not folder.is_dir() or folder.resolve() != folder
                            or not (folder / "transformer").is_dir() or (folder / "unet").exists()
                            or hf.check_image_folder(folder) or any(folder.rglob("*.aria2"))):
                        continue
                except (OSError, RuntimeError, ValueError):
                    continue
                models[name] = {
                    "id": name, "label": f"{title} · {precision.upper()} · {origin}",
                    "path": str(folder), "base": base, "command": command,
                }
                if model_id is not None:
                    return [models[name]]
    return list(models.values())
