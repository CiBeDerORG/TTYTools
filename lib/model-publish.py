#!/usr/bin/env python3
"""TTYTools model publishing and repository management for Splash and MFLUX."""

from __future__ import annotations

import errno
import fcntl
import hashlib
import filecmp
import json
import os
import plistlib
import re
import shutil
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Iterable

import mflux_models
import model_repository as common
import splash_process
import splash_dependencies as dependencies
from model_download_hf import check_image_folder, gguf_role, is_image_folder, is_main_gguf

CONFIG_DIR = common.CONFIG_DIR
REPOSITORY_CONFIG = common.REPOSITORY_CONFIG
DEFAULT_REPOSITORY_PATH = Path("/Volumes/爱国者1T/models")
DEFAULT_REPOSITORY_VOLUME_NAME = "爱国者1T"
DISKUTIL = "/usr/sbin/diskutil"
DEFAULT_LOCAL_MODELS = common.DEFAULT_LOCAL_MODELS
LOCAL_MODELS_CONFIG = common.LOCAL_MODELS_CONFIG
PRUNE_DIRS = {
    ".git", ".cache", ".locks", ".ttytools-downloads", "blobs", "refs", "datasets", "image",
    "__pycache__", "draft", "drafts", ".drafts", "mtp", "dflash", "hub",
}
GGUF_QUANT = re.compile(
    r"-(UD-Q\d+(?:_[A-Z0-9]+)+|I?Q\d+(?:_[A-Z0-9]+)+|BF16|F16|FP16)$",
    re.IGNORECASE,
)
GGUF_SHARD = re.compile(r"-\d{5}-of-\d{5}$", re.IGNORECASE)
QUANT_FOLDER = re.compile(r"(UD-Q\d+(?:_[A-Z0-9]+)+|I?Q\d+(?:_[A-Z0-9]+)+|BF16|F16|FP16)", re.IGNORECASE)
SHARD_PART = re.compile(r"-(\d{5})-of-(\d{5})\.gguf$", re.IGNORECASE)


def local_models_dir() -> Path:
    return common.configured_path(LOCAL_MODELS_CONFIG, DEFAULT_LOCAL_MODELS).resolve()


def validate_distinct_roots(local: Path, repository: Path | None) -> None:
    if repository is None:
        return
    local, repository = local.resolve(), repository.resolve()
    if local == repository or local in repository.parents or repository in local.parents:
        raise ValueError("内置模型目录和外置模型仓库不能相同或互相包含")


def save_local_models_dir(path: Path) -> None:
    path = path.expanduser().resolve()
    validate_distinct_roots(path, repository_path())
    path.mkdir(parents=True, exist_ok=True)
    if not os.access(path, os.R_OK | os.W_OK | os.X_OK):
        raise ValueError("内置模型目录不可读写：" + str(path))
    LOCAL_MODELS_CONFIG.parent.mkdir(parents=True, exist_ok=True)
    LOCAL_MODELS_CONFIG.write_text(str(path) + "\n", encoding="utf-8")
    os.chmod(LOCAL_MODELS_CONFIG, 0o600)


def ask_local_models_dir() -> None:
    print("\n========== 设置内置模型目录 ==========")
    print(f"当前目录：{local_models_dir()}")
    print(f"  1. 默认目录（{DEFAULT_LOCAL_MODELS}）")
    print("  2. 自定义目录")
    print("  0. 返回")
    choice = input("请选择 [1/2/0]：").strip()
    if choice == "1":
        path = DEFAULT_LOCAL_MODELS
    elif choice == "2":
        raw = input("请输入内置模型目录（回车取消）：").strip()
        if not raw:
            return
        path = Path(os.path.expandvars(raw)).expanduser()
        if not path.is_absolute():
            print("请输入绝对路径。")
            return
    else:
        return
    try:
        save_local_models_dir(path)
        print(f"内置模型目录已保存：{path.resolve()}（原有模型不会自动迁移）")
    except (OSError, ValueError) as exc:
        print(f"设置失败：{exc}")


def normalize_name(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.casefold())


def gguf_identity(filename: str) -> tuple[str, str | None]:
    stem = Path(filename).stem
    stem = GGUF_SHARD.sub("", stem)
    match = GGUF_QUANT.search(stem)
    model_name = stem[:match.start()] if match else stem
    model_name = re.sub(r"-GGUF$", "", model_name, flags=re.IGNORECASE)
    return model_name or stem or "GGUF 模型", match.group(1).upper() if match else None


