"""Explicit, scoped cleanup of regenerable developer-tool caches."""
from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

import model_repository as common


def confirm(prompt):
    return input(prompt + "？[y/N]：").strip().casefold() in ("y", "yes")


def query(command):
    return subprocess.run(command, capture_output=True, text=True, check=True).stdout.strip()


def installed(name):
    binary = shutil.which(name)
    if not binary:
        raise ValueError(f"未安装 {name}，不自动安装清理工具。")
    return binary


def hf_paths():
    home = Path(os.environ.get("HF_HOME") or
                str(Path(os.environ.get("XDG_CACHE_HOME") or "~/.cache") / "huggingface")).expanduser()
    hub = Path(os.environ.get("HF_HUB_CACHE") or os.environ.get("HUGGINGFACE_HUB_CACHE") or str(home / "hub")).expanduser()
    xet = Path(os.environ.get("HF_XET_CACHE") or str(home / "xet")).expanduser()
    return home, hub, xet


def overlaps(a, b):
    return a == b or a in b.parents or b in a.parents


def safe_cache(path, *, allow_hub=False):
    """Fail closed for broad/custom paths, symlinks, model libraries and credentials."""
    path = Path(path).expanduser()
    home = Path.home().resolve()
    if not path.is_absolute() or path.resolve() != path or home not in path.parents:
        raise ValueError(f"缓存路径不是当前用户下的真实绝对路径：{path}")
    bases = [home / ".cache", home / "Library/Caches", home / ".npm",
             home / "Library/pnpm/store", home / ".local/share/pnpm/store",
             home / ".pnpm-store"]
    if not any(base in path.parents or (path == base and base.name in (".npm", "store", ".pnpm-store"))
               for base in bases):
        raise ValueError(f"自定义缓存不在已知用户缓存目录内，仅支持手动分析：{path}")
    protected = [common.CONFIG_DIR, home / ".Trash", home / ".ssh", home / ".gnupg",
                 home / ".omlx", home / ".mtplx",
                 home / "Library/Application Support/Splash/models",
                 common.configured_path(common.LOCAL_MODELS_CONFIG, common.DEFAULT_LOCAL_MODELS),
                 common.configured_path(common.REPOSITORY_CONFIG)]
    hf_home, hub, _ = hf_paths()
    if not allow_hub:
        protected.append(hub)
    protected.extend([hf_home / "token", hf_home / "stored_tokens",
                      Path(os.environ.get("HF_TOKEN_PATH") or str(hf_home / "token")).expanduser()])
    for root in protected:
        if root is not None and overlaps(path, root.resolve()):
            raise ValueError(f"缓存与模型仓库或受保护目录重叠：{path}")
    if not path.exists():
        return None
    if not path.is_dir() or path.stat().st_uid != os.getuid() or os.path.ismount(path):
        raise ValueError(f"缓存目录不属于当前用户或是独立挂载点：{path}")
    return path


def allocated(path):
    total, seen = 0, set()
    device = path.stat().st_dev
    def fail(exc):
        raise exc
    for current, dirs, files in os.walk(path, followlinks=False, onerror=fail):
        for name in dirs + files:
            item = Path(current) / name
            info = item.lstat()
            if not stat.S_ISLNK(info.st_mode) and (
                    info.st_dev != device or os.path.ismount(item)):
                raise ValueError(f"缓存包含其他挂载点：{item}")
            key = info.st_dev, info.st_ino
            if key not in seen:
                total += info.st_blocks * 512
                seen.add(key)
    return total


def describe(path, warning, *, allow_hub=False):
    path = safe_cache(path, allow_hub=allow_hub)
    if path is None:
        print("缓存不存在，无需清理。")
        return None
    print(f"缓存目录：{path}")
    print("正在统计缓存占用……", flush=True)
    print(f"当前占用约：{common.format_size(allocated(path))}")
    print(warning)
    return path


def idle(path):
    result = subprocess.run(["/usr/sbin/lsof", "-nP", "-F", "p", "+D", str(path)],
                            capture_output=True, text=True)
    if result.returncode not in (0, 1) or result.stderr.strip() or result.stdout.strip():
        raise RuntimeError("缓存可能正在被使用或无法确认占用状态，请停止相关程序后重试。")


def report(before, path):
    after = shutil.disk_usage(path if path.exists() else path.parent).free
    print(f"磁盘可用空间增加：{common.format_size(max(0, after-before))}（当前可用：{common.format_size(after)}）")


