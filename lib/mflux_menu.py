"""Interactive lifecycle and job controls for TTYTools' local MFLUX adapter."""
from __future__ import annotations

import fcntl
import http.client
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import time

import mflux_service as service

ADDRESS = f"http://{service.HOST}:{service.PORT}"
STATES = {"queued": "等待", "running": "推理中", "done": "已完成", "failed": "失败"}


def current_token():
    # Stale files left by a crash confer no authority over a new listener on 8001.
    try:
        with service.TOKEN_FILE.open("r", encoding="ascii") as file:
            try:
                fcntl.flock(file, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return file.read().strip() or None
    except FileNotFoundError:
        pass
    return None


def request(path, data=None):
    token = current_token()
    if not token:
        raise RuntimeError("MFLUX 服务未启动，请先选择 1。")
    connection = http.client.HTTPConnection(service.HOST, service.PORT, timeout=10)
    try:
        headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
        body = json.dumps(data, ensure_ascii=False).encode("utf-8") if data is not None else None
        connection.request("POST" if body is not None else "GET", path, body, headers)
        response = connection.getresponse()
        result = json.loads(response.read())
        if response.status not in (200, 202):
            raise RuntimeError(result.get("error", f"HTTP {response.status}"))
        return result
    except http.client.HTTPException as exc:
        raise RuntimeError(f"MFLUX 服务响应异常：{exc}") from exc
    finally:
        connection.close()


def install():
    if current_token():
        raise RuntimeError("请先停止 MFLUX 服务，再升级推理环境。")
    print(f"使用 uv 安装或升级独立的 MFLUX 环境：{service.RUNTIME}")
    print("会下载 Python 3.13 和推理依赖，不下载模型权重。")
    uv = shutil.which("uv") or shutil.which("uv", path=str(Path.home() / ".local/bin"))
    if not uv:
        brew = shutil.which("brew")
        if not brew:
            raise RuntimeError("未找到 uv 或 Homebrew，请安装 uv。")
        if input("是否先通过 Homebrew 安装 uv？[y/N]：").strip().lower() not in ("y", "yes"):
            return
        subprocess.run([brew, "install", "uv"], check=True)
        uv = shutil.which("uv")
        if not uv:
            raise RuntimeError("安装后仍未找到 uv，请检查 PATH。")
    if input("确认安装或升级 MFLUX？[y/N]：").strip().lower() not in ("y", "yes"):
        return
    python = service.RUNTIME / "bin/python"
    if not python.exists():
        service.RUNTIME.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run([uv, "venv", "--python", "3.13", str(service.RUNTIME)], check=True)
    subprocess.run([uv, "pip", "install", "--python", str(python), "--upgrade", "mflux>=0.25.0"], check=True)
    print("MFLUX 安装完成。")


def port_in_use():
    with socket.socket() as probe:
        probe.settimeout(1)
        return probe.connect_ex((service.HOST, service.PORT)) == 0


def start():
    if current_token():
        print(f"MFLUX 已运行，PID {request('/status')['pid']} · {ADDRESS}")
        return
    if port_in_use():
        raise RuntimeError(f"{ADDRESS} 已被其他程序占用，未启动或停止任何服务。")
    for family in ("flux2", "flux3", "qwen-2.1"):
        for suffix in ("", "-edit"):
            service.executable(f"mflux-generate-{family}{suffix}")
    log = service.LOG_FILE
    log.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(log, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "ab") as output:
        proc = subprocess.Popen([sys.executable, "-u", str(Path(service.__file__).resolve())],
                                stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                                cwd=Path.home(), start_new_session=True)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and proc.poll() is None:
        if current_token() and request("/status")["pid"] == proc.pid:
            print(f"MFLUX 已启动，PID {proc.pid} · {ADDRESS}")
            print("空闲时不加载模型，可在「MFLUX 服务管理 → 6. 提交任务」中出图。")
            return
        time.sleep(0.1)
    raise RuntimeError(f"未确认服务启动，请查看运行状态和日志：{log}")


def stop():
    instance = current_token()
    if not instance:
        print("MFLUX 服务未运行。")
        return True
    status = request("/status")
    count = sum(j["state"] in ("running", "queued") for j in status["jobs"])
    answer = input(f"确认停止 MFLUX？将中断推理并取消等待任务（共 {count} 项）。[y/N]：")
    if answer.strip().lower() not in ("y", "yes"):
        return False
    if current_token() != instance:
        raise RuntimeError("确认期间服务实例已变化，请重新查看运行状态。")
    request("/stop", {})
    deadline = time.monotonic() + 10
    while current_token() == instance:
        if time.monotonic() >= deadline:
            raise RuntimeError("尚未确认服务停止，请检查运行状态和日志。")
        time.sleep(0.1)
    print("MFLUX 服务已停止。")
    return True


def status():
    if not current_token():
        print(f"MFLUX 未运行。{ADDRESS}" + (" 已被其他程序占用。" if port_in_use() else ""))
        return
    result = request("/status")
    print(f"MFLUX 运行中 · PID {result['pid']} · {ADDRESS}")
    if result.get("waiting_for"):
        print("正在等待 ComfyUI 队列完成，进程退出后将自动继续。")
    print(f"日志：{service.LOG_FILE}\n输出：{service.OUTPUT_DIR}")
    if not result["jobs"]:
        print("暂无任务。")
    for job in result["jobs"]:
        print(f"  {STATES[job['state']]}  {job['id']}  {job['model']}  种子 {job['seed']}")
        if job["state"] == "done":
            print(f"    {job['output']}")
        elif job["state"] == "failed":
            print(f"    {job['error']}")


def model_busy(model_id):
    """Queued jobs resolve their model path only when inference begins."""
    if not current_token():
        return False
    status = request("/status")
    jobs = status.get("jobs") if isinstance(status, dict) else None
    if not isinstance(jobs, list) or any(
            not isinstance(job, dict) or not job.get("model") or job.get("state") not in STATES
            for job in jobs):
        raise RuntimeError("无法确认 MFLUX 任务状态。")
    return any(job["model"] == model_id and job["state"] in ("queued", "running") for job in jobs)


def publish(folder: Path):
    """Expose the selected local copy through the existing on-demand service."""
    start()
    model_id = folder.parent.name
    models = request("/models")["models"]
    model = next((m for m in models if m["id"] == model_id and m["path"] == str(folder)), None)
    if model is None:
        raise RuntimeError(f"MFLUX 未识别所选内置模型，请检查模型目录：{folder}")
    print(f"视觉模型已发布：{model['label']}\n模型 ID：{model_id}\n模型目录：{folder}")
    if input("立即使用此模型提交出图任务？[y/N]：").strip().lower() in ("y", "yes"):
        try:
            submit_job(model)
        except (OSError, ValueError, RuntimeError) as exc:
            print(f"出图任务提交失败：{exc}")


def submit():
    models = request("/models")["models"]
    if not models:
        print("未发现完整的 MFLUX 模型包，请检查外置盘，或到「模型下载 → 视觉模型下载」下载整包。")
        return
    for index, model in enumerate(models, 1):
        print(f"  {index}. {model['label']}")
    choice = int(input("模型编号（0 返回）：").strip() or "0")
    if not choice:
        return
    if not 1 <= choice <= len(models):
        raise ValueError("无效的模型编号。")
    model = models[choice - 1]
    print(f"模型目录：{model['path']}")
    submit_job(model)


def submit_job(model):
    print("串行出图，每次一张。请先释放其他占用大量统一内存的模型。")
    prompt = input("提示词（回车取消）：").strip()
    if not prompt:
        return
    images = []
    while True:
        path = input("参考图绝对路径（每行一张，回车结束，留空为文生图）：").strip()
        if not path:
            break
        images.append(str(Path(path).expanduser()))
    size = input("宽x高，32 的倍数 [768x1024]：").strip().lower() or "768x1024"
    width, height = map(int, size.replace("×", "x").split("x"))
    data = {"model": model["id"], "prompt": prompt, "images": images, "width": width, "height": height}
    seed = input("随机种子（回车随机）：").strip()
    if seed:
        data["seed"] = int(seed)
    job = request("/jobs", data)
    print(f"已加入串行队列：{job['id']}，在「MFLUX 服务管理 → 3」查看进度。\n输出：{job['output']}")


def follow_logs():
    if not service.LOG_FILE.is_file():
        print("暂无 MFLUX 日志。")
        return
    print("按 Ctrl+C 结束查看，服务会继续运行。")
    subprocess.run(["tail", "-n", "50", "-F", str(service.LOG_FILE)], check=True)


def restart():
    if stop():
        start()


def mflux_service_menu():
    actions = {"1": start, "2": stop, "3": status, "4": follow_logs, "5": install, "6": submit, "7": restart}
    while True:
        print("\n========== MFLUX 服务管理 ==========")
        print(f"本机地址：{ADDRESS} · 串行推理")
        print("  1. 启动 MFLUX")
        print("  2. 停止 MFLUX")
        print("  3. 查看运行状态 / 任务结果")
        print("  4. 实时查看日志")
        print("  5. 安装 / 升级 MFLUX")
        print("  6. 提交任务（文生图 / 参考图编辑）")
        print("  7. 重启 MFLUX")
        print("  0. 返回")
        try:
            choice = input("请选择：").strip()
            if choice == "0":
                return
            if choice not in actions:
                print("无效选项，请输入 0–7。")
                continue
            actions[choice]()
        except EOFError:
            return
        except KeyboardInterrupt:
            print("\n已结束当前操作。")
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, http.client.HTTPException) as exc:
            print(f"MFLUX 操作失败：{exc}")
