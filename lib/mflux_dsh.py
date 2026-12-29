"""Opt-in DSH image provider. The private MFLUX control API stays on loopback."""
from __future__ import annotations

from concurrent.futures import Future, TimeoutError
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import IPv4Address, IPv4Network
import json
import os
from pathlib import Path
import queue
import re
import secrets
import shutil
import stat
import threading
import time

import mflux_chat as chat
from mflux_models import list_models
from model_download_queue import write_json
from model_repository import CONFIG_DIR


CONFIG = CONFIG_DIR / "mflux" / "dsh.json"
PRIVATE = tuple(map(IPv4Network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))
LINK_TTL = 3600


def validate_host(host):
    try:
        ip = IPv4Address(host) if isinstance(host, str) else None
    except ValueError:
        ip = None
    if ip is None or str(ip) != host or not any(ip in network for network in PRIVATE):
        raise ValueError("请输入 Mac 的局域网 IPv4 地址（10.x、172.16–31.x 或 192.168.x）。")


def validate_key(key):
    if not isinstance(key, str) or not re.fullmatch(r"[!-~]{1,512}", key) or key == "-":
        raise ValueError("API Key 需为 1–512 个可见 ASCII 字符，不能含空格或用 - 关闭认证。")


def verifier(key, salt):
    return hashlib.pbkdf2_hmac("sha256", key, bytes.fromhex(salt), 600_000).hex()


