#!/usr/bin/env python3
"""TTYTools model publishing and Splash model-repository manager."""

from __future__ import annotations

import errno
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
from typing import Any

CONFIG_DIR = Path.home() / ".config" / "ttytools"
REPOSITORY_CONFIG = CONFIG_DIR / "model-repository.path"
DEFAULT_REPOSITORY_PATH = Path("/Volumes/爱国者1T/模型")
DEFAULT_REPOSITORY_VOLUME_NAME = "爱国者1T"
DISKUTIL = "/usr/sbin/diskutil"
DEFAULT_LOCAL_MODELS = Path.home() / "AI" / "models"
LOCAL_MODELS_CONFIG = CONFIG_DIR / "model-local.path"
PRUNE_DIRS = {
    ".git", ".cache", ".locks", "blobs", "refs", "datasets",
    "__pycache__", "draft", "drafts", "mtp", "dflash", "hub",
}
GGUF_QUANT = re.compile(
    r"-(UD-Q\d+(?:_[A-Z0-9]+)+|I?Q\d+(?:_[A-Z0-9]+)+|BF16|F16|FP16)$",
    re.IGNORECASE,
)
GGUF_SHARD = re.compile(r"-\d{5}-of-\d{5}$", re.IGNORECASE)
QUANT_FOLDER = re.compile(r"(UD-Q\d+(?:_[A-Z0-9]+)+|I?Q\d+(?:_[A-Z0-9]+)+|BF16|F16|FP16)", re.IGNORECASE)
SHARD_PART = re.compile(r"-(\d{5})-of-(\d{5})\.gguf$", re.IGNORECASE)


def local_models_dir() -> Path:
    try:
        value = LOCAL_MODELS_CONFIG.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        value = ""
    path = Path(value).expanduser() if value else DEFAULT_LOCAL_MODELS
    if not path.is_absolute():
        raise ValueError("内置模型目录必须是绝对路径")
    return path.resolve()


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


def is_main_gguf(filename: str) -> bool:
    name = filename.casefold()
    return name.endswith(".gguf") and not any(
        marker in name for marker in ("mmproj", "dflash", "draft", "mtp")
    )


def gguf_identity(filename: str) -> tuple[str, str | None]:
    stem = Path(filename).stem
    stem = GGUF_SHARD.sub("", stem)
    match = GGUF_QUANT.search(stem)
    model_name = stem[:match.start()] if match else stem
    model_name = re.sub(r"-GGUF$", "", model_name, flags=re.IGNORECASE)
    return model_name or stem or "GGUF 模型", match.group(1).upper() if match else None


def _mlx_name(directory: Path) -> str:
    try:
        config = json.loads((directory / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return directory.name
    for key in ("_name_or_path", "name_or_path", "model_name"):
        value = config.get(key)
        if isinstance(value, str) and value.strip():
            return value.rstrip("/").split("/")[-1]
    return directory.name


def scan_targets(root: Path, max_depth: int = 10) -> list[dict[str, Any]]:
    """Find local GGUF/MLX targets. Split GGUF shards count as one target."""
    root = root.expanduser()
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
        if depth > max_depth:
            dirs[:] = []
            continue
        dirs[:] = sorted(
            name for name in dirs
            if name.casefold() not in PRUNE_DIRS
            and not (current_path / name).is_symlink()
        )

        safetensors = sorted(
            name for name in files
            if name.casefold().endswith(".safetensors")
            and (current_path / name).is_file()
        )
        if "config.json" in files and safetensors:
            target_path = str(current_path)
            if target_path not in seen:
                model_name = _mlx_name(current_path)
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
         if entry.is_dir() and not entry.is_symlink() and not entry.name.startswith(".")),
        key=lambda path: path.name.casefold(),
    )


def model_directories(repository: Path) -> list[Path]:
    return [model for author in child_directories(repository)
            for model in child_directories(author)]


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
        value = REPOSITORY_CONFIG.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not value:
        return None
    return Path(os.path.expanduser(value))


