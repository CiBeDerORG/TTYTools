"""Shared model repository path, storage and diagnostic helpers."""
from __future__ import annotations

import importlib.util
import logging
import os
import shutil
from logging.handlers import RotatingFileHandler
from pathlib import Path

CONFIG_DIR = Path.home() / ".config" / "ttytools"
DEFAULT_LOCAL_MODELS = Path.home() / "AI" / "models"
REPOSITORY_CONFIG = CONFIG_DIR / "model-repository.path"
LOCAL_MODELS_CONFIG = CONFIG_DIR / "model-local.path"


def configured_path(config: Path, default: Path | None = None) -> Path | None:
    try:
        value = config.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        value = ""
    path = Path(value).expanduser() if value else default
    if path is not None and not path.is_absolute():
        raise ValueError("模型仓库必须使用绝对路径")
    return path


def repository_module():
    """Compatibility bridge for the existing publishing entrypoint and disk utilities."""
    spec = importlib.util.spec_from_file_location(
        "model_publish", Path(__file__).resolve().with_name("model-publish.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def capacity(path: Path) -> tuple[int, int]:
    info = shutil.disk_usage(path)
    return info.total, info.free


def format_size(n: int) -> str:
    value = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.1f} {unit}"
        value /= 1024


def get_logger(name: str) -> logging.Logger:
    logger = logging.getLogger("ttytools." + name)
    if logger.handlers:
        return logger
    log_dir = Path.home() / "Library/Logs/TTYTools"
    log_dir.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(log_dir / "model-workflow.log", maxBytes=5*1024*1024,
                                  backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    return logger