def empty_directory(path, warning, *, confirmed=False):
    path = describe(path, warning)
    if path is None:
        return "skipped"
    identity = path.stat().st_dev, path.stat().st_ino
    if not confirmed and not confirm("确认清理上述缓存"):
        print("已取消。")
        return "skipped"
    if safe_cache(path) != path or (path.stat().st_dev, path.stat().st_ino) != identity:
        raise RuntimeError("缓存目录已变化，取消清理")
    print("正在检查目录和文件占用……", flush=True)
    allocated(path)
    idle(path)
    before = shutil.disk_usage(path).free
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if (info.st_dev, info.st_ino) != identity:
            raise RuntimeError("缓存目录已变化")
        names = os.listdir(fd)
        if not names:
            print("缓存已为空。")
            return "skipped"
        for index, name in enumerate(names, 1):
            print(f"  [{index}/{len(names)}] 正在清理：{name}", flush=True)
            entry = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISDIR(entry.st_mode):
                if entry.st_dev != identity[0] or os.path.ismount(path / name):
                    raise ValueError("缓存包含独立挂载点")
                if not shutil.rmtree.avoids_symlink_attacks:
                    raise RuntimeError("当前 Python 不支持安全目录删除")
                shutil.rmtree(name, dir_fd=fd)
            else:
                os.unlink(name, dir_fd=fd)
    finally:
        os.close(fd)
    report(before, path)
    return "done"


def run_cleanup(path, command, warning, *, confirmed=False):
    path = describe(path, warning)
    if path is None:
        return "skipped"
    if not confirmed and not confirm("确认执行缓存清理"):
        return "skipped"
    if safe_cache(path) != path:
        raise RuntimeError("缓存路径已变化")
    print("正在检查文件占用……", flush=True)
    idle(path)
    before = shutil.disk_usage(path).free
    print("正在执行工具自带清理命令……", flush=True)
    subprocess.run(command, check=True)
    report(before, path)
    return "done"


def brew_downloads(*, confirmed=False):
    brew = installed("brew")
    cache = Path(query([brew, "--cache"]))
    return empty_directory(cache / "downloads",
                    "仅删除 Homebrew 下载包；不删除 Cellar、Caskroom、旧版本或已安装软件。请先结束 brew 安装/升级。", confirmed=confirmed)


def hf_xet(*, confirmed=False):
    home, hub, xet = hf_paths()
    if overlaps(xet.resolve(), hub.resolve()) or overlaps(xet.resolve(), (home / "assets").resolve()):
        raise ValueError("Xet 与模型或 assets 缓存重叠")
    return empty_directory(xet, "仅清理 Xet 传输缓存；未完成上传的续传数据会丢失。请先停止 Hugging Face 上传/下载。", confirmed=confirmed)


def hf_hub():
    _, hub, _ = hf_paths()
    hub = describe(hub, "此处保存真实模型权重/数据集，并非普通临时文件。删除后可能需要重新下载，其他程序的符号链接可能失效。请先停止使用缓存的模型和下载任务。", allow_hub=True)
    if hub is None:
        return
    hf = installed("hf")
    subprocess.run([hf, "cache", "ls", "--cache-dir", str(hub)], check=True)
    ids = query([hf, "cache", "ls", "--cache-dir", str(hub), "-q"]).splitlines()
    if not ids:
        print("没有可清理的缓存仓库。")
        return
    for index, repo_id in enumerate(ids, 1):
        print(f"  {index}. {repo_id}")
    choice = input("选择缓存仓库编号（0 返回）：").strip()
    if choice in ("", "0"):
        return
    if not choice.isdigit() or not 1 <= int(choice) <= len(ids):
        raise ValueError("无效缓存仓库编号")
    target = ids[int(choice)-1].strip()
    if not re.fullmatch(r"(?:model|dataset|space|kernel)/[A-Za-z0-9][A-Za-z0-9_.-]*(?:/[A-Za-z0-9][A-Za-z0-9_.-]*)?", target):
        raise ValueError("请输入列表中完整的仓库 ID，不支持通配符或批量删除")
    if any(part in (".", "..") for part in target.split("/")):
        raise ValueError("无效仓库 ID")
    command = [hf, "cache", "rm", "--cache-dir", str(hub), target]
    subprocess.run(command + ["--dry-run"], check=True)
    if not confirm("确认永久移除该缓存仓库"):
        return
    if safe_cache(hub, allow_hub=True) != hub:
        raise RuntimeError("缓存路径已变化")
    idle(hub)
    before = shutil.disk_usage(hub).free
    subprocess.run(command + ["--yes"], check=True)
    report(before, hub)


def pip_cache(*, confirmed=False):
    command = [sys.executable, "-m", "pip", "cache"]
    path = Path(query(command + ["dir"]))
    return run_cleanup(path, command + ["purge"], "清理当前 Python 的 HTTP/wheel 缓存，不卸载已安装包。", confirmed=confirmed)