def _mlx_name(directory: Path) -> str | None:
    try:
        config = json.loads((directory / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(config, dict) or not config:
        return None
    if config.get("architectures") is not None and not isinstance(config["architectures"], list):
        return None
    for key in ("_name_or_path", "name_or_path", "model_name"):
        value = config.get(key)
        if isinstance(value, str) and value.strip():
            return value.rstrip("/").split("/")[-1]
    return directory.name


def scan_targets(root: Path, max_depth: int = 10, *, allow_stage=False) -> list[dict[str, Any]]:
    """Find local GGUF/MLX targets. Split GGUF shards count as one target."""
    root = root.expanduser()
    if dependencies.excluded_splash_path(root, allow_stage=allow_stage) or is_image_folder(root.parent):
        return []
    if root.is_file():
        if not is_main_gguf(root.name):
            return []
        model_name, variant = gguf_identity(root.name)
        return [{
            "path": str(root), "model_name": model_name, "variant": variant,
            "kind": "GGUF", "files": [str(root)], "label": _target_label(model_name, variant, root),
        }]
    if not root.is_dir():
        return []

    targets: list[dict[str, Any]] = []
    seen: set[str] = set()
    for current, dirs, files in os.walk(root, followlinks=False):
        current_path = Path(current)
        try:
            depth = len(current_path.relative_to(root).parts)
        except ValueError:
            dirs[:] = []
            continue
        # A diffusion pipeline's text encoder can look exactly like a standalone MLX model.
        if depth > max_depth or is_image_folder(current_path, dirs + files):
            dirs[:] = []
            continue
        dirs[:] = sorted(
            name for name in dirs
            if name.casefold() not in PRUNE_DIRS
            and not name.startswith((".incoming-", ".backup-", ".repair-"))
            and not dependencies.is_draft_version(name)
            and not (current_path / name).is_symlink()
        )
        if dependencies.has_excluded_link(current_path, files):
            continue

        safetensors = sorted(
            name for name in files
            if name.casefold().endswith(".safetensors")
            and (current_path / name).is_file()
        )
        if "config.json" in files and safetensors:
            model_name = _mlx_name(current_path)
            if not model_name or dependencies.looks_like_draft(current_path):
                dirs[:] = []
                continue
            target_path = str(current_path)
            if target_path not in seen:
                targets.append({
                    "path": target_path, "model_name": model_name, "variant": None,
                    "kind": "MLX", "files": [str(current_path / name) for name in safetensors],
                    "label": f"{model_name} [MLX · {current_path.name}]",
                })
                seen.add(target_path)
            dirs[:] = []
            continue

        ggufs = sorted(
            name for name in files
            if is_main_gguf(name) and (current_path / name).is_file()
        )
        groups: dict[tuple[str, str | None], list[str]] = {}
        for filename in ggufs:
            groups.setdefault(gguf_identity(filename), []).append(filename)
        for (model_name, variant), names in sorted(
            groups.items(), key=lambda item: (item[0][0].casefold(), item[0][1] or "")
        ):
            folder_variant = QUANT_FOLDER.fullmatch(current_path.name)
            if variant is None and folder_variant and current_path.parent.name.casefold().endswith("-gguf"):
                model_name = current_path.parent.name[:-5]
                variant = folder_variant.group(1).upper()
            if len(groups) == 1:
                target_path = str(current_path)
            else:
                # Splash accepts any shard file as --model-dir; choosing the first
                # shard avoids ambiguously selecting several quantizations at once.
                first = next(
                    (n for n in names if SHARD_PART.search(n) and SHARD_PART.search(n).group(1) == "00001"),
                    names[0],
                )
                target_path = str(current_path / first)
            if target_path in seen:
                continue
            targets.append({
                "path": target_path, "model_name": model_name, "variant": variant,
                "kind": "GGUF", "files": [str(current_path / name) for name in names],
                "label": _target_label(model_name, variant, current_path),
            })
            seen.add(target_path)
    return targets


def _target_label(model_name: str, variant: str | None, path: Path) -> str:
    suffix = f" · {variant}" if variant else ""
    return f"{model_name} [GGUF{suffix} · {path.name}]"


def child_directories(repository: Path) -> list[Path]:
    if not repository.is_dir():
        return []
    # Materialize the iterator here so permission errors are raised at the
    # repository boundary and can be reported without an uncaught traceback.
    entries = list(repository.iterdir())
    return sorted(
        (entry for entry in entries
         if entry.is_dir() and not entry.is_symlink() and not entry.name.startswith(".")
         and not dependencies.is_draft_version(entry.name)),
        key=lambda path: path.name.casefold(),
    )


def model_directories(repository: Path) -> list[Path]:
    models = []
    if dependencies.excluded_splash_path(repository):
        return models
    for author in child_directories(repository):
        if author.name.casefold() == "image":
            continue
        for model in child_directories(author):
            if dependencies.looks_like_draft(model):
                continue
            # A repo containing only pinned draft revisions is not a target repo.
            if not child_directories(model) and any(
                    p.is_dir() and dependencies.is_draft_version(p.name) for p in model.iterdir()):
                continue
            models.append(model)
    return models


def report_repository_access_error(repository: Path, error: OSError) -> None:
    print(f"无法读取模型仓库：{repository}")
    if isinstance(error, PermissionError) or error.errno in (errno.EPERM, errno.EACCES):
        print(f"系统错误：{error}")
        print("这通常是 macOS 没有授予当前终端应用访问外置磁盘的权限，"
              "也可能是目录 ACL / 文件权限限制。")
        print("请检查：系统设置 → 隐私与安全性 → 文件与文件夹 → "
              "当前终端应用 → 可移动宗卷。")
        print("如果没有该权限开关，可将当前终端应用加入「完全磁盘访问权限」。")
        print("修改权限后，完全退出并重新打开 Terminal / iTerm / VS Code，再运行 TTYTools。")
        print("可在同一个终端验证：")
        print(f"  ls -ldeO@ {shlex.quote(str(repository))}")
        print("如果 ls 也提示 Operation not permitted，优先处理 macOS 隐私授权；"
              "如果 ls 能正常列出内容，再检查目录 ACL 和所有者权限。")
        print("TTYTools 不会自动 sudo 或递归 chmod 外置模型盘，避免擅自修改模型文件权限。")
    else:
        print(f"系统错误：{error}")


def repository_path() -> Path | None:
    try:
        return common.configured_path(REPOSITORY_CONFIG)
    except OSError:
        return None


def save_repository_path(path: Path) -> None:
    validate_distinct_roots(local_models_dir(), path)
    REPOSITORY_CONFIG.parent.mkdir(parents=True, exist_ok=True)
    # Verify the new volume before replacing the previously saved path.
    metadata = REPOSITORY_CONFIG.with_suffix(".volume.json")
    if sys.platform == "darwin" and len(path.parts) >= 3 and path.parts[:2] == ("/", "Volumes"):
        remember_repository_volume(path)
    elif metadata.exists():
        metadata.unlink()
    REPOSITORY_CONFIG.write_text(str(path) + "\n", encoding="utf-8")
    os.chmod(REPOSITORY_CONFIG, 0o600)



def run_diskutil(*args: str, sudo: bool = False) -> subprocess.CompletedProcess:
    command = [DISKUTIL, *args]
    if sudo and os.geteuid() != 0:
        command.insert(0, "/usr/bin/sudo")
    return subprocess.run(command, capture_output=True, text=False, check=False)


def diskutil_plist(*args: str) -> dict[str, Any]:
    result = run_diskutil(*args)
    if result.returncode:
        detail = (result.stderr or result.stdout or b"").decode(
            "utf-8", errors="replace"
        ).strip()
        raise RuntimeError(detail or f"diskutil {' '.join(args)} 执行失败")
    try:
        data = plistlib.loads(result.stdout or b"")
    except (plistlib.InvalidFileException, ValueError) as exc:
        raise RuntimeError(f"无法解析 diskutil {' '.join(args)} 返回的磁盘信息：{exc}") from exc
    if not isinstance(data, dict):
        raise RuntimeError("diskutil 返回了无法识别的磁盘信息")
    return data


def volume_identifiers_by_name(data: Any, volume_name: str) -> list[str]:
    """Find exact volume-name matches in diskutil list -plist, including APFS volumes."""
    identifiers: set[str] = set()

    def visit(value: Any) -> None:
        if isinstance(value, dict):
            if value.get("VolumeName") == volume_name:
                identifier = value.get("DeviceIdentifier")
                if isinstance(identifier, str) and re.fullmatch(r"disk[0-9]+s[0-9]+", identifier):
                    identifiers.add(identifier)
            for child in value.values():
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)

    visit(data.get("AllDisksAndPartitions", data) if isinstance(data, dict) else data)
    return sorted(identifiers)


def volume_is_external(info: dict[str, Any]) -> bool:
    """Fail closed unless diskutil can positively identify an external physical store."""
    internal = info.get("Internal")
    if internal is True:
        return False
    if internal is False or str(info.get("DeviceLocation", "")).casefold() == "external":
        return True

    physical_ids: list[str] = []
    parent = info.get("ParentWholeDisk")
    if isinstance(parent, str) and re.fullmatch(r"disk[0-9]+", parent):
        physical_ids.append(parent)
    stores = info.get("APFSPhysicalStores", [])
    if isinstance(stores, list):
        for store in stores:
            if isinstance(store, dict):
                identifier = store.get("APFSPhysicalStore") or store.get("DeviceIdentifier")
                if isinstance(identifier, str) and re.fullmatch(r"disk[0-9]+s[0-9]+", identifier):
                    physical_ids.append(identifier)

    for identifier in dict.fromkeys(physical_ids):
        try:
            physical_info = diskutil_plist("info", "-plist", identifier)
        except RuntimeError:
            continue
        if physical_info.get("Internal") is False:
            return True
    return False


def find_external_volume(volume_name: str) -> dict[str, Any]:
    """Locate a volume by exact name and verify that its backing disk is external."""
    listing = diskutil_plist("list", "-plist")
    identifiers = volume_identifiers_by_name(listing, volume_name)
    candidates: list[dict[str, Any]] = []
    for identifier in identifiers:
        try:
            info = diskutil_plist("info", "-plist", identifier)
        except RuntimeError:
            continue
        if info.get("VolumeName") != volume_name or not volume_is_external(info):
            continue
        info.setdefault("DeviceIdentifier", identifier)
        candidates.append(info)

    if not candidates:
        raise RuntimeError(
            f"没有找到名称为「{volume_name}」且确认属于外置磁盘的卷。"
            "请检查硬盘连接，或使用「自定义路径」。"
        )

    preferred_mount = str(Path("/Volumes") / volume_name)
    exact_mounts = [
        item for item in candidates
        if item.get("MountPoint") and os.path.realpath(str(item["MountPoint"])) == preferred_mount
    ]
    if len(exact_mounts) == 1:
        return exact_mounts[0]

    mounted = [item for item in candidates if item.get("MountPoint")]
    if len(mounted) == 1:
        return mounted[0]
    if len(candidates) == 1:
        return candidates[0]

    devices = ", ".join(str(item.get("DeviceIdentifier", "unknown")) for item in candidates)
    raise RuntimeError(
        f"发现多个同名外置卷「{volume_name}」({devices})，无法安全自动选择；"
        "请使用「自定义路径」指定正确的模型仓库。"
    )


def remember_repository_volume(path: Path) -> None:
    mount = Path(*path.parts[:3])
    info = diskutil_plist("info", "-plist", str(mount))
    uuid = info.get("VolumeUUID")
    if not uuid or not volume_is_external(info) or not info.get("MountPoint"):
        raise RuntimeError("无法确认模型仓库外置卷的 UUID")
    relative = path.relative_to(Path(str(info["MountPoint"])).resolve())
    metadata = REPOSITORY_CONFIG.with_suffix(".volume.json")
    metadata.write_text(json.dumps({
        "saved_path": str(path), "uuid": uuid,
        "name": info.get("VolumeName", mount.name), "relative": str(relative),
    }, ensure_ascii=False) + "\n", encoding="utf-8")
    os.chmod(metadata, 0o600)


def resolve_volume_repository(volume_name: str, relative: Path,
                              volume: dict[str, Any] | None = None) -> Path:
    """Discover and mount an external volume and resolve its repository directory."""
    if volume is None:
        volume = find_external_volume(volume_name)
    identifier = volume.get("DeviceIdentifier")
    if not isinstance(identifier, str) or not re.fullmatch(r"disk[0-9]+s[0-9]+", identifier):
        raise RuntimeError("已找到外置卷，但 diskutil 未返回有效的卷标识符。")

    mount_point = volume.get("MountPoint")
    if not mount_point or not Path(str(mount_point)).is_dir():
        print(f"正在挂载外置磁盘「{volume_name}」({identifier})……")
        result = run_diskutil("mount", identifier)
        if result.returncode and os.geteuid() != 0:
            # Mounting normally works as the logged-in user. Retry with sudo only
            # when macOS reports that elevated authorization is required.
            result = run_diskutil("mount", identifier, sudo=True)
        if result.returncode:
            detail = (result.stderr or result.stdout or b"").decode(
                "utf-8", errors="replace"
            ).strip()
            raise RuntimeError(
                f"外置磁盘挂载失败：{detail or f'diskutil mount {identifier}'}"
            )
        volume = diskutil_plist("info", "-plist", identifier)
        mount_point = volume.get("MountPoint")

    if not mount_point:
        raise RuntimeError(
            f"外置磁盘「{volume_name}」已执行挂载命令，"
            "但 diskutil 没有返回挂载点。"
        )

    mount_root = Path(str(mount_point))
    if not mount_root.is_dir():
        raise RuntimeError(f"磁盘挂载点不可访问：{mount_root}")

    repository = mount_root / relative
    if relative.is_absolute() or ".." in relative.parts or not repository.resolve().is_relative_to(mount_root.resolve()):
        raise RuntimeError("模型仓库路径超出外置磁盘挂载点")
    if not repository.is_dir():
        raise RuntimeError(
            f"外置磁盘已挂载：{mount_root}\n"
            f"但模型仓库目录不存在：{repository}\n"
            f"请确认硬盘内存在「{relative}」文件夹。"
        )
    return repository.resolve()


def resolve_default_repository_path() -> Path:
    return resolve_volume_repository(DEFAULT_REPOSITORY_VOLUME_NAME, Path(DEFAULT_REPOSITORY_PATH.name))


def active_repository() -> Path:
    """Use the last saved repository, mounting its external volume when necessary."""
    saved = repository_path()
    if saved is None:
        raise ValueError("尚未设置模型仓库，请先进入「模型仓库」设置路径")
    metadata_path = REPOSITORY_CONFIG.with_suffix(".volume.json")
    if sys.platform == "darwin" and metadata_path.is_file():
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        if metadata.get("saved_path") == str(saved):
            info = diskutil_plist("info", "-plist", metadata["uuid"])
            if info.get("VolumeUUID") != metadata["uuid"] or not volume_is_external(info):
                raise RuntimeError("上次选择的外置磁盘 UUID 无法验证")
            repository = resolve_volume_repository(
                metadata["name"], Path(metadata["relative"]), info)
            validate_distinct_roots(local_models_dir(), repository)
            return repository
    if saved.is_dir():
        repository = saved.resolve()
    elif saved == DEFAULT_REPOSITORY_PATH:
        repository = resolve_default_repository_path()
    elif len(saved.parts) >= 3 and saved.parts[:2] == ("/", "Volumes"):
        repository = resolve_volume_repository(saved.parts[2], Path(*saved.parts[3:]))
    else:
        raise ValueError(f"模型仓库不可访问：{saved}")
    validate_distinct_roots(local_models_dir(), repository)
    if sys.platform == "darwin" and len(repository.parts) >= 3 and repository.parts[:2] == ("/", "Volumes"):
        # Upgrade legacy path-only configuration on its first successful mount.
        save_repository_path(repository)
    return repository


def ask_path() -> Path | None:
    print("\n========== 设置模型仓库 ==========")
    print(f"  1. 默认值：{DEFAULT_REPOSITORY_PATH}")
    print("  2. 自定义路径")
    print("  0. 返回")
    choice = input("请选择 [1/2/0]：").strip()

    if choice == "0" or not choice:
        return None
    if choice == "1":
        try:
            path = resolve_default_repository_path()
        except RuntimeError as exc:
            print("默认模型仓库设置失败：" + str(exc))
            return None
        try:
            save_repository_path(path)
        except (OSError, ValueError, RuntimeError) as exc:
            print(f"设置失败：{exc}")
            return None
        print(f"模型仓库已设置为默认位置：{path}")
        return path
    if choice != "2":
        print("无效选项，请输入 1、2 或 0。")
        return None

    while True:
        raw = input("输入自定义模型仓库文件夹路径（回车取消）：").strip()
        if not raw:
            return None
        path = Path(os.path.expandvars(os.path.expanduser(raw))).resolve()
        if path.is_dir():
            if not str(path).startswith("/Volumes/"):
                print("提示：该路径不在 /Volumes 下，请确认它确实位于外置磁盘。")
                if input("仍然使用该路径？[y/N]：").strip().casefold() not in ("y", "yes"):
                    continue
            try:
                save_repository_path(path)
            except (OSError, ValueError, RuntimeError) as exc:
                print(f"设置失败：{exc}")
                continue
            print(f"模型仓库已保存：{path}")
            return path
        print("目录不存在或当前无法访问，请确认外置磁盘已挂载。")


def file_manifest(folder: Path) -> dict[str, int]:
    """Compare relative file names and sizes without reading large weight files."""
    validate_copy_source(folder)
    return {str(path.relative_to(folder)): path.stat().st_size
            for path in folder.rglob("*") if path.is_file()}


def valid_quantization(folder: Path) -> bool:
    return (folder.is_dir() and folder.resolve() == folder
            and not check_model_folder(folder))


def visual_only_quantization(folder: Path) -> bool:
    if not folder.is_dir() or folder.resolve() != folder:
        return False
    files = [p for p in folder.iterdir() if p.is_file()]
    return bool(files) and all("mmproj" in p.name.casefold() and p.suffix.casefold() == ".gguf"
                               and p.stat().st_size > 0 and not p.is_symlink() for p in files)


def visual_subset_matches(source: Path, destination: Path) -> bool:
    try:
        if not visual_only_quantization(source) or not valid_quantization(destination):
            return False
        expected, actual = file_manifest(source), file_manifest(destination)
        return all(actual.get(name) == size for name, size in expected.items())
    except (OSError, ValueError):
        return False


def is_loaded(source: Path, destination: Path) -> bool:
    try:
        return (valid_quantization(source) and valid_quantization(destination)
                and file_manifest(source) == file_manifest(destination))
    except (OSError, ValueError):
        return False


def quantization_entries(model: Path, repository: Path, local: Path) -> list[tuple[Path, bool]]:
    entries = [(version, is_loaded(version, local / version.relative_to(repository)))
               for version in child_directories(model)]
    return sorted(entries, key=lambda item: (not item[1], item[0].name.casefold()))


def _image_label(versions: Iterable[Path]) -> str:
    names = [version.name for version in versions if is_image_folder(version)]
    return f"  [图片生成 · {'、'.join(names)}]" if names else ""


def show_repo_models(repository: Path) -> list[Path]:
    local = local_models_dir()
    try:
        folders = model_directories(repository)
        rows = []
        for folder in folders:
            versions = quantization_entries(folder, repository, local)
            if not versions:
                continue
            loaded = sum(state for _, state in versions)
            total = len(versions)
            rank = 0 if loaded == total else 1 if loaded else 2
            label = _image_label(v for v, _ in versions)
            rows.append((rank, folder, loaded, total, label))
        rows.sort(key=lambda row: (row[0], str(row[1].relative_to(repository)).casefold()))
    except OSError as exc:
        report_repository_access_error(repository, exc)
        return []
    if not rows:
        print("仓库中没有符合 作者/模型/量化版本 结构的有效模型。")
        return []
    print("\n========== 选择模型 ==========")
    print(f"模型仓库：{repository}")
    print(f"内置模型目录：{local}")
    states = ("已装载", "部分装载", "未装载")
    for index, (rank, folder, loaded, total, label) in enumerate(rows, 1):
        print(f"  {index:2d}. {folder.relative_to(repository)}{label}  [{states[rank]} {loaded}/{total}]")
    print("   0. 返回")
    return [row[1] for row in rows]


def select_number(items: list[Any], prompt: str, label) -> Any | None:
    while True:
        value = input(prompt).strip()
        if value in ("0", "q", "Q", ""):
            return None
        if value.isdigit() and 1 <= int(value) <= len(items):
            return items[int(value) - 1]
        print(f"请输入 1–{len(items)}，或输入 0 返回。")


def select_target(targets: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not targets:
        print("没有找到 Splash 可启动的 GGUF 或 MLX 模型文件。")
        return None
    if len(targets) == 1:
        print("检测到唯一模型项：" + targets[0]["label"])
        return targets[0]
    print("\n检测到多个模型/量化版本：")
    for index, target in enumerate(targets, 1):
        print(f"  {index:2d}. {target['label']}")
        print(f"      {target['path']}")
    return select_number(targets, "选择要发布的模型项（0 返回）：", lambda x: x["label"])





def validate_copy_source(source: Path) -> None:
    root = source.resolve()
    for current, dirs, files in os.walk(root, followlinks=False):
        for name in dirs:
            if (Path(current) / name).is_symlink():
                raise ValueError(f"模型目录包含目录符号链接，拒绝复制：{Path(current) / name}")
        for name in files:
            path = Path(current) / name
            if not path.is_symlink():
                continue
            resolved = path.resolve()
            if not resolved.is_file() or os.path.commonpath((str(root), str(resolved))) != str(root):
                raise ValueError(f"模型文件符号链接指向仓库外部或无效位置：{path}")


def folder_size(path: Path) -> int:
    total = 0
    for current, dirs, files in os.walk(path, followlinks=False):
        dirs[:] = [name for name in dirs if not (Path(current) / name).is_symlink()]
        for name in files:
            try:
                total += (Path(current) / name).stat().st_size
            except OSError:
                pass
    return total


def human_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{value:.1f} TB"


def copy_quantization(source: Path, repository: Path, local: Path, overwrite: bool = False) -> Path | None:
    relative = source.relative_to(repository)
    if len(relative.parts) != 3:
        print("量化版本路径必须符合 作者/模型/量化版本 格式。")
        return None
    validate_distinct_roots(local, repository)
    destination = local / relative
    if destination.resolve() != destination or source.resolve() != source:
        print("模型路径包含符号链接，已拒绝复制。")
        return None
    parent = destination.parent
    parent.mkdir(parents=True, exist_ok=True)
    # Stable hidden directory and per-model lock allow resuming interrupted copies.
    staging = parent / (".incoming-" + destination.name)
    backup = parent / (".backup-" + destination.name)
    lock_path = parent / (".sync-" + hashlib.sha256(destination.name.encode()).hexdigest()[:24] + ".lock")
    try:
        with os.fdopen(os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("该量化模型正在装载，请稍后再试。")
                return None
            # Recover the original directory after a crash between the two renames.
            if backup.is_symlink() or backup.resolve() != backup:
                raise ValueError("备份目录路径异常")
            if backup.exists():
                if not backup.is_dir():
                    raise ValueError("备份路径不是目录")
                if not destination.exists():
                    os.rename(backup, destination)
                    print("已恢复此前中断的内置模型备份。")
                elif overwrite:
                    raise RuntimeError("发现上次覆盖遗留的备份，请核查后移除：" + str(backup))
            if destination.exists():
                if not overwrite and is_loaded(source, destination):
                    return destination
                if not overwrite or model_in_use(destination):
                    print("内置模型正在使用或未确认覆盖：" + str(destination))
                    return None
            if not valid_quantization(source):
                raise ValueError("源模型不完整")
            source_manifest = file_manifest(source)
            size = sum(source_manifest.values())
            if staging.resolve() != staging:
                raise ValueError("临时装载目录包含符号链接")
            resumed = staging.exists()
            if resumed:
                validate_copy_source(staging)
                if any(p.is_symlink() for p in staging.rglob("*")):
                    raise ValueError("临时目录包含符号链接")
            staging.mkdir(exist_ok=True)
            # Reserve remaining bytes; partial files stay in staging, never in the published directory.
            existing = file_manifest(staging)
            if set(existing) - set(source_manifest):
                raise ValueError("临时目录包含额外文件，请手动核查：" + str(staging))
            # In-place writes only affect staging; reserve conservatively using allocated blocks.
            allocated = sum(min(source_manifest[name], (staging / name).stat().st_blocks * 512)
                            for name in existing)
            free = shutil.disk_usage(parent).free
            if free < max(0, size - allocated) + min(size // 20, 1024**3):
                print(f"内置盘空间不足：模型 {human_size(size)}，已暂存 {human_size(allocated)}，可用 {human_size(free)}。请先卸载其他模型。")
                return None
            print(f"\n{'继续装载' if resumed else '装载模型'}：{source}\n目标：{destination}\n模型大小：{human_size(size)} · 可用：{human_size(free)}")
            rsync = shutil.which("rsync")
            if rsync:
                command = [rsync, "-aL", "--partial", "--inplace", "--human-readable", "--progress", "--stats"]
                if resumed:
                    command.append("--checksum")
                result = subprocess.run(command + ["--", str(source) + "/", str(staging) + "/"], check=False)
                if result.returncode:
                    raise RuntimeError(f"rsync 复制失败，状态码 {result.returncode}")
            else:
                # Fallback copies one file at a time; completed matching files are reused.
                for name in source_manifest:
                    src, dst = source / name, staging / name
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    if dst.is_file() and filecmp.cmp(src, dst, shallow=False):
                        continue
                    shutil.copyfile(src, dst)
            if file_manifest(source) != source_manifest or not is_loaded(source, staging):
                raise RuntimeError("源文件发生变化或复制后的模型清单不一致")
            if overwrite and any(not filecmp.cmp(source / name, staging / name, shallow=False)
                                 for name in source_manifest):
                raise RuntimeError("覆盖前内容校验失败，原内置目录未改动")
            if destination.resolve() != destination:
                raise RuntimeError("目标目录路径发生变化")
            if overwrite and destination.exists():
                if model_in_use(destination):
                    raise RuntimeError("模型正在使用，结束相关任务或停止对应服务后再覆盖")
                try:
                    os.rename(destination, backup)
                    os.rename(staging, destination)
                except BaseException:
                    # KeyboardInterrupt also needs rollback. A process crash is
                    # recovered from the deterministic backup on the next copy.
                    if backup.is_dir() and not destination.exists():
                        os.rename(backup, destination)
                    raise
                shutil.rmtree(backup)
            else:
                if destination.exists():
                    raise RuntimeError("正式目录已存在，未覆盖")
                os.rename(staging, destination)
            print("模型装载完成。")
            return destination
    except (Exception, KeyboardInterrupt) as exc:
        print(f"模型装载未完成：{exc or '已中断'}")
        print(f"已保留临时文件，可再次选择相同量化版本继续：{staging}")
        return None


def complete_quantization(source: Path, repository: Path, local: Path) -> Path | None:
    """Stage and link missing files; never modify an existing model file."""
    relative = source.relative_to(repository)
    destination = local / relative
    validate_distinct_roots(local, repository)
    if len(relative.parts) != 3 or source.resolve() != source or destination.resolve() != destination:
        raise ValueError("量化目录路径异常")
    if not (valid_quantization(source) or visual_only_quantization(source)) or not destination.is_dir() or model_in_use(destination):
        raise ValueError("源模型不完整、目标目录不存在或模型正在使用")
    expected = file_manifest(source)
    actual = file_manifest(destination)
    changed = sorted(name for name in actual.keys() & expected.keys() if actual[name] != expected[name])
    if changed or (not visual_only_quantization(source) and set(actual) - set(expected)):
        raise ValueError("现有文件与仓库不一致，无法只补全；请核查后选择覆盖")
    missing = sorted(set(expected) - set(actual))
    if not missing:
        print("没有缺失文件；若模型仍异常，可选择覆盖重新装载。")
        return destination
    parent = destination.parent
    staging = parent / (".repair-" + destination.name)
    lock_path = parent / (".sync-" + hashlib.sha256(destination.name.encode()).hexdigest()[:24] + ".lock")
    with os.fdopen(os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Only a weight repair needs a full comparison of the existing shards.
        weights = {name for name in expected if is_main_gguf(name) or name.casefold().endswith(".safetensors")}
        if weights.intersection(missing):
            filecmp.clear_cache()
            for name in weights.intersection(actual):
                if not filecmp.cmp(source / name, destination / name, shallow=False):
                    raise ValueError(f"已有分片与仓库内容不同，已停止补全：{name}")
        if staging.resolve() != staging:
            raise ValueError("补全暂存目录路径异常")
        staging.mkdir(exist_ok=True)
        validate_copy_source(staging)
        leftovers = set(file_manifest(staging)) - set(missing)
        for name in leftovers:
            if name in actual and filecmp.cmp(destination / name, staging / name, shallow=False):
                (staging / name).unlink()
            else:
                raise ValueError("补全暂存目录有非预期文件")
        free = shutil.disk_usage(parent).free
        required = sum(expected[name] for name in missing)
        if free < required:
            raise RuntimeError(f"内置盘空间不足：需要 {human_size(required)}，可用 {human_size(free)}")
        for name in missing:
            src, tmp = source / name, staging / name
            tmp.parent.mkdir(parents=True, exist_ok=True)
            if not tmp.is_file() or not filecmp.cmp(src, tmp, shallow=False):
                shutil.copyfile(src, tmp)
            if not filecmp.cmp(src, tmp, shallow=False):
                raise RuntimeError("文件复制校验失败：" + name)
        if model_in_use(destination) or file_manifest(source) != expected or file_manifest(destination) != actual:
            raise RuntimeError("模型文件发生变化，停止补全")
        for name in missing:
            target = destination / name
            target.parent.mkdir(parents=True, exist_ok=True)
            os.link(staging / name, target, follow_symlinks=False)
            (staging / name).unlink()
        shutil.rmtree(staging)
    print(f"已补全 {len(missing)} 个文件。")
    return destination


def saved_expert_file_cache() -> str:
    """Read the launcher's saved cache setting without executing shell config."""
    config = Path.home() / ".config/splash-launcher/settings.sh"
    try:
        lines = config.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return "off"
    for line in reversed(lines):
        if line.startswith("LAST_EXPERT_FILE_CACHE="):
            value = line.partition("=")[2].strip()
            return value if value in ("on", "off") else "off"
    return "off"


def select_expert_file_cache() -> str | None:
    last = saved_expert_file_cache()
    print("\n专家文件缓存（Splash 1.9.1+，加速重复读取 MoE 专家权重）：")
    print("  1. 开启 (on)")
    print("  2. 关闭 (off)")
    print("  0. 返回")
    while True:
        choice = input(f"请选择 [1/2/0，回车沿用 {last}]：").strip().lower()
        if not choice:
            return last
        if choice in ("1", "on", "y", "yes"):
            return "on"
        if choice in ("2", "off", "n", "no"):
            return "off"
        if choice == "0":
            return None
        print("无效选项，请重新选择。")


def launch_model(target: dict[str, Any], launcher: Path) -> None:
    if not launcher.is_file():
        print(f"找不到 Splash 启动脚本：{launcher}")
        return
    print("\n启动方式：")
    print("  1. 交互启动（重新选择 GPU 内存、API Key、端口等）")
    print("  2. 默认启动（使用上次保存的配置）")
    choice = input("请选择 [1/2，0 返回]：").strip()
    if choice == "0" or not choice:
        return
    if choice not in ("1", "2"):
        print("无效选项。")
        return
    expert_file_cache = select_expert_file_cache()
    if expert_file_cache is None:
        return
    # The launcher validates the option and persists it in its existing settings.
    # Pass it explicitly in both modes so publishing never prompts for it twice.
    command = ["bash", str(launcher), "--model-dir", target["path"],
               "--expert-file-cache", expert_file_cache]
    if choice == "2":
        command.append("-y")
    print("\n执行：" + " ".join(command))
    result = subprocess.run(command, cwd=str(launcher.parent), check=False)
    if result.returncode:
        print(f"start-splash.sh 退出，状态码：{result.returncode}")


def available_quantizations(
    local: Path, repository: Path | None, *, visual: bool = False,
) -> list[tuple[Path, Path | None, Path | None, str]]:
    """Merge the libraries for one engine, retaining partial local copies for repair."""
    rows = {}
    for root, side in ((local, 0), (repository, 1)):
        if root is None:
            continue
        if visual:
            for relative in mflux_models.PRESETS:
                version = root / relative
                if version.is_dir() and version.resolve() == version:
                    rows.setdefault(relative, [None, None])[side] = version
            continue
        for model in model_directories(root):
            for version in child_directories(model):
                relative = version.relative_to(root)
                pair = rows.setdefault(relative, [None, None])
                pair[side] = version
    result = []
    valid = mflux_models.valid_snapshot if visual else valid_quantization
    for relative, (internal, external) in rows.items():
        if not visual and any(folder is not None and is_image_folder(folder) for folder in (internal, external)):
            continue
        local_ok = internal is not None and valid(internal)
        external_ok = external is not None and valid(external)
        if not local_ok and not external_ok:
            # Older downloads placed standalone diffusion GGUF files alongside language models.
            if visual or any(p.suffix.casefold() == ".gguf" and gguf_role(p.name) == "image"
                             for folder in (internal, external) if folder is not None for p in folder.iterdir()):
                continue
        if local_ok:
            if external_ok:
                state = "已装载" if is_loaded(external, internal) else "待补全或覆盖"
            elif not visual and external is not None and visual_only_quantization(external):
                state = "已装载" if visual_subset_matches(external, internal) else "待补视觉文件"
            else:
                state = "仅内置"
        elif internal is not None:
            state = "内置异常"
        elif external_ok:
            state = "未装载"
        elif external is not None and visual_only_quantization(external):
            state = "仅视觉文件（需主模型）"
        else:
            state = "文件异常"
        result.append((relative, internal, external, state))
    rank = {"已装载": 0, "仅内置": 0, "待补视觉文件": 0, "待补全或覆盖": 0, "未装载": 1, "内置异常": 2,
            "仅视觉文件（需主模型）": 3, "文件异常": 3}
    return sorted(result, key=lambda row: (rank[row[3]], str(row[0]).casefold()))


def publish_model(launcher: Path, *, visual: bool = False) -> None:
    try:
        local = local_models_dir()
        local.mkdir(parents=True, exist_ok=True)
        try:
            repository = active_repository()
        except (OSError, ValueError, RuntimeError) as exc:
            repository = None
            print(f"外置仓库暂不可用：{exc}\n仍可启动内置模型。")
        rows = available_quantizations(local, repository, visual=visual)
        if not rows:
            if visual:
                print("未找到可发布的 MFLUX 整包，请检查外置盘或前往「模型下载 → 视觉模型下载 → 推荐模型下载」。")
            else:
                print("没有可选择的语言模型。")
            return
        kind = "视觉模型 · MFLUX" if visual else "语言模型 · Splash"
        print(f"\n========== 选择{kind} ==========\n内置仓库：{local}\n外置仓库：{repository or '不可用'}")
        if visual:
            print("选择后将装载到内置目录，并启动或复用 MFLUX 服务。提交任务时才加载权重。")
        for index, (relative, internal, external, state) in enumerate(rows, 1):
            label = mflux_models.PRESETS[relative][0] if visual else relative
            print(f"  {index:2d}. {label}  [{state}]")
        selected = select_number(rows, "选择量化模型（0 返回）：", lambda row: str(row[0]))
        if selected is None:
            return
        _, internal, external, _ = selected
        valid = mflux_models.valid_snapshot if visual else valid_quantization
        external_full = external is not None and valid(external)
        projector_only = not visual and external is not None and visual_only_quantization(external)
        if (internal is not None and external is not None and repository is not None
                and ((external_full and not is_loaded(external, internal))
                     or (projector_only and not visual_subset_matches(external, internal)))):
            expected, actual = file_manifest(external), file_manifest(internal)
            missing = sorted(set(expected) - set(actual))
            differing = sorted(name for name in expected.keys() & actual.keys() if expected[name] != actual[name])
            extra = sorted(set(actual) - set(expected)) if external_full else []
            print(f"\n内置模型与仓库不一致：缺少 {len(missing)} 个、大小不符 {len(differing)} 个、多出 {len(extra)} 个文件。")
            for name in missing[:10]:
                print("  缺少：" + name)
            if differing or extra:
                print("补全只处理缺失文件；现有冲突文件需要核查或覆盖。")
            print("  1. 补全缺失文件")
            if external_full:
                print("  2. 覆盖内置量化目录（先复制并校验，需确保模型未在使用）")
            print("  0. 返回")
            decision = input("请选择 [1/2/0]：").strip()
            if decision == "1":
                destination = complete_quantization(external, repository, local)
            elif decision == "2" and external_full:
                if input(f"确认覆盖内置目录 {internal}？[y/N]：").strip().lower() != "y":
                    return
                destination = copy_quantization(external, repository, local, overwrite=True)
            else:
                return
        elif internal is not None and valid(internal):
            destination = internal
        elif internal is not None:
            print("内置目录不完整且外置仓库没有完整副本，无法安全补全或覆盖。")
            return
        elif external is not None and repository is not None and external_full:
            destination = copy_quantization(external, repository, local)
        else:
            print("所选量化模型不完整。")
            return
        if destination is None:
            return
        if visual:
            import mflux_menu

            if not mflux_models.valid_snapshot(destination):
                raise ValueError("内置 MFLUX 模型包不完整，请检查模型文件。")
            mflux_menu.publish(destination)
            return
        targets = scan_targets(destination)
        target = targets[0] if len(targets) == 1 else select_target(targets)
        if target is not None:
            print(f"\n已选择：{target['label']}\n模型路径：{target['path']}")
            launch_model(target, launcher)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"发布模型失败：{exc}")


def process_uses_path(path: Path) -> bool:
    result = subprocess.run(
        ["/bin/ps", "-axww", "-o", "pid=,command="],
        capture_output=True, text=True, check=False,
    )
    if result.returncode or not result.stdout.strip():
        raise RuntimeError("无法确认模型是否被进程占用，已取消操作")
    return str(path) in result.stdout


def model_in_use(path: Path) -> bool:
    if process_uses_path(path):
        return True
    if Path(*path.parts[-3:]) in mflux_models.PRESETS:
        from mflux_menu import model_busy
        return model_busy(path.parent.name)
    return False


def uninstall_model() -> None:
    try:
        root = local_models_dir()
        repository = active_repository()
        versions = [version for model in model_directories(root)
                    for version in child_directories(model)
                    if is_loaded(repository / version.relative_to(root), version)]
        print(f"\n========== 模型卸载 ==========\n内置模型目录：{root}")
        if not versions:
            print("没有可安全卸载的内置量化版本（需要外置仓库存在完整副本）。")
            return
        print("仅列出外置仓库中有完整副本的内置模型。")
        for index, version in enumerate(versions, 1):
            kind = "视觉模型" if is_image_folder(version) else "语言模型"
            print(f"  {index:2d}. [{kind}] {version.relative_to(root)}  {human_size(folder_size(version))}")
        version = select_number(versions, "选择要卸载的量化版本（0 返回）：", lambda x: x.name)
        if version is None:
            return
        relative = version.relative_to(root)
        if len(relative.parts) != 3 or version.resolve() != version:
            print("安全检查失败：拒绝删除非标准路径或符号链接。")
            return
        if model_in_use(version):
            print("模型正在使用或有任务排队，请等待任务结束或先停止对应服务。")
            return
        print(f"即将删除：{version}")
        print(f"释放空间：约 {human_size(folder_size(version))}")
        if input("确认删除所选内置量化模型？[y/N]：").strip().casefold() not in ("y", "yes"):
            print("已取消删除。")
            return
        if not is_loaded(repository / relative, version) or model_in_use(version):
            print("安全检查失败：模型正在使用或外置副本已变化。")
            return
        print("正在逐文件比对内外模型内容，确保不会删除唯一副本……")
        filecmp.clear_cache()
        source = repository / relative
        files = file_manifest(version)
        if not files or any(not filecmp.cmp(source / name, version / name, shallow=False)
                            for name in files):
            print("安全检查失败：内外模型文件内容不同，未删除。")
            return
        if model_in_use(version):
            print("模型正在使用，未删除。")
            return
        if file_manifest(source) != files or file_manifest(version) != files:
            print("安全检查失败：内外模型文件已变化，未删除。")
            return
        shutil.rmtree(version)
        print("量化版本已卸载，外置仓库中的原始模型不会受影响。")
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"卸载失败：{exc}")


def check_model_folder(folder: Path) -> list[str]:
    if is_image_folder(folder):
        return check_image_folder(folder)
    issues: list[str] = []
    # The queue and the local copy routine verify a hidden stage before renaming it.
    targets = scan_targets(folder, allow_stage=True)
    if not targets:
        # A worker started before the draft-aware update still calls this
        # helper on its staging directory. Recognize a valid staged draft,
        # while keeping published drafts out of the main target list.
        if folder.parent.name == ".ttytools-downloads" and dependencies.looks_like_draft(folder):
            try:
                dependencies.checkpoint_files(folder)
            except (OSError, ValueError) as exc:
                issues.append(f"草稿文件不完整：{exc}")
        else:
            issues.append("未识别到 GGUF 或 MLX 模型")
    for current, dirs, files in os.walk(folder, followlinks=False):
        dirs[:] = [name for name in dirs if name.casefold() not in PRUNE_DIRS]
        for name in files:
            path = Path(current) / name
            try:
                if path.is_file() and path.stat().st_size == 0:
                    issues.append(f"空文件：{path.relative_to(folder)}")
            except OSError as exc:
                issues.append(f"无法读取：{path.relative_to(folder)} ({exc})")
        for name in files:
            match = SHARD_PART.search(name)
            if not match:
                continue
            prefix = name[:match.start()]
            expected = int(match.group(2))
            present = {
                int(m.group(1))
                for candidate in files
                if candidate.startswith(prefix)
                and (m := SHARD_PART.search(candidate))
                and int(m.group(2)) == expected
            }
            missing = sorted(set(range(1, expected + 1)) - present)
            if missing:
                issues.append(
                    f"GGUF 分片不完整：{Path(current).relative_to(folder) / prefix} "
                    f"缺少 {', '.join(f'{number:05d}' for number in missing)}"
                )
        if "model.safetensors.index.json" in files:
            index_path = Path(current) / "model.safetensors.index.json"
            try:
                index = json.loads(index_path.read_text(encoding="utf-8"))
                weight_map = index.get("weight_map") if isinstance(index, dict) else None
                if not isinstance(weight_map, dict) or not weight_map:
                    raise ValueError("无效的分片索引")
                if any(not isinstance(name, str) or not name.casefold().endswith(".safetensors")
                       for name in weight_map.values()):
                    raise ValueError("无效的分片文件名")
                shards = set(weight_map.values())
                if any(Path(name).is_absolute() or ".." in Path(name).parts for name in shards):
                    raise ValueError("无效的分片路径")
                missing = sorted(name for name in shards if not (Path(current) / name).is_file())
                if missing:
                    issues.append("Safetensors 缺少分片：" + ", ".join(missing[:8]))
            except (OSError, ValueError):
                issues.append(f"索引文件无法解析：{index_path.relative_to(folder)}")
    return issues


def manage_smb_share() -> None:
    helper = Path(__file__).resolve().with_name("model-smb-share.py")
    if not helper.is_file():
        print(f"SMB 共享模块缺失：{helper}")
        return
    subprocess.run([sys.executable, str(helper)], check=False)


def check_repository_models() -> None:
    repository = repository_path()
    try:
        repository = active_repository()
        folders = model_directories(repository)
    except (ValueError, RuntimeError) as exc:
        print(f"读取模型仓库失败：{exc}")
        return
    except OSError as exc:
        report_repository_access_error(repository, exc)
        return
    if not folders:
        print("仓库中没有模型文件夹。")
        return
    for folder in folders:
        try:
            versions = child_directories(folder)
            issues = (["缺少量化版本目录"] if not versions else [])
            for version in versions:
                issues.extend(f"{version.name}: {issue}" for issue in check_model_folder(version))
            label = f"{folder.relative_to(repository)}{_image_label(versions)}"
        except OSError as exc:
            report_repository_access_error(folder, exc)
            continue
        if issues:
            print(f"\n[异常] {label}")
            for issue in issues:
                print("  - " + issue)
        else:
            print(f"[正常] {label} · {len(versions)} 个量化版本")


def publishing_menu(launcher: Path) -> None:
    while True:
        print("\n========== 模型发布 ==========")
        print("  1. 语言模型（Splash · GGUF / MLX）")
        print("  2. 视觉模型（MFLUX · 图片生成 / 编辑）")
        print("  3. 模型卸载（语言模型 / 视觉模型）")
        print("  0. 返回")
        choice = input("请选择：").strip()
        if choice == "0":
            return
        if choice in ("1", "2"):
            publish_model(launcher, visual=choice == "2")
        elif choice == "3":
            uninstall_model()
        else:
            print("无效选项，请输入 0–3。")
            continue
        input("\n按回车返回当前菜单...")


def repository_menu() -> None:
    while True:
        print("\n========== 模型仓库 ==========")
        print(f"内置模型目录：{local_models_dir()}")
        print(f"外置模型仓库：{repository_path() or '未设置'}")
        print("  1. 查看仓库模型")
        print("  2. 检查模型文件完整性")
        print("  3. 设置 / 更换外置模型仓库")
        print("  4. 设置 / 更换内置模型目录")
        print("  5. SMB 网络共享")
        print("  6. 查看共享草稿模型仓库")
        print("  0. 返回")
        choice = input("请选择：").strip()
        if choice == "0":
            return
        if choice == "1":
            try:
                show_repo_models(active_repository())
                input("\n按回车返回当前菜单...")
            except (OSError, ValueError, RuntimeError) as exc:
                print(f"读取模型仓库失败：{exc}")
        elif choice == "2":
            check_repository_models()
            input("\n按回车返回当前菜单...")
        elif choice == "3":
            ask_path()
        elif choice == "4":
            ask_local_models_dir()
        elif choice == "5":
            manage_smb_share()
        elif choice == "6":
            try:
                dependencies.list_drafts()
                input("\n按回车返回当前菜单...")
            except (OSError, ValueError, RuntimeError) as exc:
                print(f"草稿仓库检查失败：{exc}")
        else:
            print("无效选项。")


def upgrade_splash() -> None:
    brew = shutil.which("brew")
    if not brew:
        print("未检测到 Homebrew。")
        print("如果使用 Splash.app，请在应用菜单中选择 Splash → Check for Updates…")
        print("CLI 安装说明：brew install incoai/tap/splash")
        return

    formula = subprocess.run([brew, "list", "--formula", "splash"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
    cask = subprocess.run([brew, "list", "--cask", "splash-app"],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
    if not formula and not cask:
        print("Homebrew 未管理 Splash CLI 或 Splash.app。")
        print("请在 Splash.app 中选择 Splash → Check for Updates…，或检查你的安装来源。")
        return

    print("正在更新 Homebrew 软件源……")
    if subprocess.run([brew, "update"], check=False).returncode:
        print("brew update 失败，已停止升级。")
        return
    if formula:
        print("\n正在升级 Splash CLI……")
        if subprocess.run([brew, "upgrade", "splash"], check=False).returncode:
            print("Splash CLI 升级失败。")
            return
    if cask:
        print("\n正在升级 Splash.app……")
        if subprocess.run([brew, "upgrade", "--cask", "splash-app"], check=False).returncode:
            print("Splash.app 升级失败。")
            return
    splash = shutil.which("splash")
    if splash:
        subprocess.run([splash, "--version"], check=False)
    print("Splash 升级流程完成。")


def splash_cache_dir() -> Path:
    return Path.home() / "Library/Application Support/Splash/models"


def validate_splash_cache(cache: Path) -> None:
    if cache.is_symlink() or cache.resolve() != cache or not cache.is_dir():
        raise ValueError("Splash 缓存目录不存在或包含符号链接")
    for root in (local_models_dir(), repository_path()):
        if root is None:
            continue
        root = root.resolve()
        if root == cache or root in cache.parents or cache in root.parents:
            raise ValueError("Splash 缓存与已配置模型仓库重叠，拒绝清理")
    # Do not traverse mounted volumes or dereference symlinks.
    device = cache.stat().st_dev
    for current, dirs, files in os.walk(cache, followlinks=False, onerror=lambda exc: (_ for _ in ()).throw(exc)):
        for name in dirs + files:
            path = Path(current) / name
            if not path.is_symlink() and (path.lstat().st_dev != device or os.path.ismount(path)):
                raise ValueError(f"缓存中包含其他挂载点：{path}")


def ensure_splash_cache_idle(cache: Path) -> None:
    if splash_process.list_processes():
        raise RuntimeError("检测到 Splash 仍在运行，已取消清理")
    # Also protect files held by processes whose command line does not identify Splash.
    opened = subprocess.run(["/usr/sbin/lsof", "-nP", "-F", "p", "+D", str(cache)],
                            capture_output=True, text=True, check=False)
    if opened.returncode not in (0, 1) or opened.stderr.strip():
        raise RuntimeError("无法确认缓存文件未被占用，已取消清理")
    if opened.stdout.strip():
        raise RuntimeError("缓存文件正在被进程使用，已取消清理")


def cache_allocated_bytes(cache: Path) -> int:
    total = 0
    seen = set()
    for current, dirs, files in os.walk(cache, followlinks=False, onerror=lambda exc: (_ for _ in ()).throw(exc)):
        for name in dirs + files:
            stat = (Path(current) / name).lstat()
            identity = (stat.st_dev, stat.st_ino)
            if identity not in seen:
                total += stat.st_blocks * 512
                seen.add(identity)
    return total


def clean_splash_cache() -> None:
    cache = splash_cache_dir()
    try:
        if not cache.exists() and not cache.is_symlink():
            print("Splash 模型缓存不存在，无需清理。")
            return
        validate_splash_cache(cache)
        if not any(cache.iterdir()):
            print("Splash 模型缓存为空。")
            return
        allocated = cache_allocated_bytes(cache)
        print(f"\nSplash 模型缓存：{cache}")
        print(f"缓存占用约：{common.format_size(allocated)}")
        print("仅清理此目录内的缓存文件，不清理已配置模型仓库、Splash 设置、钥匙串或运行日志。")
        print("缓存中可能包含未备份的模型，删除后可能需要重新下载。APFS 共享块或快照可能影响实际释放空间。")
        print("确认后会关闭 Splash.app 和推理进程，正在进行的推理将中断。")
        if input("确认关闭 Splash 并清理模型缓存？[y/N]：").strip().casefold() not in ("y", "yes"):
            print("已取消清理。")
            return
        validate_splash_cache(cache)
        splash_process.stop_splash()
        validate_splash_cache(cache)
        ensure_splash_cache_idle(cache)
        before = shutil.disk_usage(cache).free
        for child in cache.iterdir():
            if child.is_symlink() or not child.is_dir():
                child.unlink()
            else:
                shutil.rmtree(child)
        after = shutil.disk_usage(cache).free
        print(f"缓存清理完成。磁盘可用空间增加：{common.format_size(max(0, after - before))}（当前可用：{common.format_size(after)}）。")
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"缓存清理未完成：{exc}")


def stop_splash_service(launcher: Path) -> None:
    """Stop the selected launcher-managed instance without touching model files."""
    raw_port = input("Splash 服务端口 [8000]：").strip() or "8000"
    if not raw_port.isascii() or not raw_port.isdecimal() or len(raw_port) > 5 or not 1 <= int(raw_port) <= 65535:
        print("端口无效，请输入 1–65535。")
        return
    port = str(int(raw_port))
    if input(f"确认停止端口 {port} 的 Splash 服务？正在进行的推理将中断。[y/N]：").strip().casefold() not in ("y", "yes"):
        print("已取消停止。")
        return
    try:
        result = subprocess.run(["bash", str(launcher), "--stop", "--port", port], check=False)
        if result.returncode != 0:
            print(f"Splash 停止未成功（状态码：{result.returncode}）。")
    except OSError as exc:
        print(f"无法执行 Splash 停止命令：{exc}")


def splash_service_menu(launcher: Path) -> None:
    while True:
        print("\n========== Splash 服务管理 ==========")
        print("  1. 启动 Splash")
        print("  2. 停止 Splash")
        print("  3. 查看运行状态")
        print("  4. 实时查看日志")
        print("  5. 升级 Splash")
        print("  6. 清理 Splash 缓存")
        print("  0. 返回")
        choice = input("请选择：").strip()
        if choice == "0":
            return
        if choice == "2":
            stop_splash_service(launcher)
            input("\n按回车返回当前菜单...")
        elif choice == "5":
            upgrade_splash()
            input("\n按回车返回当前菜单...")
        elif choice == "6":
            clean_splash_cache()
            input("\n按回车返回当前菜单...")
        elif choice in ("1", "3", "4"):
            args = ["bash", str(launcher)]
            if choice != "1":
                port = input("Splash 服务端口 [8000]：").strip() or "8000"
                if not port.isascii() or not port.isdecimal() or len(port) > 5 or not 1 <= int(port) <= 65535:
                    print("端口无效，请输入 1–65535。")
                    continue
                args.extend(["--status" if choice == "3" else "--logs", "--port", str(int(port))])
            try:
                result = subprocess.run(args, check=False)
                if result.returncode:
                    print(f"Splash 命令退出，状态码：{result.returncode}")
            except KeyboardInterrupt:
                print("\n已结束当前操作。")
            except OSError as exc:
                print(f"Splash 命令执行失败：{exc}")
            if choice != "4":
                input("\n按回车返回当前菜单...")
        else:
            print("无效选项。")


def main() -> int:
    if sys.platform != "darwin":
        print("模型管理功能目前仅支持 macOS。")
        return 1
    launcher = Path(sys.argv[1]).expanduser().resolve() if len(sys.argv) > 1 else Path(__file__).resolve().parent.parent / "start-splash.sh"
    while True:
        print("\n========== TTYTools · 模型管理 ==========")
        print("  1. 模型发布")
        print("  2. 模型下载（aria2）")
        print("  3. 模型仓库")
        print("  4. Splash 服务管理")
        print("  5. MFLUX 服务管理")
        print("  6. ComfyUI 服务管理（纯后台）")
        print("  0. 返回主菜单")
        choice = input("请选择：").strip()
        if choice == "0":
            return 0
        if choice == "1":
            publishing_menu(launcher)
        elif choice == "2":
            helper = Path(__file__).resolve().with_name("model-download.py")
            if not helper.is_file():
                print(f"模型下载模块缺失：{helper}")
                continue
            try:
                subprocess.run([sys.executable, str(helper)], check=False)
            except KeyboardInterrupt:
                print("\n已返回模型管理。")
            except OSError as exc:
                print(f"模型下载模块执行失败：{exc}")
        elif choice == "3":
            repository_menu()
        elif choice == "4":
            splash_service_menu(launcher)
        elif choice == "5":
            from mflux_menu import mflux_service_menu
            mflux_service_menu()
        elif choice == "6":
            from comfy_menu import comfy_service_menu
            comfy_service_menu()
        else:
            print("无效选项，请输入 0–6。")


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\n已取消。")
        raise SystemExit(130)