def save_repository_path(path: Path) -> None:
    validate_distinct_roots(local_models_dir(), path)
    REPOSITORY_CONFIG.parent.mkdir(parents=True, exist_ok=True)
    REPOSITORY_CONFIG.write_text(str(path) + "\n", encoding="utf-8")
    os.chmod(REPOSITORY_CONFIG, 0o600)
    # Store stable volume identity so a changed /Volumes mount name is harmless.
    metadata = REPOSITORY_CONFIG.with_suffix(".volume.json")
    if metadata.exists():
        metadata.unlink()
    if sys.platform == "darwin" and len(path.parts) >= 3 and path.parts[:2] == ("/", "Volumes"):
        remember_repository_volume(path)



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
            "请确认硬盘内存在「模型」文件夹。"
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
            rows.append((rank, folder, loaded, total))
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
    for index, (rank, folder, loaded, total) in enumerate(rows, 1):
        print(f"  {index:2d}. {folder.relative_to(repository)}  [{states[rank]} {loaded}/{total}]")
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


def copy_quantization(source: Path, repository: Path, local: Path) -> Path | None:
    relative = source.relative_to(repository)
    if len(relative.parts) != 3:
        print("量化版本路径必须符合 作者/模型/量化版本 格式。")
        return None
    validate_distinct_roots(local, repository)
    destination = local / relative
    if destination.resolve() != destination or source.resolve() != source:
        print("模型路径包含符号链接，已拒绝复制。")
        return None
    destination_root = destination.parent
    destination_root.mkdir(parents=True, exist_ok=True)
    model_name = destination.name
    if destination.exists():
        if is_loaded(source, destination):
            print(f"内置目录已存在该量化版本：{destination}")
            return destination
        print(f"目标目录已存在但不完整或内容不匹配，为避免覆盖数据已停止：{destination}")
        return None

    try:
        validate_copy_source(source)
    except (OSError, ValueError) as exc:
        print(f"源模型目录无法安全复制：{exc}")
        return None
    size = folder_size(source)
    free = shutil.disk_usage(destination_root).free
    if size <= 0:
        print("源模型目录为空，取消复制。")
        return None
    if free < size * 1.05:
        print(f"内置盘空间不足：需要约 {human_size(size)}，可用 {human_size(free)}。")
        return None

    staging = destination_root / f".incoming-{model_name}-{os.getpid()}-{time.time_ns()}"
    print(f"\n复制模型：{source}")
    print(f"目标位置：{destination}")
    print(f"模型大小：{human_size(size)} · 可用空间：{human_size(free)}")
    print("复制过程中请勿拔出外置硬盘。")
    try:
        staging.mkdir()
        rsync = shutil.which("rsync")
        if rsync:
            result = subprocess.run(
                [rsync, "-aL", "--human-readable", "--progress", "--stats",
                 "--", str(source) + "/", str(staging) + "/"],
                check=False,
            )
            if result.returncode != 0:
                raise RuntimeError(f"rsync 复制失败，状态码 {result.returncode}")
        else:
            shutil.rmtree(staging)
            shutil.copytree(source, staging, symlinks=False)
        copied_targets = scan_targets(staging)
        source_targets = scan_targets(source)
        if not is_loaded(source, staging):
            raise RuntimeError("复制后文件清单、大小或模型分片检查不一致")
        copied_size = folder_size(staging)
        if copied_size != size:
            raise RuntimeError(
                f"复制后文件大小不一致：源 {human_size(size)}，目标 {human_size(copied_size)}"
            )
        if not copied_targets or len(copied_targets) != len(source_targets):
            raise RuntimeError(
                f"复制后模型检查不一致：源 {len(source_targets)} 项，目标 {len(copied_targets)} 项"
            )
        if destination.exists():
            raise RuntimeError("复制期间目标目录被其他进程创建，未覆盖现有目录")
        os.rename(staging, destination)
        print("模型复制完成并通过目录检查。")
        return destination
    except Exception as exc:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        print(f"模型复制失败：{exc}")
        print("外置仓库中的原始模型未被修改。")
        return None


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
    command = ["bash", str(launcher), "--model-dir", target["path"]]
    if choice == "2":
        command.append("-y")
    print("\n执行：" + " ".join(command))
    result = subprocess.run(command, cwd=str(launcher.parent), check=False)
    if result.returncode:
        print(f"start-splash.sh 退出，状态码：{result.returncode}")