def npm_cache(*, confirmed=False):
    npm = installed("npm")
    path = Path(query([npm, "config", "get", "cache"]))
    return run_cleanup(path, [npm, "cache", "clean", "--force"], "清理 npm 包缓存，不删除项目 node_modules 或全局已安装包。", confirmed=confirmed)


def uv_cache(*, confirmed=False):
    uv = installed("uv")
    path = Path(query([uv, "cache", "dir"]))
    return run_cleanup(path, [uv, "cache", "prune"], "仅使用 uv 官方 prune；可能移除可重建的集中式环境。使用 symlink 安装模式的环境可能受影响。", confirmed=confirmed)


def pnpm_cache(*, confirmed=False):
    pnpm = installed("pnpm")
    path = Path(query([pnpm, "store", "path"]))
    return run_cleanup(path, [pnpm, "store", "prune"], "仅清理未引用的包存储；以后可能需要重新下载。", confirmed=confirmed)


def go_cache(*, confirmed=False):
    go = installed("go")
    path = Path(query([go, "env", "GOCACHE"]))
    return run_cleanup(path, [go, "clean", "-cache", "-testcache"], "清理 Go 构建/测试缓存，不删除模块下载缓存或项目源码。", confirmed=confirmed)


def java_info():
    gradle = Path(os.environ.get("GRADLE_USER_HOME") or "~/.gradle").expanduser() / "caches"
    maven = Path.home() / ".m2/repository"
    for name, path in (("Gradle 缓存（默认/环境变量）", gradle), ("Maven 本地仓库（默认）", maven)):
        if path.is_dir() and not path.is_symlink():
            print(f"{name}：{path} · {common.format_size(allocated(path))}")
        else:
            print(f"{name}：{path} · 不存在或不可访问")
    print("仅查看：Gradle 使用内置周期清理；Maven 本地仓库可能含未发布的本地构建产物，不自动删除。")


def easy_log_paths():
    root = Path(os.environ.get("SOFTWARE_ROOT") or "/opt/software").expanduser()
    if not root.is_absolute() or root == Path("/") or ".." in root.parts:
        raise ValueError("无效 Easy 项目 SOFTWARE_ROOT")
    agent = Path.home().resolve() / "Library/Application Support/EasyHostAgent"
    state = root / "deploy/state"
    # Exact filenames from the macOS deploy installer and update diagnostics.
    return [agent / "agent.stdout.log", agent / "agent.stderr.log",
            state / "easyhostagent-macos-lifecycle.log",
            state / "easyhostagent-update.stdout.log", state / "easyhostagent-update.stderr.log"]


def log_identity(path):
    if path.resolve() != path:
        raise ValueError(f"日志路径包含符号链接：{path}")
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
        raise ValueError(f"不是当前用户独立的普通日志文件：{path}")
    return info.st_dev, info.st_ino


