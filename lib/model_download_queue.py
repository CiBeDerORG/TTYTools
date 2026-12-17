"""Durable aria2 model download queue and launchd worker."""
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
ACTIVE = {"starting", "downloading", "verifying", "pausing", "cancelling"}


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


def task_path(task_id):
    if not re.fullmatch(r"[0-9a-f]{24}", task_id):
        raise ValueError("无效任务 ID")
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
    author, model = hf.repo_id(task["repo"]).split("/")
    return root / author / model / hf.component(task["quant"])


def staging(root, task):
    return root / ".ttytools-downloads" / task["id"]


def verify_directory(folder, files, hashes=True):
    if folder.resolve() != folder or not folder.is_dir():
        return False
    return all(hf.verify_file(folder / hf.component(f["name"]), f, hashes) for f in files)


def enqueue(repo, revision, quant, files, base):
    identity = repository_identity()
    root = mounted_repository(identity)
    t = {"id": secrets.token_hex(12), "repo": hf.repo_id(repo), "revision": revision,
         "quant": hf.component(quant), "files": files, "endpoint": hf.endpoint(base),
         "repository": identity, "created": time.time(), "updated": time.time(),
         "state": "queued", "desired": "run", "done": 0, "speed": 0,
         "total": sum(f["size"] for f in files)}
    dest = target(root, t)
    if dest.resolve() != dest:
        raise ValueError("目标路径存在符号链接")
    if dest.exists():
        if verify_directory(dest, files, hashes=False):
            print("目标目录已存在且文件大小匹配，不重复下载；可通过仓库完整性检查进一步核验。")
            return None
        raise ValueError("目标目录已存在但不匹配，拒绝覆盖")
    with lock("queue"):
        for p in (ROOT / "tasks").glob("*.json"):
            old = read_json(p)
            if (old["repository"], old["repo"], old["quant"]) == (identity, repo, quant) and old["state"] != "complete":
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


