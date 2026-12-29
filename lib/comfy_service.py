"""Detached supervisor for the native ComfyUI server on macOS."""
from __future__ import annotations

import json
import os
from pathlib import Path
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import time

import comfy_runtime
import comfy_workflow
import image_engine
from model_repository import CONFIG_DIR

HOST, PORT = "127.0.0.1", 8188  # Local probes stay on loopback regardless of the listen address.
ROOT = CONFIG_DIR / "comfyui"
CONTROL = ROOT / "controller.lock"
SUBMISSION = ROOT / "submit.lock"
STATE = ROOT / "state.json"
STOP = ROOT / "stop"
LOG_FILE = Path.home() / "Library/Logs/TTYTools/comfyui.log"
PHASES = {"waiting": "等待 MFLUX 释放内存", "starting": "启动中",
          "running": "运行中", "stopping": "停止中"}


def log(message):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), message, flush=True)


def write_record(path, content):
    with tempfile.NamedTemporaryFile("w", dir=ROOT, encoding="utf-8", delete=False) as file:
        file.write(content)
    os.replace(file.name, path)


def current():
    if not image_engine.held(CONTROL):
        return None
    try:
        state = json.loads(STATE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if (not isinstance(state, dict) or state.get("state") not in PHASES or
            not isinstance(state.get("instance"), str) or not state["instance"]):
        raise RuntimeError("ComfyUI 运行记录无效，请检查日志。")
    return state


def port_in_use(port=PORT):
    with socket.socket() as probe:
        probe.settimeout(1)
        return probe.connect_ex((HOST, port)) == 0


def check_mflux():
    # A pre-upgrade daemon does not acquire the shared lock. Never overlap it.
    from mflux_menu import current_token
    if current_token() and not image_engine.held(image_engine.MFLUX_CAPABLE):
        raise RuntimeError("旧版 MFLUX 服务未启用串行保护。请在任务结束后重启 MFLUX 服务。")


def terminate(child):
    # Signal only the process this supervisor created, never a PID read from disk.
    if child.poll() is None:
        child.terminate()
        try:
            child.wait(timeout=8)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()


class Supervisor:
    def __init__(self, port):
        self.port = port
        self.instance = secrets.token_hex(16)
        self.stopping = False
        self.child = None
        self.last_phase = None

    def phase(self, name):
        if name == self.last_phase:
            return
        state = {"state": name, "instance": self.instance, "supervisor": os.getpid(),
                 "pid": self.child.pid if self.child else None, "port": self.port,
                 "listen": comfy_runtime.LISTEN_HOST}
        write_record(STATE, json.dumps(state))
        self.last_phase = name
        log(f"ComfyUI {PHASES[name]} · {comfy_runtime.LISTEN_HOST}:{self.port}")

    def signal_stop(self, *_):
        self.stopping = True

    def stop_requested(self):
        try:
            return self.stopping or STOP.read_text(encoding="ascii") == self.instance
        except FileNotFoundError:
            return False

    def run(self):
        check_mflux()
        if port_in_use(self.port):
            raise RuntimeError(f"端口 {self.port} 已被占用，未接管现有进程。")
        self.phase("waiting")
        while not self.stop_requested():
            slot = image_engine.try_lock(image_engine.SLOT)
            if slot is None:
                time.sleep(0.25)
                continue
            with slot:
                # Resolve the mounted model roots only after any MFLUX batch finishes.
                args = comfy_runtime.command(self.port)
                if port_in_use(self.port):
                    raise RuntimeError(f"端口 {self.port} 已被占用。")
                if self.stop_requested():
                    return
                self.child = subprocess.Popen(args, cwd=comfy_runtime.SOURCE, stdin=subprocess.DEVNULL,
                                              pass_fds=(slot.fileno(),), env=dict(os.environ, PYTHONUNBUFFERED="1"))
                try:
                    self.phase("starting")
                    self.monitor()
                finally:
                    try:
                        self.phase("stopping")
                    finally:
                        terminate(self.child)
                return

    def monitor(self):
        ready = False
        idle_since = None
        startup_deadline = time.monotonic() + 180
        while not self.stop_requested():
            if self.child.poll() is not None:
                raise RuntimeError(f"ComfyUI 意外退出（状态码 {self.child.returncode}）。")
            if not ready and time.monotonic() >= startup_deadline:
                raise RuntimeError("等待 ComfyUI /queue 就绪超时。")
            if ready and not image_engine.held(image_engine.MFLUX_WAITING):
                idle_since = None
                time.sleep(0.5)
                continue
            # Only hand over after two seconds of confirmed idleness. Serialize the
            # last check with TTYTools submissions, including ones from other SSH sessions.
            gate = image_engine.try_lock(SUBMISSION)
            if gate is not None:
                with gate:
                    try:
                        counts = comfy_workflow.queue_counts(port=self.port)
                    except (OSError, ValueError, RuntimeError):
                        counts = None  # An unreachable server is never considered idle.
                    if not ready and counts is not None and self.child.poll() is None:
                        self.phase("running")
                        ready = True
                    if counts != (0, 0) or not image_engine.held(image_engine.MFLUX_WAITING):
                        idle_since = None
                    elif idle_since is None:
                        idle_since = time.monotonic()
                    elif time.monotonic() - idle_since >= 2:
                        self.phase("stopping")
                        log("队列已清空，退出 ComfyUI 后由 MFLUX 继续推理。")
                        return
            else:
                idle_since = None
            time.sleep(0.5)


def serve(port=PORT):
    with image_engine.exclusive(CONTROL):
        supervisor = Supervisor(port)
        signal.signal(signal.SIGTERM, supervisor.signal_stop)
        signal.signal(signal.SIGINT, supervisor.signal_stop)
        try:
            supervisor.run()
        finally:
            STATE.unlink(missing_ok=True)
            STOP.unlink(missing_ok=True)


if __name__ == "__main__":
    os.umask(0o077)
    try:
        serve()
    except (OSError, RuntimeError, ValueError) as exc:
        log(f"ComfyUI 服务失败：{exc}")
        sys.exit(1)
