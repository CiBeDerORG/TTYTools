#!/usr/bin/env python3
"""Interactive ncdu disk-space analysis for TTYTools."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import model_repository as common

DATA_VOLUME = Path("/System/Volumes/Data")
THREADS = 8


def confirm(prompt):
    return input(prompt + "？[y/N]：").strip().casefold() in ("y", "yes")


def ensure_ncdu():
    binary = shutil.which("ncdu")
    if binary:
        return str(Path(binary).resolve())
    brew = shutil.which("brew")
    if not brew:
        print("请先安装 Homebrew，然后执行 brew install ncdu。")
        return None
    if not confirm("未安装 ncdu，是否通过 Homebrew 安装"):
        return None
    subprocess.run([brew, "install", "ncdu"], check=True)
    binary = shutil.which("ncdu")
    if not binary:
        raise RuntimeError("ncdu 安装完成但当前 PATH 中未找到命令")
    return str(Path(binary).resolve())


def ncdu_options(binary):
    """Keep older ncdu releases usable; threads require ncdu 2.5+."""
    result = subprocess.run([binary, "--help"], capture_output=True, text=True, check=True)
    help_text = result.stdout + result.stderr
    options = ["--ignore-config", "-x", "--enable-delete", "--confirm-delete", "--disable-shell"]
    if "--threads" in help_text:
        options.extend(["-t", str(THREADS)])
    return options


def scan_command(binary, directory, *, elevated=False):
    path = directory.expanduser().resolve(strict=True)
    if not path.is_dir():
        raise ValueError("请选择有效目录")
    command = [binary, *ncdu_options(binary), str(path)]
    # Deletion is explicit and confirmed by ncdu; never expose a root shell.
    if elevated:
        command.insert(0, "/usr/bin/sudo")
    return command


def external_volumes(repository, volumes=Path("/Volumes")):
    """Only list actual mounted external volumes, not stale directories or symlinks."""
    found = []
    if not volumes.is_dir():
        return found
    for path in sorted(volumes.iterdir(), key=lambda p: p.name.casefold()):
        if path.is_symlink() or not path.is_dir() or not os.path.ismount(path):
            continue
        try:
            info = repository.diskutil_plist("info", "-plist", str(path))
            if not repository.volume_is_external(info):
                continue
            mount = info.get("MountPoint")
            if not mount or Path(mount).resolve() != path.resolve():
                continue
            found.append(path.resolve())
        except (OSError, ValueError, RuntimeError):
            continue
    return found


def choose_external(repository):
    volumes = external_volumes(repository)
    if not volumes:
        print("没有检测到已挂载的外置磁盘。")
        return None
    print("\n========== 选择外置磁盘 ==========")
    for index, path in enumerate(volumes, 1):
        total, free = common.capacity(path)
        print(f"  {index}. {path.name} · 可用 {common.format_size(free)} / {common.format_size(total)}")
    answer = input("请选择磁盘（0 返回）：").strip()
    if not answer or answer == "0":
        return None
    if not answer.isdigit() or not 1 <= int(answer) <= len(volumes):
        raise ValueError("无效磁盘编号")
    path = volumes[int(answer) - 1]
    if path not in external_volumes(repository):
        raise RuntimeError("所选磁盘已卸载或挂载点发生变化")
    return path


def custom_directory():
    raw = input("输入目录绝对路径（回车返回）：").strip()
    if not raw:
        return None
    path = Path(raw).expanduser()
    if not path.is_absolute():
        raise ValueError("请输入绝对路径，例如 ~/AI/models")
    return path.resolve(strict=True)


def scan(binary, directory, *, elevated=False):
    command = scan_command(binary, directory, elevated=elevated)
    path = Path(command[-1])
    total, free = common.capacity(path)
    print(f"\n分析目录：{path}")
    print(f"磁盘可用：{common.format_size(free)} / {common.format_size(total)}")
    print("ncdu：方向键浏览，回车进入，d 删除（需确认），q 返回工具箱。")
    print("删除将直接移除文件，不进入废纸篓；模型仓库的备份校验和运行状态保护不适用于 ncdu。")
    if elevated:
        print("管理员模式允许删除当前权限可操作的文件，请谨慎处理系统目录；仍受 macOS 完全磁盘访问权限限制。")
    result = subprocess.run(command, check=False)
    if result.returncode:
        print(f"ncdu 已退出（状态码：{result.returncode}）；如遇权限错误，请检查完全磁盘访问权限。")


def menu():
    if sys.platform != "darwin":
        print("磁盘空间分析模块仅支持 macOS。")
        return 1
    binary = None
    repository = common.repository_module()
    while True:
        print("\n========== TTYTools · 磁盘空间分析 ==========")
        print("分析引擎：ncdu · 支持删除（需确认）")
        print("  1. 分析内置磁盘")
        print("  2. 分析外置磁盘")
        print("  3. 分析内置模型仓库")
        print("  4. 分析外置模型仓库")
        print("  5. 分析 Splash 缓存")
        print("  6. 自定义分析目录")
        print("  0. 返回主菜单")
        try:
            choice = input("请选择：").strip()
            if choice in ("", "0"):
                return 0
            elevated = False
            if choice == "1":
                directory = DATA_VOLUME
                elevated = confirm("是否使用管理员权限扫描内置数据卷（包括删除权限）")
            elif choice == "2":
                directory = choose_external(repository)
            elif choice == "3":
                directory = repository.local_models_dir()
            elif choice == "4":
                # Reuse the configured volume UUID and automatic mount logic.
                directory = repository.active_repository()
            elif choice == "5":
                directory = repository.splash_cache_dir()
            elif choice == "6":
                directory = custom_directory()
            else:
                print("无效选项，请输入 0–6。")
                continue
            if directory is None:
                continue
            if not directory.is_dir():
                print(f"目录不存在或不可访问：{directory}")
                continue
            if binary is None:
                binary = ensure_ncdu()
            if binary:
                scan(binary, directory, elevated=elevated)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            print(f"磁盘分析失败：{exc}")
        except (EOFError, KeyboardInterrupt):
            print("\n已返回。")
            return 0


if __name__ == "__main__":
    raise SystemExit(menu())