def publish_model(launcher: Path) -> None:
    try:
        repository = active_repository()
        local = local_models_dir()
        local.mkdir(parents=True, exist_ok=True)
        folders = show_repo_models(repository)
        if not folders:
            return
        folder = select_number(folders, "\n选择模型（0 返回）：", lambda x: x.name)
        if folder is None:
            return
        versions = quantization_entries(folder, repository, local)
        print(f"\n选择量化版本：{folder.relative_to(repository)}")
        for index, (version, loaded) in enumerate(versions, 1):
            state = "已装载" if loaded else "未装载" if valid_quantization(version) else "文件异常"
            print(f"  {index:2d}. {version.name}  [{state}]")
        selected = select_number(versions, "请选择量化版本（0 返回）：", lambda x: x[0].name)
        if selected is None:
            return
        version, _ = selected
        if not valid_quantization(version):
            print("所选量化版本不完整，请先检查外置模型文件。")
            return
        destination = local / version.relative_to(repository)
        if not is_loaded(version, destination):
            destination = copy_quantization(version, repository, local)
        if destination is None:
            return
        target = select_target(scan_targets(destination))
        if target is not None:
            print(f"\n已选择：{target['label']}")
            print(f"模型路径：{target['path']}")
            launch_model(target, launcher)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"发布模型失败：{exc}")


def process_uses_path(path: Path) -> bool:
    try:
        result = subprocess.run(
            ["/bin/ps", "-axo", "pid=,command="],
            capture_output=True, text=True, check=False,
        )
    except OSError:
        return False
    needle = str(path)
    return any(needle in line and "ps -axo" not in line for line in result.stdout.splitlines())


def uninstall_model() -> None:
    try:
        root = local_models_dir()
        repository = active_repository()
        versions = [version for model in model_directories(root)
                    for version in child_directories(model)
                    if is_loaded(repository / version.relative_to(root), version)]
        if not versions:
            print("没有可安全卸载的内置量化版本（需要外置仓库存在完整副本）。")
            return
        print(f"内置模型目录：{root}")
        for index, version in enumerate(versions, 1):
            print(f"  {index:2d}. {version.relative_to(root)}  {human_size(folder_size(version))}")
        version = select_number(versions, "选择要卸载的量化版本（0 返回）：", lambda x: x.name)
        if version is None:
            return
        relative = version.relative_to(root)
        if len(relative.parts) != 3 or version.resolve() != version:
            print("安全检查失败：拒绝删除非标准路径或符号链接。")
            return
        if process_uses_path(version):
            print("检测到运行进程仍引用该模型路径，请先停止对应服务。")
            return
        print(f"即将删除：{version}")
        print(f"释放空间：约 {human_size(folder_size(version))}")
        if input(f"输入「{relative}」确认删除：") != str(relative):
            print("名称不匹配，已取消。")
            return
        if not is_loaded(repository / relative, version) or process_uses_path(version):
            print("安全检查失败：模型正在使用或外置副本已变化。")
            return
        print("正在逐文件比对内外模型内容，确保不会删除唯一副本……")
        filecmp.clear_cache()
        source = repository / relative
        if any(not filecmp.cmp(source / name, version / name, shallow=False)
               for name in file_manifest(source)):
            print("安全检查失败：内外模型文件内容不同，未删除。")
            return
        if process_uses_path(version):
            print("模型正在使用，未删除。")
            return
        shutil.rmtree(version)
        print("量化版本已卸载，外置仓库中的原始模型不会受影响。")
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"卸载失败：{exc}")