def run_task(task):
    task_id = task["id"]
    root = mounted_repository(task["repository"])
    dest = target(root, task)
    stage = staging(root, task)
    if dest.resolve() != dest or stage.resolve() != stage:
        raise RuntimeError("仓库目标或临时目录包含软链接")
    if dest.exists():
        if verify_directory(dest, task["files"]):
            update(task_id, state="complete", done=task["total"], speed=0)
            return
        raise RuntimeError("正式模型目录已经存在，拒绝覆盖")
    # Only create descendants after verifying the mounted volume.
    device = root.stat().st_dev
    ensure_child_dirs(root, (".ttytools-downloads", task_id), device)
    if stage.stat().st_dev != device:
        raise RuntimeError("临时目录不在外置磁盘")
    stage_stat = stage.stat()
    def guard():
        try:
            current = mounted_repository(task["repository"], mount_if_needed=False)
            st = stage.stat()
            if current != root or (st.st_dev, st.st_ino) != (stage_stat.st_dev, stage_stat.st_ino):
                raise DiskUnavailable("下载期间外置磁盘或临时目录发生变化")
        except (OSError, RuntimeError, ValueError, KeyError) as exc:
            raise DiskUnavailable("下载期间外置磁盘不可访问") from exc
    config = settings()
    log(task, "开始处理量化模型 " + task["repo"] + "/" + task["quant"])
    secret = secrets.token_hex(32)
    conf = ROOT / "aria2.conf"
    with os.fdopen(os.open(conf, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write(aria_config(config, secret))
    binary = shutil.which("aria2c")
    if not binary:
        raise RuntimeError("未安装 aria2c")
    pending = []
    done = 0
    for file in task["files"]:
        path = stage / hf.component(file["name"])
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
    process = None
    try:
        guard()
        remaining = sum(max(0, file["size"] - (
            (stage / file["name"]).stat().st_size if (stage / file["name"]).exists() else 0))
                        for file in pending)
        if shutil.disk_usage(stage).free < remaining:
            raise RuntimeError("外置仓库剩余空间不足")
        if pending:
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
                if STOP or get_task(task_id)["desired"] != "run":
                    return
                guard()
                url = hf.resolve_url(task["endpoint"], task["repo"], task["revision"], file["remote"])
                options = {"dir": ".", "out": file["name"]}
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
                if STOP or get_task(task_id)["desired"] != "run":
                    return
                guard()
                count, speed, complete = done, 0, True
                for gid, file in gids.items():
                    state = rpc(config, secret, "aria2.tellStatus", [gid, ["status", "completedLength", "downloadSpeed", "errorCode"]])
                    count += min(int(state.get("completedLength", 0)), file["size"])
                    speed += int(state.get("downloadSpeed", 0))
                    if state["status"] in ("error", "removed"):
                        raise RuntimeError("aria2 文件下载失败：" + file["name"] + "，错误码 " + str(state.get("errorCode", "?")))
                    complete &= state["status"] == "complete"
                update(task_id, state="downloading", done=count, speed=speed)
                if complete:
                    break
                time.sleep(2)
    finally:
        if process:
            stop_process(process, config, secret)
        conf.unlink(missing_ok=True)
    if STOP or get_task(task_id)["desired"] != "run":
        return
    update(task_id, state="verifying", speed=0)
    log(task, "文件下载完成，正在校验")
    guard()
    if ({p.name for p in stage.iterdir()} != {f["name"] for f in task["files"]}
            or not verify_directory(stage, task["files"])):
        raise RuntimeError("下载文件大小或哈希校验失败")
    if publish_module().check_model_folder(stage):
        raise RuntimeError("模型分片或 MLX 文件完整性检查失败")
    guard()
    with lock("queue"):
        latest = get_task(task_id)
        if latest["desired"] != "run" or STOP:
            return
        if dest.exists() or dest.resolve() != dest:
            raise RuntimeError("正式目录已存在或路径异常，拒绝覆盖")
        ensure_child_dirs(root, dest.parent.relative_to(root).parts, device)
        guard()
        # Same volume: atomic promotion makes the model visible to publishing only after verification.
        os.rename(stage, dest)
        latest.update(state="complete", done=task["total"], speed=0, updated=time.time())
        write_json(task_path(task_id), latest)
    log(task, "模型已入库")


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
        t = get_task(task_id)
        if t["desired"] != "run" or t["state"] not in ("queued", "waiting_disk"):
            return None
        t.update(state="starting", updated=time.time(), error="", speed=0)
        write_json(task_path(task_id), t)
        return t


def worker():
    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    with lock("worker", blocking=False):
        # Reconcile unfinished states after the previous worker has exited.
        for task in tasks():
            if task["state"] in ACTIVE:
                settle(task["id"])
        while not STOP:
            candidates = [t for t in tasks() if t["desired"] == "run" and
                          t["state"] in ("queued", "waiting_disk")]
            for candidate in candidates:
                if STOP:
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
                    if not STOP and get_task(task["id"])["desired"] == "run":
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
            if not STOP:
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
        if t["state"] != "complete":
            root = mounted_repository(t["repository"], mount_if_needed=False)
            stage = staging(root, t)
            if stage.resolve() != stage or stage.parent.resolve() != stage.parent:
                raise ValueError("临时目录路径异常，拒绝清理")
            if stage.exists():
                if stage.stat().st_dev != root.stat().st_dev:
                    raise ValueError("临时目录不在选定外置磁盘")
                shutil.rmtree(stage)
        task_path(task_id).unlink()


def check_batch_space(root, identity, repo, selected):
    """Reserve space for unfinished tasks and newly selected quantizations."""
    existing = tasks()
    reserved = 0
    keys = set()
    for t in existing:
        if t["repository"] != identity or t["state"] == "complete" or (t["state"] == "cancelled" and (t["repo"] != repo or t["quant"] not in selected)):
            continue
        keys.add((t["repo"], t["quant"]))
        reserved += max(0, t["total"] - t.get("done", 0))
    for quant, files in selected.items():
        if (repo, quant) in keys:
            continue
        if verify_directory(root / repo / quant, files, hashes=False):
            continue
        reserved += sum(f["size"] for f in files)
    free = shutil.disk_usage(root).free
    if reserved > free:
        raise ValueError(f"外置盘空间不足：待下载约 {common.format_size(reserved)}，可用 {common.format_size(free)}")
    return reserved, free


def agent_path():
    return Path.home() / "Library/LaunchAgents" / (AGENT + ".plist")


def domain():
    return "user/" + str(os.getuid())


def launchctl(*args, check=True):
    return subprocess.run(["/bin/launchctl", *args], check=check)


def service_start():
    prepare()
    if not shutil.which("aria2c"):
        raise RuntimeError("未安装 aria2，请先安装")
    LOG.parent.mkdir(parents=True, exist_ok=True)
    plist = agent_path()
    plist.parent.mkdir(parents=True, exist_ok=True)
    if not plist.exists():
        plist.write_bytes(plistlib.dumps({
            "Label": AGENT, "ProgramArguments": [sys.executable, str(Path(__file__).resolve()), "--worker"],
            "RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": 10,
            "StandardOutPath": str(LOG), "StandardErrorPath": str(LOG),
            "EnvironmentVariables": {"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"},
            "WorkingDirectory": str(ROOT),
        }))
        plist.chmod(0o600)
    # user domain does not require a GUI session; available while the user domain exists.
    target_name = domain() + "/" + AGENT
    if subprocess.run(["/bin/launchctl", "print", target_name], stdout=subprocess.DEVNULL,
                      stderr=subprocess.DEVNULL).returncode:
        launchctl("enable", target_name)
        launchctl("bootstrap", domain(), str(plist))
    print("下载服务已启动。")


def service_stop():
    target_name = domain() + "/" + AGENT
    if subprocess.run(["/bin/launchctl", "print", target_name], stdout=subprocess.DEVNULL,
                      stderr=subprocess.DEVNULL).returncode == 0:
        launchctl("bootout", target_name)
    agent_path().unlink(missing_ok=True)
    print("下载服务已停止；任务与断点保留。")


if __name__ == "__main__" and sys.argv[1:] == ["--worker"]:
    worker()
