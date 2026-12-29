"""Durable aria2 model download queue with launchd and SSH worker support."""
import contextlib
import fcntl
import importlib.util
import json
import os
import plistlib
import re
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path
from urllib.request import Request, build_opener, ProxyHandler
import model_download_hf as hf
import model_repository as common

ROOT = Path.home() / ".config/ttytools/aria2"
LOG = Path.home() / "Library/Logs/TTYTools/aria2.log"
AGENT = "org.cibeder.ttytools.model-download"
DEFAULTS = {"endpoint": hf.OFFICIAL, "concurrent": 3, "connections": 16,
            "port": 6800, "limit": "0"}
STOP = False
DETACHED_PROCESS = None
ACTIVE = {"starting", "downloading", "verifying", "aria_verifying", "finalizing", "importing", "pausing", "cancelling"}


class DiskUnavailable(RuntimeError):
    pass


def publish_module():
    return common.repository_module()


def prepare():
    ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    ROOT.chmod(0o700)
    (ROOT / "tasks").mkdir(exist_ok=True, mode=0o700)


def write_json(path, data):
    temp = path.with_name("." + path.name + "." + secrets.token_hex(6))
    try:
        with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


@contextlib.contextmanager
def lock(name, blocking=True):
    prepare()
    with (ROOT / (name + ".lock")).open("a") as f:
        fcntl.flock(f, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def settings():
    p = ROOT / "settings.json"
    data = dict(DEFAULTS)
    if p.exists():
        data.update(read_json(p))
    hf.endpoint(data["endpoint"])
    if not 1 <= int(data["concurrent"]) <= 16 or not 1 <= int(data["connections"]) <= 16:
        raise ValueError("并发配置无效")
    if not 1024 <= int(data["port"]) <= 65535 or not re.fullmatch(r"\d+[KMG]?", str(data["limit"])):
        raise ValueError("RPC 端口或限速配置无效")
    return data


def validate_task_id(task_id):
    if not re.fullmatch(r"[0-9a-f]{24}", task_id):
        raise ValueError("无效任务 ID")
    return task_id


def task_path(task_id):
    validate_task_id(task_id)
    return ROOT / "tasks" / (task_id + ".json")


def tasks():
    prepare()
    with lock("queue"):
        return sorted([read_json(p) for p in (ROOT / "tasks").glob("*.json")],
                      key=lambda task: task["created"])


def get_task(task_id):
    return read_json(task_path(task_id))


def update(task_id, **changes):
    with lock("queue"):
        t = get_task(task_id)
        # A worker progress update must not erase a pending user request.
        if t["desired"] != "run" and changes.get("state") in ACTIVE:
            changes.pop("state", None)
        t.update(changes, updated=time.time())
        write_json(task_path(task_id), t)
        return t


def log(task, message):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), "INFO [MODEL_DOWNLOAD] [taskId=" + task["id"] + "]", message, flush=True)
    try:
        common.get_logger("MODEL_DOWNLOAD").info("[taskId=%s] %s", task["id"], message)
    except OSError:
        pass


def repository_identity():
    pub = publish_module()
    root = pub.active_repository().resolve()
    if not root.is_dir() or not os.access(root, os.W_OK | os.X_OK):
        raise RuntimeError("外置仓库不可写")
    if len(root.parts) < 3 or root.parts[:2] != ("/", "Volumes"):
        raise RuntimeError("模型下载只允许写入 /Volumes 下的已挂载外置磁盘")
    info = pub.diskutil_plist("info", "-plist", str(Path(*root.parts[:3])))
    mount = Path(info["MountPoint"]).resolve()
    if not info.get("VolumeUUID") or not pub.volume_is_external(info) or not root.is_relative_to(mount):
        raise RuntimeError("无法确认外置卷身份")
    return {"uuid": info["VolumeUUID"], "relative": str(root.relative_to(mount))}


def configured_repository():
    """Resolve the configured repository for display without mounting a disk."""
    saved = common.configured_path(common.REPOSITORY_CONFIG)
    if saved is None or saved.parts[:2] != ("/", "Volumes"):
        return saved

    # A different disk may now have the same name. Verify the saved identity.
    record = read_json(common.REPOSITORY_CONFIG.with_suffix(".volume.json"))
    if (not isinstance(record, dict) or record.get("saved_path") != str(saved)
            or not isinstance(record.get("uuid"), str) or not record["uuid"]
            or record.get("relative") != str(Path(*saved.parts[3:]))):
        return None
    return mounted_repository(record, mount_if_needed=False)


