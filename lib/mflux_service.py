"""Local TTYTools adapter for the MFLUX CLI. Only the child process loads MLX."""
from __future__ import annotations

from collections import deque
import fcntl
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time

import image_engine
import mflux_dsh
from mflux_models import list_models
from model_repository import CONFIG_DIR

HOST, PORT = "127.0.0.1", 8001
TOKEN_FILE = CONFIG_DIR / "mflux" / "token"
LOG_FILE = Path.home() / "Library/Logs/TTYTools/mflux.log"
OUTPUT_DIR = Path.home() / "AI/outputs/mflux"
RUNTIME = Path.home() / ".local/share/ttytools/mflux"
MAX_WAITING = 8
STEPS = {"flux2-klein-4b": 4, "flux2-klein-9b": 4, "flux3-image-klein": 16,
         "qwen-image-2.1": 40, "qwen-image-2.1-turbo": 8}


def log(message):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), message, flush=True)


def executable(name):
    # uv tool install defaults to ~/.local/bin, often absent in SSH sessions.
    path = os.pathsep.join([str(RUNTIME / "bin"), os.environ.get("PATH", os.defpath),
                            str(Path.home() / ".local/bin")])
    command = shutil.which(name, path=path)
    if not command:
        raise RuntimeError(f"找不到 {name}，请先安装或升级 MFLUX。")
    return os.path.abspath(command)


def validate_reference(name):
    if not isinstance(name, str) or not Path(name).is_absolute():
        raise ValueError("请输入 Mac 上参考图文件的绝对路径。")
    path = Path(name)
    if not path.is_file():
        if path.is_dir():
            raise ValueError("输入的是文件夹，请指定其中的一张图片，路径要包含文件名。")
        raise ValueError("找不到参考图文件，请检查路径和文件名。")
    if path.suffix.lower() not in (".jpg", ".jpeg", ".png", ".webp"):
        raise ValueError("参考图仅支持 JPG、JPEG、PNG、WebP。")


def validate_job(data):
    if not isinstance(data, dict) or set(data) - {"model", "prompt", "images", "width", "height", "seed"}:
        raise ValueError("仅支持 model、prompt、images、width、height 和 seed。")
    if not isinstance(data.get("model"), str):
        raise ValueError("请指定 model。")
    matches = list_models(data["model"])
    if not matches:
        raise ValueError("找不到这个完整的 MFLUX 模型，请检查仓库或外置盘。")
    model = matches[0]
    prompt = data.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip() or "\0" in prompt:
        raise ValueError("请输入有效的提示词。")
    prompt.encode("utf-8")
    images = data.get("images", [])
    limit = 4 if model["base"].startswith("flux2-") else 10
    if not isinstance(images, list) or len(images) > limit:
        raise ValueError(f"images 应为路径列表，当前模型最多使用 {limit} 张参考图。")
    for name in images:
        validate_reference(name)
    width, height = data.get("width", 768), data.get("height", 1024)
    if any(type(n) is not int or n % 32 or not 256 <= n <= 2048 for n in (width, height)):
        raise ValueError("宽高须为 256–2048 之间的 32 的倍数。")
    seed = data.get("seed", secrets.randbits(32))
    if type(seed) is not int or not 0 <= seed < 2**32:
        raise ValueError("种子应为 0–4294967295 的整数。")
    command = model["command"] + ("-edit" if images else "")
    args = [executable(command), "--model", model["path"], "--base-model", model["base"],
            "--prompt", "-", "--width", str(width), "--height", str(height),
            "--seed", str(seed), "--steps", str(STEPS[model["base"]]), "--low-ram"]
    if images:
        args.extend(["--image-paths", *images])
    return args, seed


