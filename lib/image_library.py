"""Inspect shared image components without loading models or modifying their files."""
from collections import Counter
import json
from pathlib import Path
import shutil
import stat

import image_download_queue as images
from image_components import ROLES
import model_download_hf as hf
import model_download_queue as queue
from model_repository import format_size


def _read_record(root, path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > 16 * 1024 * 1024:
        raise ValueError("组合记录必须是普通 JSON 文件且不超过 16 MiB")
    record = json.loads(path.read_text(encoding="utf-8"))
    if (not isinstance(record, dict) or record.get("schema") != 1
            or not isinstance(record.get("title"), str) or not record["title"].strip()
            or not record["title"].isprintable() or not isinstance(record.get("components"), list)
            or not record["components"]):
        raise ValueError("组合记录格式异常")
    components = {}
    for item in record["components"]:
        if (not isinstance(item, dict) or not all(isinstance(item.get(k), str)
                                                 for k in ("repo", "revision", "version", "format"))):
            raise ValueError("组合组件记录格式异常")
        files = images.component_files(root, item)
        key = f"{item['role']}/{item['name']}"
        if key in components:
            raise ValueError("组件重复：" + key)
        components[key] = files
    return record, components


def _inventory(directory):
    """Count each on-disk component once, including ones not in any record."""
    sizes = {}
    for role in sorted(ROLES):
        folder = directory / role
        if folder.is_symlink():
            print(f"已跳过符号链接：{folder}")
            continue
        if not folder.is_dir():
            continue
        for path in folder.iterdir():
            if path.name.startswith(".") or path.name.endswith(".aria2"):
                continue
            if path.is_symlink():
                print(f"已跳过符号链接：{path}")
                continue
            entries = path.rglob("*") if path.is_dir() else [path]
            sizes[f"{role}/{path.name}"] = sum(
                info.st_size for p in entries if stat.S_ISREG((info := p.lstat()).st_mode))
    return sizes


def _check(files, hashes):
    missing = checked = 0
    for path, entry in files:
        try:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode):
                return False, "非常规文件：" + entry["name"]
            if path.with_name(path.name + ".aria2").exists():
                return False, "未完成：" + entry["name"]
            if info.st_size != entry["size"]:
                return False, "大小不符：" + entry["name"]
            if hashes and (entry.get("sha256") or entry.get("git_blob")):
                if not hf.verify_file(path, entry):
                    return False, "哈希不符：" + entry["name"]
                checked += 1
        except FileNotFoundError:
            missing += 1
        except OSError as exc:
            return False, f"无法读取：{exc}"
    if missing:
        return False, "缺失" if missing == len(files) else f"未完成，缺少 {missing} 个文件"
    if not hashes:
        return True, "大小符合"
    if not checked:
        return True, "无哈希，仅核对大小"
    return True, f"大小符合，哈希通过 {checked}/{len(files)}"


def show_library(root: Path, hashes=False):
    directory = root / "Image"
    manifests = directory / "manifests"
    if directory.is_symlink() or manifests.is_symlink():
        raise ValueError("图片组件库或组合记录目录不能为符号链接")
    print(f"\n========== 图片组件库 ==========\n{directory}")
    sizes = _inventory(directory)
    records, files, references = [], {}, Counter()
    conflicts = set()
    for path in sorted(manifests.glob("*.json")):
        if path.name.startswith("."):
            continue
        try:
            record, components = _read_record(root, path)
        except (ValueError, KeyError, OSError, RuntimeError, TypeError) as exc:
            print(f"已跳过异常组合记录 {path.name}：{exc}")
            continue
        records.append(record)
        references.update(components.keys())
        for key, items in components.items():
            signature = {p: (f["size"], f.get("sha256"), f.get("git_blob")) for p, f in items}
            if key in files and files[key][0] != signature:
                conflicts.add(key)
            files[key] = signature, items
    if hashes:
        print("正在只读校验文件大小和可用哈希，较大的权重可能需要几分钟……", flush=True)
    states = {key: (False, "组合记录中的文件信息冲突") if key in conflicts else _check(items, hashes)
              for key, (_, items) in files.items()}
    print("\n下载组合记录（仅检查文件，不验证推理兼容性）")
    if not records:
        print("  暂无记录")
    for i, record in enumerate(records, 1):
        keys = [f"{item['role']}/{item['name']}" for item in record["components"]]
        ready = sum(states[key][0] for key in keys)
        status = "文件齐全" if ready == len(keys) else "未完成或异常"
        print(f"  {i}. {record['title']}  [{status} {ready}/{len(keys)}]")
        for key in keys:
            print(f"      {key}")
    print(f"\n共享组件 · 去重后文件大小 {format_size(sum(sizes.values()))}")
    if not sizes and not files:
        print("  暂无组件")
    for key in sorted(sizes.keys() | files.keys()):
        status = states[key][1] if key in states else "无组合记录，无法校验"
        print(f"  {key} · {format_size(sizes.get(key, 0))} · 引用 {references[key]} 次 · {status}")
    return records


def _complete(root, identity, record):
    components = record["components"]
    plan = images.preview(root, identity, components)
    for item, state in zip(components, plan["statuses"]):
        print(f"  {item['role']}/{item['name']} · {state}")
    print(f"需下载 {format_size(plan['missing'])} · 队列预留 {format_size(plan['reserved'])}"
          f" · 可用空间 {format_size(plan['free'])}")
    if not plan["tasks"]:
        print("无需新增下载任务。")
        return
    if plan["reserved"] > plan["free"]:
        print("外置盘空间不足，未创建下载任务。")
        return
    if not shutil.which("aria2c"):
        print("请先到「模型下载 → 3. aria2 服务管理 → 1. 安装 / 启动服务」安装 aria2。")
        return
    if input(f"确认补齐「{record['title']}」的缺失组件？[y/N]：").strip().lower() != "y":
        return
    ids = images.enqueue_bundle(root, identity, record["title"], components, queue.settings()["endpoint"])
    if ids:
        print(f"已创建或复用 {len(ids)} 个下载任务。")
        queue.service_start()


def library_menu():
    identity = queue.repository_identity()
    root = queue.mounted_repository(identity)
    records = show_library(root)
    if not records:
        return
    action = input("\n  1. 校验全部组合的大小和哈希\n  2. 补齐缺失组件\n  0. 返回\n请选择：").strip()
    if action == "1":
        show_library(root, hashes=True)
    elif action == "2":
        choice = input("选择组合编号（0 返回）：").strip()
        if choice.isdecimal() and 1 <= int(choice) <= len(records):
            _complete(root, identity, records[int(choice) - 1])