def clear_log(path, identity):
    if log_identity(path) != identity:
        raise RuntimeError("日志文件已发生变化")
    # Preserve the inode for launchd's open stdout/stderr descriptors.
    fd = os.open(path, os.O_WRONLY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if (info.st_dev, info.st_ino) != identity or info.st_nlink != 1 or not stat.S_ISREG(info.st_mode):
            raise RuntimeError("日志文件已发生变化")
        os.ftruncate(fd, 0)
    finally:
        os.close(fd)


def easy_logs(*, confirmed=False):
    candidates = []
    issues = 0
    cleaned = 0
    for path in easy_log_paths():
        try:
            identity = log_identity(path)
            info = path.stat()
            candidates.append((path, identity, info.st_blocks * 512))
        except FileNotFoundError:
            continue
        except (ValueError, OSError) as exc:
            issues += 1
            print(f"跳过日志：{exc}")
    if not candidates:
        print("没有发现可清理的 Easy 本地日志。")
    else:
        for i, (path, _, size) in enumerate(candidates, 1):
            print(f"  {i}. {path} · {common.format_size(size)}")
        print(f"日志合计占用约：{common.format_size(sum(row[2] for row in candidates))}")
        print("清理时保留日志文件本身，EasyHostAgent 不重启；正在更新时的部署日志会跳过。")
        choice = "a" if confirmed else input("选择日志编号（A 全部，0 返回）：").strip().lower()
        if choice in ("", "0"):
            return
        if choice == "a":
            selected = candidates
        elif choice.isdigit() and 1 <= int(choice) <= len(candidates):
            selected = [candidates[int(choice)-1]]
        else:
            raise ValueError("无效日志编号")
        if not confirmed and not confirm("确认清空所选 Easy 日志内容（历史诊断信息将丢失）"):
            return "skipped"
        for index, (path, identity, _) in enumerate(selected, 1):
            print(f"  [{index}/{len(selected)}] 正在处理日志：{path}", flush=True)
            try:
                if path.name not in ("agent.stdout.log", "agent.stderr.log"):
                    result = subprocess.run(["/usr/sbin/lsof", "-nP", "-F", "p", str(path)],
                                            capture_output=True, text=True)
                    if result.returncode not in (0, 1) or result.stdout.strip() or result.stderr.strip():
                        issues += 1
                        print(f"跳过正在使用或无法确认状态的部署日志：{path}")
                        continue
                before = shutil.disk_usage(path).free
                clear_log(path, identity)
                cleaned += 1
                print(f"已清空：{path}")
                report(before, path)
            except (OSError, ValueError, RuntimeError) as exc:
                issues += 1
                print(f"日志清理失败：{path}：{exc}")
    print("EasyNetTopo 容器日志由 Docker 管理，不直接删除或截断 Docker 内部日志。")
    print("查看：docker logs --tail 100 easynettopo")
    return "partial" if issues and cleaned else "skipped" if not cleaned else "done"


def batch_actions():
    return [
        ("Homebrew 下载缓存", brew_downloads, "brew"),
        ("Hugging Face Xet 传输缓存", hf_xet, None),
        ("Python pip 缓存", pip_cache, None),
        ("npm 下载缓存", npm_cache, "npm"),
        ("uv 未使用缓存", uv_cache, "uv"),
        ("pnpm 未引用包存储", pnpm_cache, "pnpm"),
        ("Go 构建/测试缓存", go_cache, "go"),
        ("Easy 项目日志", easy_logs, None),
    ]


def clean_all():
    actions = batch_actions()
    print("\n========== 全部清理 ==========")
    for index, (name, _, _) in enumerate(actions, 1):
        print(f"  {index}. {name}")
    print("保留 Hugging Face Hub 模型权重、Maven/Gradle 仓库、Docker 容器日志、废纸篓及 Splash 缓存。")
    print("请先停止相关下载和构建。Xet 未完成传输可能无法续传；Easy 历史日志将被清空。")
    if not confirm("确认执行全部清理"):
        print("已取消。")
        return
    home = Path.home()
    before = shutil.disk_usage(home).free
    results = {"done": 0, "skipped": 0, "partial": 0, "failed": 0}
    labels = {"done": "完成", "skipped": "跳过", "partial": "部分完成", "failed": "失败"}
    started = time.monotonic()
    completed = 0
    try:
        for index, (name, action, executable) in enumerate(actions, 1):
            print(f"\n[{index}/{len(actions)}] {completed * 100 // len(actions)}% · 正在处理 {name}", flush=True)
            step_start = time.monotonic()
            try:
                if executable and not shutil.which(executable):
                    print(f"未安装 {executable}，跳过。")
                    status = "skipped"
                else:
                    status = action(confirmed=True)
                    if status not in results:
                        status = "skipped"
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                print(f"清理未完成：{exc}")
                status = "failed"
            results[status] += 1
            completed += 1
            print(f"[{completed}/{len(actions)}] {completed * 100 // len(actions)}% · {name}：{labels[status]} · {time.monotonic()-step_start:.1f}s", flush=True)
    except KeyboardInterrupt:
        print("\n已中断全部清理，后续项目未执行。")
    finally:
        print("\n========== 清理汇总 ==========")
        print(f"已处理 {completed}/{len(actions)} 项 · 耗时 {time.monotonic()-started:.1f}s")
        print(" · ".join(f"{labels[key]} {count}" for key, count in results.items()))
        report(before, home)


def menu():
    actions = [
        ("全部清理", clean_all),
        ("Homebrew 下载缓存", brew_downloads),
        ("Hugging Face Xet 传输缓存", hf_xet),
        ("Hugging Face Hub 模型/数据缓存（逐仓库）", hf_hub),
        ("Python pip 缓存", pip_cache),
        ("npm 下载缓存", npm_cache),
        ("uv 未使用缓存", uv_cache),
        ("pnpm 未引用包存储", pnpm_cache),
        ("Go 构建/测试缓存", go_cache),
        ("查看 Maven / Gradle 占用", java_info),
        ("清理 Easy 项目日志", easy_logs),
    ]
    while True:
        print("\n========== 缓存清除 ==========")
        for index, (name, _) in enumerate(actions, 1):
            print(f"  {index}. {name}")
        print("  0. 返回")
        try:
            choice = input("请选择：").strip()
            if choice in ("", "0"):
                return
            if not choice.isdigit() or not 1 <= int(choice) <= len(actions):
                print("无效选项。")
                continue
            actions[int(choice)-1][1]()
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            print(f"缓存清理未完成：{exc}")
        except (KeyboardInterrupt, EOFError):
            print("\n已返回。")
            return
