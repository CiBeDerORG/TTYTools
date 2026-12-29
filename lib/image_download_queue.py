"""Plan shared image files and commit one pinned aria2 task per missing component."""
import hashlib
import json
import os
import re
import secrets
import shutil
import sys
import time
import unicodedata
from pathlib import Path

import image_components as catalog
import model_download_hf as hf
import model_download_queue as queue
import model_repository as common


def component_target(root, component):
    """Accept only targets derived from a checked component, never a stored path."""
    repo, revision = component["repo"], component["revision"]
    if hf.repo_id(repo) != repo or not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("图片组件需要明确的仓库名和固定的提交 SHA")
    role, files = component["role"], component["files"]
    catalog.validate_component(role, files)
    name = hf.component(hf.relative_name(component["name"]))
    if len(files) == 1:
        if name != files[0]["name"]:
            raise ValueError("单文件组件必须保留原文件名")
    elif any((Path(f["remote"]).parent.name or repo.split("/")[1]) != name for f in files):
        raise ValueError("组件目录名和远程目录不匹配")
    target = root / "Image" / role / name
    if target.resolve() != target or target.is_symlink():
        raise ValueError("图片组件路径包含符号链接：" + str(target))
    return target


def component_files(root, component):
    target = component_target(root, component)
    files = component["files"]
    parent = target.parent if len(files) == 1 else target
    paths = [(parent / f["name"], f) for f in files]
    if any(p.resolve() != p or p.is_symlink() for p, _ in paths):
        raise ValueError("图片组件文件路径包含符号链接")
    return paths


def check_existing(root, component, hashes, identities=None):
    paths = component_files(root, component)
    target = paths[0][0] if len(paths) == 1 else paths[0][0].parent
    if not target.exists():
        return False
    for path, entry in paths:
        control = path.with_name(path.name + ".aria2")
        if control.exists() or control.is_symlink():
            raise ValueError("已有组件仍有下载控制文件，请先检查：" + str(path))
        if not path.is_file() or path.stat().st_size != entry["size"]:
            raise ValueError("已有组件不完整或大小冲突，拒绝覆盖：" + str(path))
        if hashes:
            identity = queue.verified_file_identity(path, entry)
            if identities is not None:
                identities[path] = identity
    if hashes:
        check_staged(target.parent if len(paths) == 1 else target, component)
    return True


def check_staged(folder, component):
    """JSON files are data only. Never load custom nodes or execute remote code."""
    names = {file["name"] for file in component["files"]}
    for name in names:
        if not name.endswith(".json") or name.endswith("tokenizer.json"):
            continue
        path = folder / name
        if path.stat().st_size > 32 * 1024 * 1024:
            raise ValueError("组件配置文件过大：" + name)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, RecursionError) as exc:
            raise ValueError("组件 JSON 无效：" + name) from exc
        if not isinstance(data, dict):
            raise ValueError("组件 JSON 结构无效：" + name)
        if ".safetensors.index." in name:
            weights = data.get("weight_map")
            if not isinstance(weights, dict) or not weights or any(
                    not isinstance(n, str) or n not in names or not n.endswith(".safetensors")
                    for n in weights.values()):
                raise ValueError("组件索引引用缺失的分片：" + name)


def publish_file(source, dest):
    """Use an exclusive same-volume move on macOS, including non-hardlink volumes."""
    if sys.platform == "darwin":
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.renamex_np(os.fsencode(source), os.fsencode(dest), 0x00000004):  # RENAME_EXCL
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code), str(dest))
    else:
        os.link(source, dest, follow_symlinks=False)
        source.unlink()


def _key(component):
    name = unicodedata.normalize("NFC", component["name"].casefold())
    return component["role"], name