def check_model_folder(folder: Path) -> list[str]:
    issues: list[str] = []
    targets = scan_targets(folder)
    if not targets:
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
                weight_map = index.get("weight_map", {})
                missing = sorted({
                    filename for filename in weight_map.values()
                    if not (Path(current) / filename).is_file()
                })
                if missing:
                    issues.append("Safetensors 缺少分片：" + ", ".join(missing[:8]))
            except (OSError, ValueError):
                issues.append(f"索引文件无法解析：{index_path.relative_to(folder)}")
    return issues


def manage_smb_share() -> None:
    helper = Path(__file__).with_name("model-smb-share.py")
    if not helper.is_file():
        print(f"SMB 共享模块缺失：{helper}")
        return
    subprocess.run([sys.executable, str(helper)], check=False)


def model_repository_menu() -> None:
    while True:
        repository = repository_path()
        print("\n========== 模型仓库 ==========")
        print(f"内置模型目录：{local_models_dir()}")
        print(f"外置模型仓库：{repository if repository else '未设置'}")
        print("  1. 设置 / 更换外置模型仓库")
        print("  2. 查看仓库模型")
        print("  3. 检查模型文件完整性")
        print("  4. 设置 / 更换内置模型目录")
        print("  5. SMB 网络共享（无桌面模式）")
        print("  0. 返回")
        choice = input("请选择：").strip()
        if choice == "0":
            return
        if choice == "1":
            ask_path()
        elif choice == "2":
            try:
                show_repo_models(active_repository())
            except (OSError, ValueError, RuntimeError) as exc:
                print(f"读取模型仓库失败：{exc}")
        elif choice == "4":
            ask_local_models_dir()
        elif choice == "5":
            manage_smb_share()
        elif choice == "3":
            try:
                repository = active_repository()
                folders = model_directories(repository)
            except (ValueError, RuntimeError) as exc:
                print(f"读取模型仓库失败：{exc}")
                continue
            except OSError as exc:
                report_repository_access_error(repository, exc)
                continue
            if not folders:
                print("仓库中没有模型文件夹。")
                continue
            for folder in folders:
                try:
                    versions = child_directories(folder)
                    issues = (["缺少量化版本目录"] if not versions else [])
                    for version in versions:
                        issues.extend(f"{version.name}: {issue}" for issue in check_model_folder(version))
                    target_count = len(versions)
                except OSError as exc:
                    report_repository_access_error(folder, exc)
                    continue
                if issues:
                    print(f"\n[异常] {folder.relative_to(repository)}")
                    for issue in issues:
                        print("  - " + issue)
                else:
                    print(f"[正常] {folder.relative_to(repository)} · {target_count} 个量化版本")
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


def main() -> int:
    if sys.platform != "darwin":
        print("模型发布功能目前仅支持 macOS。")
        return 1
    launcher = Path(sys.argv[1]).expanduser().resolve() if len(sys.argv) > 1 else Path("start-splash.sh").resolve()
    try:
        models_dir = local_models_dir()
        validate_distinct_roots(models_dir, repository_path())
        models_dir.mkdir(parents=True, exist_ok=True)
    except (OSError, ValueError) as exc:
        print("内置模型目录配置错误：" + str(exc))
        return 1

    while True:
        print("\n========================================")
        print("          TTYTools · 模型发布")
        print("========================================")
        print("内置模型目录：" + str(local_models_dir()))
        repository = repository_path()
        print("外置模型仓库：" + (str(repository) if repository else "未设置"))
        print("\n  1. 升级 Splash")
        print("  2. 发布模型")
        print("  3. 卸载模型")
        print("  4. 模型仓库")
        print("  0. 返回主菜单")
        choice = input("请选择：").strip()
        if choice == "0":
            return 0
        if choice == "1":
            upgrade_splash()
        elif choice == "2":
            publish_model(launcher)
        elif choice == "3":
            uninstall_model()
        elif choice == "4":
            model_repository_menu()
        else:
            print("无效选项，请输入 0–4。")


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\n已取消。")
        raise SystemExit(130)