def mounted_repository(identity, mount_if_needed=True):
    pub = publish_module()
    info = pub.diskutil_plist("info", "-plist", identity["uuid"])
    if info.get("VolumeUUID") != identity["uuid"] or not pub.volume_is_external(info):
        raise RuntimeError("外置磁盘 UUID 不匹配")
    if not info.get("MountPoint"):
        if not mount_if_needed:
            raise DiskUnavailable("下载期间外置磁盘已卸载")
        device = info.get("DeviceIdentifier", "")
        if not re.fullmatch(r"disk\d+s\d+", device):
            raise RuntimeError("外置磁盘未挂载")
        result = pub.run_diskutil("mount", device)
        if result.returncode:
            raise RuntimeError("外置磁盘未挂载，请在菜单重新挂载")
        info = pub.diskutil_plist("info", "-plist", identity["uuid"])
    if not info.get("MountPoint") or info.get("VolumeUUID") != identity["uuid"]:
        raise RuntimeError("外置磁盘未挂载")
    mount = Path(info["MountPoint"]).resolve()
    if not os.path.ismount(mount):
        raise RuntimeError("外置磁盘挂载点不可用")
    relative = Path(identity["relative"])
    root = mount / relative
    if relative.is_absolute() or ".." in relative.parts or root.resolve() != root or not root.is_dir():
        raise RuntimeError("外置模型仓库目录不存在或路径不安全")
    if root.stat().st_dev != mount.stat().st_dev:
        raise RuntimeError("仓库不在选定外置磁盘上")
    return root


def target(root, task):
    if task.get("kind") == "image_component":
        from image_download_queue import component_target
        return component_target(root, task)
    author, model = hf.repo_id(task["repo"]).split("/")
    return root / author / model / hf.component(task["quant"])


def staging(root, task):
    return root / ".ttytools-downloads" / validate_task_id(task["id"])


def verify_entry(folder, entry, hashes=True):
    name = entry["name"]
    path = folder / (hf.relative_name(name) if "/" in name else hf.component(name))
    return path.parent.resolve() == path.parent and hf.verify_file(path, entry, hashes)


def verify_directory(folder, files, hashes=True):
    if folder.resolve() != folder or not folder.is_dir():
        return False
    return all(verify_entry(folder, f, hashes) for f in files)


def validate_download(kind, revision, quant, files):
    if kind not in ("model", "visual", "both", "draft", "image") or not files:
        raise ValueError("下载内容无效")
    if kind == "image":
        if not re.fullmatch(r"[0-9a-f]{40}", revision) or not hf.is_image_variant(quant):
            raise ValueError("图片模型必须使用固定提交和有效版本目录")
        hf.validate_image_manifest(files)
        return
    if kind == "draft" and (not re.fullmatch(r"[0-9a-f]{40}", revision) or quant != "DRAFT-" + revision):
        raise ValueError("草稿下载必须使用固定提交版本目录")
    for entry in files:
        hf.component(entry["name"])
        if entry["name"].lower().endswith(".gguf") and hf.gguf_role(entry.get("remote", entry["name"])) == "image":
            raise ValueError("这是图片生成 GGUF，请在视觉模型下载中重新选择组件")


def check_destination(dest, files, kind):
    """An image pipeline is a single snapshot. Never mix components across revisions."""
    if verify_directory(dest, files):
        if kind != "image" or not hf.check_image_folder(dest):
            return True
    if kind == "image":
        raise ValueError("已有图片模型不完整或与当前版本不一致，请先检查或移走该目录：" + str(dest))
    if not dest.is_dir() or any((dest / f["name"]).exists() or (dest / f["name"]).is_symlink()
                                for f in files if not hf.verify_file(dest / f["name"], f)):
        raise ValueError("已有同名文件与远程文件不一致，拒绝覆盖；请人工核查")
    return False


def enqueue(repo, revision, quant, files, base, kind="model"):
    validate_download(kind, revision, quant, files)
    identity = repository_identity()
    root = mounted_repository(identity)
    t = {"id": secrets.token_hex(12), "repo": hf.repo_id(repo), "revision": revision,
         "quant": hf.component(quant), "kind": kind, "files": files, "endpoint": hf.endpoint(base),
         "repository": identity, "created": time.time(), "updated": time.time(),
         "state": "queued", "desired": "run", "done": 0, "speed": 0,
         "total": sum(f["size"] for f in files)}
    dest = target(root, t)
    if dest.resolve() != dest:
        raise ValueError("目标路径存在符号链接")
    if dest.exists() and check_destination(dest, files, kind):
        print("目标文件已通过校验，不重复下载。")
        return None
    with lock("queue"):
        for p in (ROOT / "tasks").glob("*.json"):
            old = read_json(p)
            if old.get("kind") == "image_component" or (old.get("kind") == "image") != (kind == "image"):
                continue
            if (old["repository"], old["repo"], old["quant"], old["revision"], old["files"]) == (identity, repo, quant, revision, files) and old["state"] != "complete":
                if old["state"] in ("paused", "failed", "cancelled"):
                    old.update(desired="run", state="queued", error="", speed=0, updated=time.time())
                    write_json(p, old)
                    print("恢复已有任务：" + old["id"])
                else:
                    print("已有对应任务：" + old["id"])
                return old["id"]
        write_json(task_path(t["id"]), t)
    return t["id"]