def _plan(root, identity, components, tasks, *, hashes=False):
    if not components:
        raise ValueError("尚未选择图片组件")
    pending, reserved = {}, 0
    for task in tasks:
        if task["repository"] != identity or task["state"] == "complete":
            continue
        if task["state"] != "cancelled":
            reserved += max(0, task["total"] - task.get("done", 0))
        if task.get("kind") == "image_component":
            pending[_key(task)] = task
    total = missing = 0
    statuses, work, identities, seen = [], [], {}, set()
    for component in components:
        present = check_existing(root, component, hashes, identities)
        key = _key(component)
        if key in seen:
            raise ValueError("组合中组件目标重复：" + component["name"])
        seen.add(key)
        size = sum(f["size"] for f in component["files"])
        total += size
        if present:
            statuses.append("已校验" if hashes else "已有，待校验")
            continue
        old = pending.get(key)
        if old:
            if any(old[k] != component[k] for k in ("repo", "revision", "files", "name")):
                raise ValueError("其他下载任务已占用该文件名，请先检查任务：" + component["name"])
            if old["state"] in ("pausing", "cancelling"):
                raise ValueError("组件任务正在停止，稍后重试：" + old["id"])
            left = max(0, size - old.get("done", 0))
            if old["state"] == "cancelled":
                reserved += left
            statuses.append("复用任务 " + old["id"])
        else:
            left = size
            reserved += size
            statuses.append("待下载")
        missing += left
        work.append((component, old))
    free = shutil.disk_usage(root).free
    return (dict(total=total, missing=missing, reserved=reserved, free=free, statuses=statuses,
                 tasks=len(work)), work, identities)


def preview(root, identity, components):
    return _plan(root, identity, components, queue.tasks())[0]


def _record(title, components):
    if not isinstance(title, str) or not title.strip() or not title.isprintable():
        raise ValueError("组合名称无效")
    # Do not persist credentials, absolute paths, or transient menu data.
    items = [{key: c[key] for key in ("repo", "revision", "role", "version", "name", "format", "files")}
             for c in components]
    return {"schema": 1, "title": title, "components": sorted(items, key=_key)}


def _task(identity, base, component):
    now = time.time()
    return dict(component, id=secrets.token_hex(12), kind="image_component", quant=component["name"],
                repository=identity, endpoint=base, created=now, updated=now, desired="run",
                state="queued", done=0, speed=0, total=sum(f["size"] for f in component["files"]))


def enqueue_bundle(root, identity, title, components, base):
    """Verify existing weights without holding the worker lock, then reserve all files."""
    base = hf.endpoint(base)
    if queue.mounted_repository(identity) != root:
        raise queue.DiskUnavailable("外置仓库路径发生变化")
    record = _record(title, components)
    items = record["components"]
    _, _, verified = _plan(root, identity, items, queue.tasks(), hashes=True)
    digest = hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest()
    manifest = root / "Image" / "manifests" / (digest + ".json")
    device = root.stat().st_dev
    with queue.lock("queue"):
        if queue.mounted_repository(identity, mount_if_needed=False) != root or root.stat().st_dev != device:
            raise queue.DiskUnavailable("外置仓库设备发生变化")
        current = [queue.read_json(p) for p in (queue.ROOT / "tasks").glob("*.json")]
        plan, work, _ = _plan(root, identity, items, current)
        if plan["reserved"] > plan["free"]:
            raise ValueError("外置盘空间不足，队列需要 " + common.format_size(plan["reserved"])
                             + "，可用 " + common.format_size(plan["free"]))
        for component in items:
            for path, _ in component_files(root, component):
                if path.exists() and verified.get(path) != queue.regular_file_identity(path):
                    raise ValueError("已有组件在校验期间变化，请重新确认：" + str(path))
        queue.ensure_child_dirs(root, ("Image", "manifests"), device)
        if manifest.is_symlink() or (manifest.exists() and queue.read_json(manifest) != record):
            raise ValueError("已有组合记录异常，拒绝覆盖")
        ids, changes = [], []
        for component, old in work:
            task = old or _task(identity, base, component)
            ids.append(task["id"])
            if not old or task["state"] in ("paused", "failed", "cancelled"):
                changes.append((queue.task_path(task["id"]), old,
                                dict(task, state="queued", desired="run", speed=0, error="", updated=time.time())))
        written = []
        try:
            for path, old, new in changes:
                queue.write_json(path, new)
                written.append((path, old))
            if not manifest.exists():
                queue.write_json(manifest, record)
        except OSError:
            # No worker can claim a partially enqueued bundle while we hold the lock.
            for path, old in reversed(written):
                if old is None:
                    path.unlink(missing_ok=True)
                else:
                    queue.write_json(path, old)
            raise
    return ids
