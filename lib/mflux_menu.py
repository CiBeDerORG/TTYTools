"""Interactive lifecycle and job controls for TTYTools' local MFLUX adapter."""
from __future__ import annotations

import fcntl
import getpass
import http.client
import json
import os
from pathlib import Path
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import time
import warnings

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
    if result.get("dsh"):
        config = result["dsh"]
        print(f"DSH 已启用：http://{config['host']}:{service.PORT}/v1 · 需要 API 密钥")
    elif result.get("dsh_error"):
        print(result["dsh_error"])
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
    print("在其他电脑上使用 DSH，请前往「MFLUX 服务管理 → 8. DSH 局域网接入」。")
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


def reference_path(name):
    # Finder may quote paths or escape spaces. Keep literal filenames intact.
    if name.startswith(("'", '"')) or ("\\" in name and not Path(name).expanduser().is_file()):
        try:
            name, = shlex.split(name)
        except ValueError as exc:
            raise ValueError("请每行输入一张参考图的路径，并检查引号。") from exc
    path = str(Path(name).expanduser())
    service.validate_reference(path)
    return path


def submit_job(model):
    print("串行出图，每次一张。请先释放其他占用大量统一内存的模型。")
    prompt = input("提示词（回车取消）：").strip()
    if not prompt:
        return
    print(f"生成的图片自动保存到 {service.OUTPUT_DIR}")
    images = []
    while True:
        hint = "下一张参考图（回车结束）" if images else "参考图文件绝对路径（文生图直接回车）"
        path = input(f"{hint}：").strip()
        if not path:
            break
        try:
            images.append(reference_path(path))
        except (OSError, RuntimeError, ValueError) as exc:
            print(f"未添加参考图：{exc}")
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


def dsh_host():
    from mflux_dsh import validate_host

    ssh = os.environ.get("SSH_CONNECTION", "").split()
    host = ""
    if len(ssh) == 4:
        try:
            validate_host(ssh[2])
            host = ssh[2]
        except ValueError:
            pass  # A tunnel or IPv6 SSH session has no usable LAN defaults.
    print("请核对 Mac 的局域网 IPv4 地址，输入 0 取消。")
    host = input(f"Mac 地址 [{host}]：" if host else "Mac 地址：").strip() or host
    if host == "0":
        return
    validate_host(host)
    print(f"将在 {host}:{service.PORT} 提供文生图服务，任何持有 API 密钥的设备均可访问。")
    print("HTTP 明文传输密钥、提示词和图片，仅限可信局域网。重启 MFLUX 后保留启用设置。")
    if input("确认启用 DSH 局域网接入？[y/N]：").strip().lower() in ("y", "yes"):
        return host


def configure_dsh(existing):
    from mflux_dsh import validate_key

    host = existing["host"] if existing else dsh_host()
    if not host:
        print("已取消启用。")
        return
    if existing:
        print(f"DSH 已在 {host}:{service.PORT} 启用，更换密钥会立即作废原密钥和临时链接。")
    prompt = "新 API 密钥（隐藏输入，回车沿用原密钥）：" if existing else "API 密钥（隐藏输入，回车自动生成）："
    with warnings.catch_warnings():
        # Never fall back to echoed stdin when a terminal cannot hide the key.
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            entered = getpass.getpass(prompt)
        except getpass.GetPassWarning as exc:
            raise RuntimeError("无法隐藏密钥输入，请在交互式终端中重试。") from exc
    if existing and not entered:
        print("已沿用原密钥。")
        return existing
    key = entered or secrets.token_urlsafe(32)
    validate_key(key)
    config = request("/dsh", {"host": host, "key": key})
    if config and not entered:
        print(f"自动生成的 API 密钥（仅显示一次，请妥善保存）：{key}")
    elif config:
        print("API 密钥已保存，请在 DSH 中填写相同的密钥。")
    return config


def dsh_menu():
    while True:
        print("\n========== DSH 局域网接入 ==========")
        print("  1. 启用局域网接入或更换 API 密钥")
        print("  2. 查看 API 地址和用法")
        print("  3. 关闭接入并作废密钥")
        print("  0. 返回")
        choice = input("请选择：").strip()
        if choice == "0":
            return
        if choice not in ("1", "2", "3"):
            print("无效选项，请输入 0–3。")
            continue
        if choice == "1":
            start()
        elif choice == "3" and not current_token():
            # Revocation must not require briefly re-opening an old LAN listener.
            import image_engine
            import mflux_dsh
            if input("确认清除已保存的 DSH 接入设置并作废密钥？[y/N]：").strip().lower() in ("y", "yes"):
                with image_engine.exclusive(image_engine.MFLUX_CAPABLE):
                    mflux_dsh.CONFIG.unlink(missing_ok=True)
                print("DSH 接入已关闭，原密钥已作废。")
            continue
        state = request("/status")
        if "dsh" not in state:
            print("当前运行的是旧版服务，请等队列中的任务结束后，选择「7. 重启 MFLUX」再试。")
            return
        if state.get("dsh_error"):
            print(state["dsh_error"])
        if choice == "1":
            config = configure_dsh(state["dsh"])
            if not config:
                continue
        elif choice == "2":
            config = request("/dsh")
        else:
            if input("确认关闭 DSH 接入并作废密钥？[y/N]：").strip().lower() in ("y", "yes"):
                request("/dsh", {"enabled": False})
                print("DSH 接入已关闭，原密钥已作废。")
            continue
        if not config:
            print("DSH 尚未启用，请先选择 1。")
            continue
        print("DSH 自定义模型 API")
        print(f"API 协议：OpenAI Chat Completions\nAPI 地址：http://{config['host']}:{service.PORT}/v1")
        print("密钥无法查看，忘记后请选择 1 更换。修改 Mac 地址请先选择 3 关闭接入。")
        print("在 DSH 点击「获取可用模型」，选择并保存模型。发送「画图：黄昏海边的灯塔」试用。")
        print("请勿外传进度和图片链接。临时链接有效期 1 小时，关闭接入或重启服务后失效。")


def mflux_service_menu():
    actions = {"1": start, "2": stop, "3": status, "4": follow_logs, "5": install, "6": submit,
               "7": restart, "8": dsh_menu}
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
        print("  8. DSH 局域网接入")
        print("  0. 返回")
        try:
            choice = input("请选择：").strip()
            if choice == "0":
                return
            if choice not in actions:
                print("无效选项，请输入 0–8。")
                continue
            actions[choice]()
        except EOFError:
            return
        except KeyboardInterrupt:
            print("\n已结束当前操作。")
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, http.client.HTTPException) as exc:
            print(f"MFLUX 操作失败：{exc}")