def rpc(config, secret, method, params=()):
    request = Request("http://127.0.0.1:%s/jsonrpc" % config["port"],
                      data=json.dumps({"jsonrpc": "2.0", "id": "ttytools",
                                       "method": method, "params": ["token:" + secret, *params]}).encode(),
                      headers={"Content-Type": "application/json"})
    # Never send localhost RPC traffic through a configured HTTP proxy.
    with build_opener(ProxyHandler({})).open(request, timeout=4) as response:
        data = json.load(response)
    if "error" in data:
        raise RuntimeError("aria2 RPC 请求失败：" + method)
    return data["result"]


def aria_config(config, secret):
    return "\n".join([
        "enable-rpc=true", "rpc-listen-all=false", "rpc-allow-origin-all=false",
        "rpc-listen-port=" + str(config["port"]), "rpc-secret=" + secret,
        "max-concurrent-downloads=" + str(config["concurrent"]),
        "max-connection-per-server=" + str(config["connections"]),
        "split=" + str(config["connections"]), "min-split-size=16M",
        "max-overall-download-limit=" + str(config["limit"]),
        "continue=true", "max-tries=5", "retry-wait=5", "file-allocation=none",
        "auto-file-renaming=false", "allow-overwrite=false",
        "max-download-result=10000", "console-log-level=warn", "summary-interval=0",
        "check-certificate=true", "http-accept-gzip=false", "dir=.", "stop-with-process=" + str(os.getpid()),
    ]) + "\n"


def stop_process(process, config, secret):
    if process.poll() is None:
        try:
            rpc(config, secret, "aria2.shutdown")
        except (OSError, RuntimeError, ValueError):
            process.terminate()
        try:
            process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def ensure_child_dirs(root, parts, device):
    """Create only descendants of an opened external directory, never the mount path."""
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if os.fstat(fd).st_dev != device:
            raise DiskUnavailable("外置磁盘设备已变化")
        for part in parts:
            if part not in (".ttytools-downloads",):
                hf.component(part)
            try:
                os.mkdir(part, mode=0o755, dir_fd=fd)
            except FileExistsError:
                pass
            next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = next_fd
            if os.fstat(fd).st_dev != device:
                raise DiskUnavailable("目录不在外置磁盘上")
    finally:
        os.close(fd)


def regular_file_identity(path):
    """Cheap identity check for the final locked commit, without re-reading weights."""
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise RuntimeError("不是普通文件：" + str(path))
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def verified_file_identity(path, entry):
    before = regular_file_identity(path)
    if not hf.verify_file(path, entry) or regular_file_identity(path) != before:
        raise RuntimeError("文件校验失败或校验期间发生变化：" + str(path))
    return before


def directory_identity(path):
    if not path.exists() and not path.is_symlink():
        return None
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise RuntimeError("不是普通目录：" + str(path))
    return info.st_dev, info.st_ino


def stage_matches(stage, directories, names):
    """Inspect only the expected directories. Never recurse into an unknown entry."""
    expected = {stage / name for name in names} | set(directories)
    return {p for folder in (stage, *directories) for p in folder.iterdir()} == expected