class Provider(ThreadingHTTPServer):
    """Bind one LAN interface. A bearer key authorizes clients regardless of their IP."""

    def __init__(self, settings, port):
        self.settings = settings
        self.pending = queue.Queue(maxsize=8)
        self.links = {}
        self.slots = threading.BoundedSemaphore(12)
        self.closed = threading.Event()
        super().__init__((settings["host"], port), Handler)

    def process_request(self, request, address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.slots.release()

    def call(self, settings, operation, data=None):
        # Only the MFLUX event loop may mutate its job queue or issue result links.
        result = Future()
        self.pending.put_nowait((settings, operation, data, result))
        try:
            return result.result(timeout=10)
        except TimeoutError:
            if result.cancel():
                raise RuntimeError("等待 MFLUX 服务超时。")
            # A draw already in progress must return its ticket, not invite a retry.
            return result.result()

    def tick(self, jobs):
        for _ in range(self.pending.maxsize):
            try:
                settings, operation, data, result = self.pending.get_nowait()
            except queue.Empty:
                break
            if not result.set_running_or_notify_cancel():
                continue
            if settings is not self.settings:
                result.set_exception(RuntimeError("DSH 密钥已更换。"))
                continue
            try:
                result.set_result(self.execute(jobs, operation, data))
            except Exception as exc:
                result.set_exception(exc)

    def execute(self, jobs, operation, data):
        if operation == "models":
            return [{"id": m["id"], "name": m["label"], "object": "model",
                     "owned_by": "mflux-community", "created": 0} for m in list_models()]
        now = time.monotonic()
        while self.links and next(iter(self.links.values()))[0] <= now:
            del self.links[next(iter(self.links))]
        if operation == "draw":
            job = jobs.submit(data)
            ticket = secrets.token_urlsafe(32)
            self.links[ticket] = (now + LINK_TTL, job)
            host, port = self.server_address
            return f"http://{host}:{port}/results/{ticket}"
        if operation == "result" and data in self.links:
            job = self.links[data][1]
            return job["state"], Path(job["output"])
        return None


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(8)
        super().setup()

    def log_message(self, *_):
        pass  # Do not log prompts, credentials or single-image tickets.

    def headers_for(self, code, mime, size):
        self.send_response(code)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")
        self.end_headers()

    def send_bytes(self, code, mime, body):
        self.headers_for(code, mime, len(body))
        self.wfile.write(body)

    def reply(self, code, data):
        if code >= 400:
            data = {"error": {"message": data, "type": "invalid_request_error" if code < 500 else "server_error"}}
        self.send_bytes(code, "application/json; charset=utf-8", json.dumps(data, ensure_ascii=False).encode())

    def result(self, ticket):
        item = self.server.call(self.settings, "result", ticket)
        if item is None:
            return self.reply(404, "链接无效或已过期，请在 Mac 的 MFLUX 任务结果中查看。")
        state, path = item
        if state in ("running", "queued"):
            status = "正在生成图片" if state == "running" else "任务排队中"
            page = ('<!doctype html><meta charset="utf-8"><meta http-equiv="refresh" content="3">'
                    f'<title>MFLUX · {status}</title><h2>{status}</h2><p>完成后将自动显示图片。</p>')
            return self.send_bytes(200, "text/html; charset=utf-8", page.encode())
        if state != "done":
            return self.reply(500, "生成失败，请在 Mac 的 MFLUX 服务管理中查看日志。")
        # The output path is assigned by JobQueue. Never resolve a client-supplied path.
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            return self.reply(404, "图片已不可用。")
        with os.fdopen(fd, "rb") as image:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or image.read(8) != b"\x89PNG\r\n\x1a\n":
                return self.reply(404, "图片已不可用。")
            image.seek(0)
            self.headers_for(200, "image/png", info.st_size)
            shutil.copyfileobj(image, self.wfile)

    def complete(self):
        length = int(self.headers.get("Content-Length", "0"))
        if ("Transfer-Encoding" in self.headers or len(self.headers.get_all("Content-Length", [])) != 1
                or not 0 < length <= 4 * 1024**2):
            return self.reply(413, "请提交不超过 4 MiB 的 JSON 请求。")
        raw = self.rfile.read(length)
        if len(raw) != length:
            return self.reply(400, "请求不完整。")
        model, stream, prompt = chat.parse_request(json.loads(raw.decode("utf-8")))
        if prompt is None:
            text = "这是 MFLUX 文生图入口。请发送「画图：海边日落」这样的指令。"
        else:
            link = self.server.call(self.settings, "draw", {"model": model, "prompt": prompt})
            text = f"已提交文生图任务。[查看进度和图片]({link})（链接有效期 1 小时，请勿转发）。"
        ident = "chatcmpl-" + secrets.token_hex(12)
        if not stream:
            return self.reply(200, chat.completion(model, ident, text))
        wire = (chat.chunk(model, ident, role=True) + chat.chunk(model, ident, text=text)
                + chat.chunk(model, ident, stop=True))
        self.send_bytes(200, "text/event-stream; charset=utf-8", wire)

    def dispatch(self):
        self.settings = self.server.settings
        route = self.path.partition("?")[0]
        ticket = re.fullmatch(r"/results/([A-Za-z0-9_-]{43})", route)
        if self.server.closed.is_set():
            return self.reply(503, "DSH 接入已关闭。")
        if self.command == "GET" and ticket:
            return self.result(ticket[1])
        auth = self.headers.get_all("Authorization", [])
        bearer = re.fullmatch(r"(?i:Bearer) ([!-~]{1,512})", auth[0]) if len(auth) == 1 else None
        if not bearer or not secrets.compare_digest(
                verifier(bearer[1].encode("ascii"), self.settings["salt"]), self.settings["verifier"]):
            return self.reply(401, "请填写与 Mac 上 DSH 接入设置一致的 API Key。")
        if self.command == "GET" and route in ("/models", "/v1/models"):
            return self.reply(200, {"object": "list", "data": self.server.call(self.settings, "models")})
        if self.command == "POST" and route in ("/chat/completions", "/v1/chat/completions"):
            return self.complete()
        self.reply(404, "此地址仅提供 DSH 模型列表和文生图。")

    def do_GET(self):
        try:
            self.dispatch()
        except (ConnectionError, TimeoutError):
            self.close_connection = True
        except (json.JSONDecodeError, UnicodeError, RecursionError):
            self.reply(400, "无效的 JSON 或 UTF-8 文本。")
        except ValueError as exc:
            self.reply(400, str(exc))
        except (queue.Full, OverflowError):
            self.reply(429, "队列已满，请稍后再试。")
        except (RuntimeError, OSError):
            self.reply(503, "MFLUX 暂不可用，请在 Mac 上检查服务状态。")

    do_POST = do_GET


class Bridge:
    """The loopback service owns the listener and all changes to its settings."""

    def __init__(self, port):
        self.port = port
        self.provider = None
        self.error = None
        try:
            if CONFIG.exists():
                if CONFIG.is_symlink() or not CONFIG.is_file() or CONFIG.stat().st_mode & 0o077:
                    raise ValueError("私有配置文件权限异常")
                self.open(json.loads(CONFIG.read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError, RuntimeError, RecursionError):
            self.error = "DSH 接入未恢复，请检查局域网地址或端口，在选项 8 重新启用。"

    def open(self, settings):
        if (not isinstance(settings, dict) or set(settings) != {"host", "salt", "verifier"}
                or not re.fullmatch(r"[0-9a-f]{32}", settings["salt"])
                or not re.fullmatch(r"[0-9a-f]{64}", settings["verifier"])):
            raise ValueError("DSH 配置无效。")
        validate_host(settings["host"])
        provider = Provider(settings, self.port)
        try:
            threading.Thread(target=provider.serve_forever, args=(0.1,), daemon=True).start()
        except BaseException:
            provider.server_close()
            raise
        self.provider = provider
        self.error = None

    def info(self):
        return {"host": self.provider.settings["host"]} if self.provider else {}

    def status(self):
        return {"dsh": self.info() or None, "dsh_error": self.error}

    def configure(self, data):
        if data == {"enabled": False}:
            self.close()
            CONFIG.unlink(missing_ok=True)
            self.error = None
            return {}
        if not isinstance(data, dict) or set(data) != {"host", "key"}:
            raise ValueError("请提供 Mac 的局域网地址和 API Key。")
        validate_host(data["host"])
        validate_key(data["key"])
        salt = secrets.token_hex(16)
        settings = {"host": data["host"], "salt": salt, "verifier": verifier(data["key"].encode("ascii"), salt)}
        if self.provider:
            if self.info()["host"] != settings["host"]:
                raise ValueError("请先关闭 DSH 接入再更换 Mac 监听地址。")
            write_json(CONFIG, settings)
            self.provider.settings = settings
            self.provider.links.clear()
            return self.info()
        self.open(settings)
        try:
            write_json(CONFIG, settings)
        except OSError:
            self.close()
            raise
        return self.info()

    def tick(self, jobs):
        if self.provider:
            self.provider.tick(jobs)

    def close(self):
        if self.provider:
            self.provider.closed.set()
            self.provider.shutdown()
            self.provider.server_close()
            self.provider = None
