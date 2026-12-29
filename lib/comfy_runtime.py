"""Install an isolated ComfyUI release and build its headless server command."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from urllib.request import urlopen

import mflux_models

LISTEN_HOST = "0.0.0.0"
ROOT = Path.home() / ".local/share/ttytools/comfyui"
SOURCE = ROOT / "ComfyUI"
PYTHON = ROOT / "venv/bin/python"
OUTPUT_DIR = Path.home() / "AI/outputs/comfyui"
INPUT_DIR = Path.home() / "AI/inputs/comfyui"
REPO = "https://github.com/Comfy-Org/ComfyUI.git"
RELEASE = "https://api.github.com/repos/Comfy-Org/ComfyUI/releases/latest"
ROLES = ("diffusion_models", "text_encoders", "vae", "loras", "controlnet", "model_patches")


def _version(tag):
    if not isinstance(tag, str) or not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag):
        raise RuntimeError("无法确认 ComfyUI 正式版标签。")
    return tuple(map(int, tag[1:].split(".")))


def _check_paths():
    # uv normally symlinks the interpreter itself.
    for path in (ROOT, SOURCE, SOURCE / "main.py", SOURCE / "requirements.txt",
                 SOURCE / ".git", PYTHON.parent.parent, PYTHON.parent.parent / "pyvenv.cfg", PYTHON.parent):
        if path.is_symlink():
            raise RuntimeError(f"ComfyUI 安装路径不应为符号链接：{path}")


def _git(*args):
    return subprocess.run(["git", "-C", str(SOURCE), *args], check=True,
                          stdout=subprocess.PIPE, text=True).stdout.strip()


def install():
    _check_paths()
    venv = PYTHON.parent.parent
    if venv.exists() and (not (venv / "pyvenv.cfg").is_file() or not PYTHON.is_file() or not SOURCE.exists()):
        raise RuntimeError(f"环境目录已存在且不完整，未覆盖：{venv}")
    current = None
    if SOURCE.exists():
        if (not (SOURCE / ".git").is_dir() or _git("remote", "get-url", "origin") != REPO
                or _git("branch", "--show-current") or _git("status", "--porcelain", "-uno")):
            raise RuntimeError(f"非托管目录、分支或有本地改动，未覆盖：{SOURCE}")
        current = _git("describe", "--tags", "--exact-match", "HEAD")
        _version(current)
    print(f"从 {REPO} 安装最新正式版到 {SOURCE}")
    print(f"使用 uv 管理独立 Python 3.12 环境和依赖：{venv}，不下载模型或第三方节点。")
    if input("确认安装或升级 ComfyUI？[y/N]：").strip().lower() not in ("y", "yes"):
        return
    uv = shutil.which("uv") or shutil.which("uv", path=str(Path.home() / ".local/bin"))
    if not uv:
        brew = shutil.which("brew")
        if not brew:
            raise RuntimeError("请先安装 uv 或 Homebrew。")
        if input("是否先通过 Homebrew 安装 uv？[y/N]：").strip().lower() not in ("y", "yes"):
            return
        subprocess.run([brew, "install", "uv"], check=True)
        uv = shutil.which("uv")
        if not uv:
            raise RuntimeError("未找到 uv，请检查 PATH。")
    with urlopen(RELEASE, timeout=20) as response:
        release = json.load(response)
    if not isinstance(release, dict) or release.get("draft") or release.get("prerelease"):
        raise RuntimeError("无法获取 ComfyUI 正式版。")
    tag = release.get("tag_name")
    version = _version(tag)
    if current and version < _version(current):
        raise RuntimeError(f"已安装的 {current} 比 {tag} 更新，未降级。")
    ROOT.mkdir(parents=True, exist_ok=True)
    if current is None:
        subprocess.run(["git", "clone", "--depth", "1", "--branch", tag, REPO, str(SOURCE)], check=True)
    elif current != tag:
        ref = f"refs/tags/{tag}"
        _git("fetch", "--depth", "1", "--no-tags", REPO, f"{ref}:{ref}")
        _git("checkout", "--detach", "--no-overwrite-ignore", ref)
    if not venv.exists():
        subprocess.run([uv, "venv", "--python", "3.12", str(venv)], check=True)
    subprocess.run([uv, "pip", "install", "--python", str(PYTHON), "--upgrade",
                    "-r", str(SOURCE / "requirements.txt")], check=True)
    print(f"ComfyUI {tag} 安装完成。")


def _model_paths():
    config = {}
    for label, root in mflux_models._roots():
        roles = {}
        for role in ROLES:
            folder = root / "Image" / role
            try:
                # ComfyUI follows links recursively and splits each path on newlines.
                if (not str(folder).isprintable() or not folder.is_dir() or folder.resolve() != folder
                        or any(p.is_symlink() for p in folder.rglob("*"))):
                    continue
            except (OSError, RuntimeError, ValueError):
                continue
            roles[role] = str(folder)
        if roles:
            config[f"ttytools_{label}"] = roles
    if not config:
        return []
    # JSON is valid YAML. Keep the generated file outside the checkout and
    # leave any user-provided ComfyUI/extra_model_paths.yaml untouched.
    target = ROOT / "ttytools-model-paths.yaml"
    if target.is_symlink():
        raise RuntimeError(f"模型路径配置不能为符号链接：{target}")
    with tempfile.TemporaryDirectory(dir=ROOT) as stage:
        temp = Path(stage) / target.name
        temp.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
        temp.replace(target)
    return ["--extra-model-paths-config", str(target)]


def check_installed():
    _check_paths()
    main = SOURCE / "main.py"
    if not main.is_file() or not PYTHON.is_file() or not os.access(PYTHON, os.X_OK):
        raise RuntimeError("ComfyUI 未安装或环境不完整，请先选择「安装 / 升级 ComfyUI」。")


def command(port: int) -> list[str]:
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("ComfyUI 端口必须为 1–65535。")
    check_installed()
    main = SOURCE / "main.py"
    for path in (INPUT_DIR, OUTPUT_DIR):
        path.mkdir(parents=True, exist_ok=True)
    return [str(PYTHON), str(main), "--listen", LISTEN_HOST, "--port", str(port),
            "--disable-auto-launch", "--cache-none", "--output-directory", str(OUTPUT_DIR),
            "--input-directory", str(INPUT_DIR), *_model_paths()]