def run_task(task):
    task_id = task["id"]
    kind = task.get("kind", "model")
    component = kind == "image_component"
    single = component and len(task["files"]) == 1
    snapshot = kind == "image" or component
    if not component:
        validate_download(kind, task["revision"], task["quant"], task["files"])
    root = mounted_repository(task["repository"])
    # Component tasks validate their pinned manifest in target(), including
    # the role directory and every remote/local path.
    dest = target(root, task)
    stage = staging(root, task)
    if dest.resolve() != dest or stage.resolve() != stage:
        raise RuntimeError("仓库目标或临时目录包含软链接")
    if dest.exists():
        update(task_id, state="verifying", speed=0)
        if component:
            from image_download_queue import check_existing
            complete = check_existing(root, task, hashes=True)
        else:
            complete = check_destination(dest, task["files"], kind)
        if complete:
            update(task_id, state="complete", done=task["total"], speed=0)
            return
    # Only create descendants after verifying the mounted volume.
    device = root.stat().st_dev
    ensure_child_dirs(root, (".ttytools-downloads", task_id), device)
    if stage.stat().st_dev != device:
        raise RuntimeError("临时目录不在外置磁盘")
    stage_id = directory_identity(stage)
    directories = {}
    if snapshot:
        parents = {p for f in task["files"] for p in Path(f["name"]).parents if p.parts}
        for parent in sorted(parents):
            ensure_child_dirs(stage, parent.parts, device)
            directories[stage / parent] = directory_identity(stage / parent)

    def check_components():
        if any(directory_identity(folder) != identity for folder, identity in directories.items()):
            raise RuntimeError("图片模型组件目录发生变化")

    def guard():
        try:
            current = mounted_repository(task["repository"], mount_if_needed=False)
            if current != root or directory_identity(stage) != stage_id:
                raise DiskUnavailable("下载期间外置磁盘或临时目录发生变化")
        except (OSError, RuntimeError, ValueError, KeyError) as exc:
            raise DiskUnavailable("下载期间外置磁盘不可访问") from exc
        check_components()

    config = settings()
    log(task, ("开始处理图片组件 " if component else "开始处理量化模型 ") + task["repo"] + "/" + task["quant"])
    update(task_id, state="verifying", speed=0)
    pending = []
    done = 0
    for file in task["files"]:
        check_components()
        if not snapshot and dest.is_dir() and hf.verify_file(dest / file["name"], file):
            done += file["size"]
            continue
        path = stage / file["name"]
        control = path.with_name(path.name + ".aria2")
        if path.is_symlink() or control.is_symlink():
            raise RuntimeError("下载文件或控制文件包含软链接")
        if not control.exists() and hf.verify_file(path, file):
            done += file["size"]
        else:
            if path.exists() and not control.exists():
                # A partial file without its control file is unsafe to resume.
                path.unlink()
            pending.append(file)
    secret = secrets.token_hex(32)
    conf = ROOT / "aria2.conf"
    process = None
    try:
        guard()
        remaining = sum(max(0, file["size"] - (
            (stage / file["name"]).stat().st_size if (stage / file["name"]).exists() else 0))
                        for file in pending)
        if shutil.disk_usage(stage).free < remaining:
            raise RuntimeError("外置仓库剩余空间不足")
        if pending:
            binary = shutil.which("aria2c")
            if not binary:
                raise RuntimeError("未安装 aria2c")
            update(task_id, state="starting", done=done, speed=0)
            with os.fdopen(os.open(conf, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
                f.write(aria_config(config, secret))
            # Working directory is the actual external staging directory, not the symlink or home.
            process = subprocess.Popen([binary, "--conf-path=" + str(conf)], cwd=stage,
                                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL)
            for _ in range(30):
                if process.poll() is not None:
                    raise RuntimeError("aria2 启动失败，请检查 RPC 端口是否被占用")
                try:
                    rpc(config, secret, "aria2.getVersion")
                    break
                except (OSError, RuntimeError, ValueError):
                    time.sleep(0.5)
            else:
                raise RuntimeError("aria2 RPC 启动超时")
            gids = {}
            auth = hf.token() if task["endpoint"] == hf.OFFICIAL else ""
            for file in pending:
                if stopping() or get_task(task_id)["desired"] != "run":
                    return
                guard()
                url = hf.resolve_url(task["endpoint"], task["repo"], task["revision"], file["remote"])
                relative = Path(file["name"])
                options = {"dir": str(relative.parent), "out": relative.name}
                if auth:
                    # Resolve authenticated redirects without forwarding the HF token to a CDN.
                    url, header = hf.authorized_url(url, auth)
                    if header:
                        options["header"] = [header]
                if file.get("sha256"):
                    options["checksum"] = "sha-256=" + file["sha256"]
                gids[rpc(config, secret, "aria2.addUri", [[url], options])] = file
            update(task_id, state="downloading", done=done, speed=0)
            while True:
                if stopping() or get_task(task_id)["desired"] != "run":
                    return
                guard()
                count, speed, complete = done, 0, True
                checking = False
                for gid, file in gids.items():
                    state = rpc(config, secret, "aria2.tellStatus", [gid, ["status", "completedLength", "downloadSpeed", "errorCode", "verifiedLength", "verifyIntegrityPending"]])
                    count += min(int(state.get("completedLength", 0)), file["size"])
                    speed += int(state.get("downloadSpeed", 0))
                    if state["status"] in ("error", "removed"):
                        raise RuntimeError("aria2 文件下载失败：" + file["name"] + "，错误码 " + str(state.get("errorCode", "?")))
                    complete &= state["status"] == "complete"
                    checking |= state["status"] != "complete" and ("verifiedLength" in state or state.get("verifyIntegrityPending") == "true")
                phase = "finalizing" if complete else ("aria_verifying" if checking and speed == 0 else "downloading")
                if not complete and count >= task["total"] and speed == 0 and not checking:
                    phase = "finalizing"
                update(task_id, state=phase, done=count, speed=speed)
                if complete:
                    break
                time.sleep(2)
    finally:
        if process:
            stop_process(process, config, secret)
        conf.unlink(missing_ok=True)
    if stopping() or get_task(task_id)["desired"] != "run":
        return
    update(task_id, state="verifying", speed=0)
    log(task, "文件下载完成，正在校验")
    guard()
    # Verify every participating file outside the global queue lock. A previous
    # interrupted merge may have promoted some files already.
    if snapshot and (dest.exists() or dest.is_symlink()):
        raise RuntimeError("下载期间图片模型目标已出现，拒绝合并；请重试")
    dest_identity = directory_identity(dest)
    existing, staged_files = {}, {}
    stage_files = []
    for file in task["files"]:
        if stopping() or get_task(task_id)["desired"] != "run":
            return
        guard()
        name = file["name"]
        staged, published = stage / name, dest / name
        if dest_identity is not None and (published.exists() or published.is_symlink()):
            existing[name] = verified_file_identity(published, file)
            if staged.exists() or staged.is_symlink():
                verified_file_identity(staged, file)
                staged.unlink()
        else:
            stage_files.append(file)
    if not stage_matches(stage, directories, (f["name"] for f in stage_files)):
        raise RuntimeError("下载文件清单不一致")
    for file in stage_files:
        if stopping() or get_task(task_id)["desired"] != "run":
            return
        guard()
        name = file["name"]
        staged_files[name] = verified_file_identity(stage / name, file)
    if component:
        from image_download_queue import check_staged
        check_staged(stage, task)
    elif kind == "image":
        issues = hf.check_image_folder(stage)
        if issues:
            raise RuntimeError("图片模型完整性检查失败：" + "；".join(issues))
    elif kind == "draft":
        # New tasks contain the entire checkpoint even when resuming into an
        # existing directory. Initial promotion checks the actual shard index.
        if dest_identity is None:
            from splash_dependencies import checkpoint_files
            checkpoint_files(stage)
    elif kind != "visual" and dest_identity is None and publish_module().check_model_folder(stage):
        raise RuntimeError("模型分片或 MLX 文件完整性检查失败")
    guard()
    update(task_id, state="importing", speed=0)
    with lock("queue"):
        latest = get_task(task_id)
        if latest["desired"] != "run" or stopping():
            return
        if dest.resolve() != dest or directory_identity(dest) != dest_identity:
            raise RuntimeError("正式目录发生变化，拒绝覆盖；请重试")
        ensure_child_dirs(root, dest.parent.relative_to(root).parts, device)
        guard()
        # Never hash large files under the global lock. Check identities and
        # exact directory membership again before the short commit operation.
        if not stage_matches(stage, directories, staged_files):
            raise RuntimeError("暂存文件清单发生变化")
        for name, identity in existing.items():
            if regular_file_identity(dest / name) != identity:
                raise RuntimeError("已入库文件发生变化：" + name)
        for name, identity in staged_files.items():
            output = dest if single else dest / name
            if regular_file_identity(stage / name) != identity or output.exists() or output.is_symlink():
                raise RuntimeError("暂存文件或目标发生变化：" + name)
        if single:
            # The other files in a shared role directory belong to separate tasks.
            from image_download_queue import publish_file
            publish_file(stage / task["name"], dest)
            stage.rmdir()
        elif dest_identity is None:
            # A new directory is promoted atomically on the same volume.
            os.rename(stage, dest)
        else:
            # Add only missing files; hard links fail if another file appeared.
            # Existing files are never truncated or replaced.
            for name in staged_files:
                src, dst = stage / name, dest / name
                os.link(src, dst, follow_symlinks=False)
                src.unlink()
            stage.rmdir()
        latest.update(state="complete", done=task["total"], speed=0, updated=time.time())
        write_json(task_path(task_id), latest)
    log(task, "图片组件已入库" if component else "模型已入库")


def stopping():
    return STOP or (ROOT / "worker.stop").exists()


def request_stop(signum, frame):
    global STOP
    STOP = True


def settle(task_id, outcome=None, error=""):
    with lock("queue"):
        t = get_task(task_id)
        if t["state"] == "complete":
            return
        if t["desired"] == "pause":
            t.update(state="paused", speed=0)
        elif t["desired"] == "cancel":
            t.update(state="cancelled", speed=0)
        elif outcome:
            t.update(state=outcome, error=error, speed=0)
        elif t["state"] in ACTIVE:
            t.update(state="queued", speed=0)
        else:
            return
        t["updated"] = time.time()
        write_json(task_path(task_id), t)


def claim(task_id):
    with lock("queue"):
        try:
            t = get_task(task_id)
        except FileNotFoundError:
            # The user may have deleted a queued task since the worker listed it.
            return None
        if t["desired"] != "run" or t["state"] not in ("queued", "waiting_disk"):
            return None
        t.update(state="starting", updated=time.time(), error="", speed=0)
        write_json(task_path(task_id), t)
        return t


def worker():
    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    with lock("worker", blocking=False):
        print(f"下载 Worker 已启动（PID {os.getpid()}）", flush=True)
        # Reconcile unfinished states after the previous worker has exited.
        for task in tasks():
            if task["state"] in ACTIVE:
                settle(task["id"])
        while not stopping():
            candidates = [t for t in tasks() if t["desired"] == "run" and
                          t["state"] in ("queued", "waiting_disk")]
            for candidate in candidates:
                if stopping():
                    break
                task = claim(candidate["id"])
                if task is None:
                    continue
                outcome, error = None, ""
                try:
                    try:
                        mounted_repository(task["repository"])
                    except (OSError, RuntimeError, ValueError, KeyError) as exc:
                        raise DiskUnavailable("外置磁盘未挂载或不可访问") from exc
                    if not stopping() and get_task(task["id"])["desired"] == "run":
                        run_task(task)
                except DiskUnavailable as exc:
                    outcome, error = "waiting_disk", str(exc)
                except Exception as exc:
                    message = str(exc) if isinstance(exc, (RuntimeError, ValueError)) else type(exc).__name__
                    if "https://" in message or "Bearer " in message:
                        message = "下载请求失败"
                    log(task, message)
                    outcome, error = "failed", message
                finally:
                    settle(task["id"], outcome, error)
            if not stopping():
                time.sleep(3)


def request(task_id, action):
    with lock("queue"):
        t = get_task(task_id)
        if t["state"] == "complete" or (t["state"] == "cancelled" and action != "run"):
            raise ValueError("任务已经结束")
        active = t["state"] in ACTIVE
        if action == "run":
            if t["state"] in ("pausing", "cancelling"):
                raise ValueError("任务正在停止，请稍后再继续")
            if active:
                return
            t.update(desired="run", state="queued", error="", speed=0)
        elif action in ("pause", "cancel"):
            state = ("pausing" if action == "pause" else "cancelling") if active else (
                "paused" if action == "pause" else "cancelled")
            t.update(desired=action, state=state, speed=0)
        else:
            raise ValueError("无效任务操作")
        t["updated"] = time.time()
        write_json(task_path(task_id), t)


def cleanup_task(task_id):
    """Remove only a stopped task's own hidden staging directory and record."""
    with lock("queue"):
        t = get_task(task_id)
        if t["state"] not in ("paused", "failed", "cancelled", "complete"):
            raise ValueError("请先停止任务，等待停止完成后再清理")
        root = mounted_repository(t["repository"], mount_if_needed=False)
        stage = staging(root, t)
        if stage.resolve() != stage or stage.parent.resolve() != stage.parent:
            raise ValueError("临时目录路径异常，拒绝清理")
        if stage.exists():
            if stage.stat().st_dev != root.stat().st_dev:
                raise ValueError("临时目录不在选定外置磁盘")
            shutil.rmtree(stage)
        task_path(task_id).unlink()


def delete_task(task_id, timeout=35):
    """Cancel one task, wait for its writer, then remove its staging and record."""
    # Set desired=cancel under the same lock as claim(); the worker can no
    # longer pick up a queued task after we request deletion.
    with lock("queue"):
        t = get_task(task_id)
        if t["state"] != "complete":
            active = t["state"] in ACTIVE
            t.update(desired="cancel", state="cancelling" if active else "cancelled",
                     speed=0, updated=time.time())
            write_json(task_path(task_id), t)
    if t["state"] in ACTIVE:
        deadline = time.monotonic() + timeout
        while True:
            current = get_task(task_id)
            if current["state"] not in ACTIVE:
                break
            if not worker_running():
                # A crashed worker left the manifest in a transitional state.
                settle(task_id)
                break
            if time.monotonic() >= deadline:
                raise RuntimeError("下载进程仍在停止，任务已标记取消；稍后再选删除")
            time.sleep(0.2)
    # Never delete the manifest if the external disk cannot be verified or
    # staging deletion fails: retrying deletion then remains possible.
    cleanup_task(task_id)


def check_batch_space(root, identity, repo, selected, revision=None):
    """Reserve space for unfinished tasks and newly selected quantizations."""
    existing = tasks()
    reserved = 0
    covered = set()
    def file_key(repo_name, quant, file):
        return (repo_name, quant, file["remote"], file["name"], file["size"],
                file.get("sha256", ""), file.get("git_blob", ""))
    for t in existing:
        if t["repository"] != identity or t["state"] == "complete":
            continue
        selected_files = selected.get(t["quant"], [])
        exact_resume = (t["repo"] == repo and (revision is None or t.get("revision") == revision)
                        and {file_key(repo, t["quant"], f) for f in t["files"]} ==
                        {file_key(repo, t["quant"], f) for f in selected_files})
        if t["state"] == "cancelled" and not exact_resume:
            continue
        reserved += max(0, t["total"] - t.get("done", 0))
        # An exact manifest resumes its own staging. Otherwise only a task
        # already scheduled to run can contribute files to a later task.
        # Paused/failed tasks with partial files cannot be assumed to finish.
        scheduled = (t["state"] in ({"queued", "waiting_disk"} | ACTIVE)
                     and t.get("desired", "run") == "run")
        if exact_resume or scheduled:
            covered.update(file_key(t["repo"], t["quant"], f) for f in t["files"])
    for quant, files in selected.items():
        dest = root / hf.repo_id(repo) / hf.component(quant)
        reserved += sum(f["size"] for f in files
                        if file_key(repo, quant, f) not in covered
                        and not verify_entry(dest, f, hashes=False))
    free = shutil.disk_usage(root).free
    if reserved > free:
        raise ValueError(f"外置盘空间不足：待下载约 {common.format_size(reserved)}，可用 {common.format_size(free)}")
    return reserved, free


def agent_path():
    return Path.home() / "Library/LaunchAgents" / (AGENT + ".plist")


def domain():
    return "user/" + str(os.getuid())


def launchctl(*args):
    return subprocess.run(["/bin/launchctl", *args], capture_output=True,
                          text=True, timeout=15, check=False)


def agent_domains():
    # LaunchAgents belong to the graphical login domain when it exists,
    # including when TTYTools is invoked through SSH after waking the Mac.
    return ("gui/" + str(os.getuid()), domain())


def registered_target():
    for name in agent_domains():
        target_name = name + "/" + AGENT
        if launchctl("print", target_name).returncode == 0:
            return target_name
    return None


def worker_running():
    global DETACHED_PROCESS
    if DETACHED_PROCESS is not None and DETACHED_PROCESS.poll() is not None:
        DETACHED_PROCESS = None
    try:
        with lock("worker", blocking=False):
            return False
    except BlockingIOError:
        return True


def wait_worker(running, timeout=10, process=None):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if worker_running() == running:
            return True
        if process is not None and process.poll() is not None:
            return False
        time.sleep(0.2)
    return worker_running() == running


def service_status():
    registered = registered_target()
    if worker_running():
        if (ROOT / "worker.stop").exists():
            return "正在停止（保存断点）"
        return "运行中（LaunchAgent）" if registered else "运行中（SSH 后台）"
    return "已注册，Worker 未运行" if registered else "未启动"


def service_log(message, level="INFO"):
    line = time.strftime("%Y-%m-%d %H:%M:%S") + f" {level} [MODEL_DOWNLOAD_SERVICE] " + message
    print(line, flush=True)
    with LOG.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def install_agent():
    plist = agent_path()
    plist.parent.mkdir(parents=True, exist_ok=True)
    # Rewrite an unloaded plist so an old install path or Python path cannot
    # silently break bootstrap after moving/updating the toolbox.
    payload = plistlib.dumps({
        "Label": AGENT, "ProgramArguments": [sys.executable, str(Path(__file__).resolve()), "--worker"],
        "RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": 10,
        "StandardOutPath": str(LOG), "StandardErrorPath": str(LOG),
        "EnvironmentVariables": {"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"},
        "WorkingDirectory": str(ROOT),
    })
    temp = plist.with_name("." + plist.name + "." + secrets.token_hex(6))
    try:
        with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
            f.write(payload)
        os.replace(temp, plist)
    finally:
        temp.unlink(missing_ok=True)
    return plist


def start_detached():
    global DETACHED_PROCESS
    # No root, no terminal and no user GUI launchd domain required. The
    # worker lock is shared with launchd so the queue cannot run twice.
    env = dict(os.environ)
    env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:" + env.get("PATH", "")
    with LOG.open("a", encoding="utf-8") as output:
        proc = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--worker"],
                                cwd=ROOT, stdin=subprocess.DEVNULL, stdout=output,
                                stderr=subprocess.STDOUT, start_new_session=True,
                                env=env)
    DETACHED_PROCESS = proc
    if not wait_worker(True, process=proc):
        raise RuntimeError(f"SSH 后台 Worker 未启动，请查看服务日志：{LOG}")
    service_log("下载服务已启动（SSH 后台模式；重启 Mac 后请重新启动服务）。")
    return proc


def service_start(*, prefer_launchagent=False):
    """Start automatically, or explicitly hand off an active SSH worker to launchd."""
    prepare()
    if not shutil.which("aria2c"):
        raise RuntimeError("未安装 aria2，请先安装")
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with lock("service"):
        stop_flag = ROOT / "worker.stop"
        registered = registered_target()
        if worker_running():
            if stop_flag.exists():
                raise RuntimeError("下载服务正在保存断点并停止，请稍后重试")
            if registered or not prefer_launchagent:
                print("下载服务已经运行（LaunchAgent）。" if registered
                      else "下载服务已经运行（SSH 后台）；可在服务菜单中切换到 LaunchAgent。")
                return

            # Do not interrupt a healthy SSH worker before a user or GUI
            # launchd domain is reachable. A sleeping Mac may not be ready yet.
            if not any(launchctl("print", name).returncode == 0 for name in agent_domains()):
                service_log("当前没有可用的 LaunchAgent 用户会话，保持 SSH 后台运行；唤醒或登录后可重试。", level="WARN")
                return

            # Explicit handoff only. Do not interrupt downloads just because
            # a task was added/resumed or the GUI becomes available.
            service_log("正在切换到 LaunchAgent，等待当前 SSH Worker 保存任务和断点。")
            stop_flag.touch(mode=0o600, exist_ok=True)
            if not wait_worker(False, timeout=30):
                raise RuntimeError("Worker 仍在保存断点，未启动第二个 Worker；停止完成后请重新选择 LaunchAgent 启动 / 切换")
            service_log("SSH Worker 已退出，任务与断点保留。")

        stop_flag.unlink(missing_ok=True)
        registered = registered_target()
        if registered:
            if wait_worker(True):
                print("下载服务已启动（LaunchAgent）。")
                return
            # Unload an unhealthy registration before falling back, otherwise
            # KeepAlive could repeatedly launch competing workers.
            result = launchctl("bootout", registered)
            if result.returncode and registered_target():
                raise RuntimeError("旧下载服务无法卸载：" + (result.stderr.strip() or str(result.returncode)))
            if not wait_worker(False, timeout=30):
                raise RuntimeError("旧下载 Worker 尚未退出，拒绝重复启动")

        try:
            plist = install_agent()
        except OSError as exc:
            # A failed plist write must not strand an interrupted queue, but
            # never restore SSH mode if launchd might own a worker already.
            if registered_target() or worker_running():
                raise RuntimeError("LaunchAgent 配置写入失败，下载服务仍注册或运行，拒绝重复启动") from exc
            agent_path().unlink(missing_ok=True)
            service_log(f"LaunchAgent 配置写入失败，恢复 SSH 后台模式：{exc}", level="WARN")
            start_detached()
            return
        failures = []
        for name in agent_domains():
            if name.startswith("gui/") and launchctl("print", name).returncode:
                continue
            target_name = name + "/" + AGENT
            try:
                result = launchctl("enable", target_name)
                if result.returncode == 0:
                    result = launchctl("bootstrap", name, str(plist))
                if result.returncode:
                    detail = result.stderr.strip() or result.stdout.strip() or "无详细错误"
                    failures.append(f"launchctl {name} 启动失败（{result.returncode}）：{detail}")
                accepted = result.returncode == 0
            except (OSError, subprocess.SubprocessError) as exc:
                # A timed-out bootstrap may still have registered the service.
                # Check launchd again before attempting any other worker.
                failures.append(f"launchctl {name} 请求失败：{type(exc).__name__}: {exc}")
                accepted = False
            registered = registered_target()
            if accepted or registered:
                if wait_worker(True):
                    registered = registered_target()
                    if not registered:
                        raise RuntimeError("Worker 已运行，但无法确认 LaunchAgent 注册状态，拒绝重复启动")
                    service_log(f"下载服务已启动（LaunchAgent；{registered.rsplit('/', 1)[0]}）。")
                    return
                failures.append(f"launchctl {name} 未能启动 Worker")
                if registered:
                    unloaded = launchctl("bootout", registered)
                    if unloaded.returncode and registered_target():
                        raise RuntimeError("下载服务已注册但未运行，无法安全切换后台模式：" +
                                           (unloaded.stderr.strip() or str(unloaded.returncode)))
                    if not wait_worker(False, timeout=30):
                        raise RuntimeError("旧下载 Worker 尚未退出，拒绝重复启动")
        if registered_target() or worker_running():
            raise RuntimeError("下载服务仍处于注册或运行状态，拒绝重复启动")
        # A leftover RunAtLoad/KeepAlive plist could race the detached worker
        # at the next GUI login. Recreate it on the next explicit attempt.
        plist.unlink(missing_ok=True)
        detail = "；".join(failures) or "没有可用服务域"
        service_log("LaunchAgent 不可用，恢复当前用户 SSH 后台模式：" + detail, level="WARN")
        start_detached()


def service_stop():
    with lock("service"):
        registered = registered_target()
        if registered:
            result = launchctl("bootout", registered)
            if result.returncode and registered_target():
                raise RuntimeError("停止下载服务失败：" + (result.stderr.strip() or str(result.returncode)))
        agent_path().unlink(missing_ok=True)
        # Cooperative stop avoids signalling a stale/reused PID. run_task
        # checks this flag and closes aria2 before releasing its worker lock.
        if worker_running():
            (ROOT / "worker.stop").touch(mode=0o600, exist_ok=True)
        if not wait_worker(False, timeout=30):
            print("已请求停止，正在保存断点，请稍后刷新服务状态。")
            return False
        (ROOT / "worker.stop").unlink(missing_ok=True)
        print("下载服务已停止；任务与断点保留。")
        return True


def service_reload():
    registered = registered_target()
    if registered:
        result = launchctl("kill", "SIGTERM", registered)
        if result.returncode:
            raise RuntimeError("下载服务重新加载失败：" + (result.stderr.strip() or str(result.returncode)))
        print("已请求下载服务保存断点并重新加载。")
    elif worker_running():
        if service_stop():
            service_start()
        else:
            raise RuntimeError("下载服务仍在停止，请稍后从下载服务菜单重新启动")


if __name__ == "__main__":
    if sys.argv[1:] == ["--worker"]:
        worker()
    elif sys.argv[1:] == ["--service-reload"]:
        try:
            service_reload()
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            print("下载服务重新加载失败：" + str(exc), file=sys.stderr)
            raise SystemExit(1)