class JobQueue:
    """The HTTP event loop alone mutates the queue and reaps each CLI before starting the next."""

    def __init__(self):
        self.waiting = deque()
        self.recent = deque(maxlen=12)
        self.process = None
        self.active = None
        self.slot = None
        self.demand = None

    def release_slot(self):
        for handle in (self.demand, self.slot):
            if handle is not None:
                handle.close()
        self.slot = self.demand = None

    def submit(self, data):
        if len(self.waiting) >= MAX_WAITING:
            raise OverflowError("队列已满，请稍后再试。")
        _, seed = validate_job(data)
        job_id = secrets.token_hex(12)
        job = {"id": job_id, "model": data["model"], "state": "queued", "seed": seed,
               "output": str(OUTPUT_DIR / (job_id + ".png"))}
        self.waiting.append((job, dict(data, seed=seed)))
        log(f"{job_id} 入队 {job['model']}")
        return job

    def status(self):
        jobs = [self.active] if self.active else []
        jobs.extend(job for job, _ in self.waiting)
        return {"pid": os.getpid(), "jobs": jobs + list(self.recent),
                "waiting_for": "ComfyUI" if self.demand is not None else None}

    def finish(self, error=None):
        self.active["state"] = "failed" if error else "done"
        if error:
            self.active["error"] = error
        log(f"{self.active['id']} {error or self.active['output']}")
        self.recent.appendleft(self.active)
        self.process = self.active = None

    def tick(self):
        if self.process is not None:
            code = self.process.poll()
            if code is None:
                return
            output = Path(self.active["output"])
            error = f"MFLUX 退出码 {code}，请查看日志。" if code else None
            try:
                if not error and (not output.is_file() or not output.stat().st_size):
                    error = "任务结束但没有生成图片，请查看日志。"
            except OSError as exc:
                error = str(exc)
            self.finish(error)
        if not self.waiting:
            self.release_slot()
            return
        # Keep the slot across a batch. While blocked, continue serving /status and
        # /stop. The ComfyUI supervisor sees demand and drains before handing over.
        if self.slot is None:
            self.slot = image_engine.try_lock(image_engine.SLOT)
            if self.slot is None:
                if self.demand is None:
                    self.demand = image_engine.try_lock(image_engine.MFLUX_WAITING)
                    log("等待 ComfyUI 完成任务并退出。")
                return
            if self.demand is not None:
                self.demand.close()
                self.demand = None
        self.active, data = self.waiting.popleft()
        try:
            # An external disk or a reference file may have disappeared while waiting.
            args, _ = validate_job(data)
            OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
            args += ["--output", self.active["output"]]
            # Do not put prompts into argv. A file also avoids blocking on a full stdin pipe.
            with tempfile.TemporaryFile() as stream:
                stream.write(data["prompt"].encode("utf-8"))
                stream.seek(0)
                self.process = subprocess.Popen(args, stdin=stream, cwd=OUTPUT_DIR,
                                                pass_fds=(self.slot.fileno(),),
                                                env=dict(os.environ, PYTHONUTF8="1", HF_HUB_OFFLINE="1"))
        except (OSError, ValueError, RuntimeError) as exc:
            if self.process is not None:
                raise  # Let the service reap the child before relinquishing the lock.
            self.finish(str(exc))
            return
        self.active["state"] = "running"
        log(f"{self.active['id']} 开始推理 PID {self.process.pid}")

    def stop(self):
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        self.waiting.clear()
        self.release_slot()


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(3)
        super().setup()

    def log_message(self, *_):
        pass  # Never log request headers, paths or prompts.

    def reply(self, status, data):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def dispatch(self):
        auth = self.headers.get("Authorization", "").encode("latin1")
        if not secrets.compare_digest(auth, b"Bearer " + self.server.token):
            return self.reply(401, {"error": "需要 MFLUX 服务令牌。"})
        if self.command == "GET" and self.path == "/status":
            return self.reply(200, {**self.server.jobs.status(), **self.server.dsh.status()})
        if self.command == "GET" and self.path == "/dsh":
            return self.reply(200, self.server.dsh.info())
        if self.command == "GET" and self.path == "/models":
            return self.reply(200, {"models": list_models()})
        if self.command == "POST" and self.path == "/stop":
            self.server.stopping = True
            return self.reply(200, {"stopping": True})
        if self.command == "POST" and self.path in ("/jobs", "/dsh"):
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 65536 or "Transfer-Encoding" in self.headers:
                return self.reply(413, {"error": "请提交不超过 64 KiB 的 JSON。"})
            data = json.loads(self.rfile.read(length).decode("utf-8"))
            if self.path == "/dsh":
                return self.reply(200, self.server.dsh.configure(data))
            return self.reply(202, self.server.jobs.submit(data))
        self.reply(404, {"error": "未知接口。"})

    def do_GET(self):
        try:
            self.dispatch()
        except (ValueError, RecursionError) as exc:
            self.reply(400, {"error": str(exc)})
        except OverflowError as exc:
            self.reply(429, {"error": str(exc)})
        except (RuntimeError, OSError) as exc:
            self.reply(503, {"error": str(exc)})

    do_POST = do_GET


def serve(port=PORT):
    # Bind before touching state. A conflicting listener is never signalled or replaced.
    with HTTPServer((HOST, port), Handler) as server:
        TOKEN_FILE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as token, image_engine.exclusive(image_engine.MFLUX_CAPABLE):
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.fchmod(fd, 0o600)
            server.token = secrets.token_hex(32).encode("ascii")
            token.truncate(0)
            token.write(server.token)
            token.flush()
            server.jobs = JobQueue()
            server.dsh = mflux_dsh.Bridge(server.server_port)
            server.stopping = False
            server.timeout = 0.2

            def stop(*_):
                server.stopping = True

            signal.signal(signal.SIGTERM, stop)
            signal.signal(signal.SIGINT, stop)
            log(f"MFLUX 本地服务已启动 http://{HOST}:{port} PID {os.getpid()}")
            try:
                while not server.stopping:
                    server.handle_request()
                    if not server.stopping:
                        server.dsh.tick(server.jobs)
                        server.jobs.tick()
            finally:
                server.dsh.close()
                server.jobs.stop()
                TOKEN_FILE.unlink(missing_ok=True)
                log("MFLUX 本地服务已停止。")


if __name__ == "__main__":
    os.umask(0o077)
    try:
        serve()
    except OSError as exc:
        log(f"启动或运行失败：{exc}")
        sys.exit(1)
