"""Advisory locks shared by TTYTools image services for the current macOS user."""
from __future__ import annotations

import fcntl
import os
from pathlib import Path

from model_repository import CONFIG_DIR

# Never unlink a lock file. All contenders must lock the same inode.
SLOT = CONFIG_DIR / "image-inference.lock"
MFLUX_CAPABLE = CONFIG_DIR / "mflux" / "serial.lock"
MFLUX_WAITING = CONFIG_DIR / "mflux" / "waiting.lock"


def try_lock(path: Path):
    """Return an open file on success. Closing the last inherited fd releases it."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    except BaseException:
        os.close(fd)
        raise
    return os.fdopen(fd, "rb")


def exclusive(path: Path):
    handle = try_lock(path)
    if handle is None:
        raise BlockingIOError(f"服务正在运行或安装中：{path.name}")
    return handle


def held(path: Path) -> bool:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
