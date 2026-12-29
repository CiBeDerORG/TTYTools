"""TTYTools menu for ComfyUI running without a local desktop."""
from __future__ import annotations

from ipaddress import IPv4Address
import os
from pathlib import Path
import subprocess
import sys
import time

import comfy_runtime as runtime
import comfy_service as service
import comfy_workflow as workflow
import image_engine

ADDRESS = f"http://{service.HOST}:{service.PORT}"


def show_web_address(state):
    if state.get("listen") != runtime.LISTEN_HOST:
        print("当前服务仅允许本机访问。请等队列清空后选择 7 重启，启用局域网访问。")
        return
    # SSH_CONNECTION records the Mac's address in the third field.
    ssh = os.environ.get("SSH_CONNECTION", "").split()
    host = "<Mac 局域网 IP>"
    if len(ssh) == 4:
        try:
            ip = IPv4Address(ssh[2])
            if ip.is_private and not (ip.is_loopback or ip.is_unspecified or ip.is_reserved):
                host = str(ip)
        except ValueError:
            pass
    print(f"局域网浏览器：http://{host}:{service.PORT}")


def start():
    if service.current():
        status()
        return
    if image_engine.held(service.CONTROL):
        raise RuntimeError("服务正在启动、停止或安装中，请稍后重试。")
    if service.port_in_use():
        raise RuntimeError(f"{ADDRESS} 已被其他程序占用，未接管或停止它。")
    service.check_mflux()
    runtime.check_installed()
    log = service.LOG_FILE
    log.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(log, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "ab") as output:
        proc = subprocess.Popen([sys.executable, "-u", str(Path(service.__file__).resolve())],
                                stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                                cwd=Path.home(), start_new_session=True)
    started = time.monotonic()
    while proc.poll() is None and time.monotonic() - started < 10:
        state = service.current()
        if state and state["supervisor"] == proc.pid:
            if state["state"] == "running":
                print(f"ComfyUI 已在后台就绪 · PID {state['pid']} · {ADDRESS}")
                show_web_address(state)
                return
            if time.monotonic() - started >= 2:
                print(f"ComfyUI 已转入后台，{service.PHASES[state['state']]}。选择 3 查看状态。")
                return
        time.sleep(0.1)
    raise RuntimeError(f"未确认 ComfyUI 启动，请查看日志：{log}")


def stop():
    state = service.current()
    if not state:
        print("没有可停止的托管 ComfyUI 服务。")
        return True
    if state["state"] != "stopping":
        answer = input("确认停止 ComfyUI？正在执行及排队中的工作流将中断。[y/N]：")
        if answer.strip().lower() not in ("y", "yes"):
            return False
        if (service.current() or {}).get("instance") != state["instance"]:
            raise RuntimeError("服务实例已变化，请重新查看运行状态。")
        service.write_record(service.STOP, state["instance"])
    deadline = time.monotonic() + 15
    while image_engine.held(service.CONTROL):
        if (service.current() or state)["instance"] != state["instance"]:
            raise RuntimeError("已启动其他 ComfyUI 实例。")
        if time.monotonic() > deadline:
            raise RuntimeError(f"未确认 ComfyUI 停止，请查看日志：{service.LOG_FILE}")
        time.sleep(0.1)
    print("ComfyUI 已停止。")
    return True


def restart():
    if stop():
        start()


def status():
    state = service.current()
    if not state:
        if image_engine.held(service.CONTROL):
            print("服务正在启动、停止或安装中。")
        elif service.port_in_use():
            print(f"{ADDRESS} 正被其他程序使用，TTYTools 不会接管。")
        else:
            print("ComfyUI 未运行。")
    else:
        print(f"ComfyUI {service.PHASES[state['state']]} · {ADDRESS} · PID {state['pid'] or '—'}")
        if state["state"] == "running":
            show_web_address(state)
            if image_engine.held(image_engine.MFLUX_WAITING):
                print("MFLUX 正在等待，工作流队列清空后 ComfyUI 将自动退出。")
            running, pending = workflow.queue_counts()
            print(f"运行中 {running} 项，等待中 {pending} 项。")
    print(f"输入：{runtime.INPUT_DIR}\n输出：{runtime.OUTPUT_DIR}\n日志：{service.LOG_FILE}")


def install():
    if image_engine.held(service.CONTROL):
        raise RuntimeError("请先停止 ComfyUI，再安装或升级。")
    with image_engine.exclusive(service.CONTROL):
        service.STATE.unlink(missing_ok=True)
        runtime.install()


def follow_logs():
    if not service.LOG_FILE.is_file():
        print("暂无 ComfyUI 日志。")
        return
    print("按 Ctrl+C 结束查看，后台服务会继续运行。")
    subprocess.run(["tail", "-n", "50", "-F", str(service.LOG_FILE)], check=True)


def ready_instance():
    state = service.current()
    if not state or state["state"] != "running":
        raise RuntimeError("托管的 ComfyUI 尚未就绪，请选择 1 启动或选择 3 查看状态。")
    return state["instance"]


def submit():
    instance = ready_instance()

    def send(body):
        # The user may have spent minutes entering a path. Check this same
        # instance once more, now holding the gate used for idle handovers.
        with image_engine.exclusive(service.SUBMISSION):
            if instance != ready_instance():
                raise RuntimeError("ComfyUI 实例已变化，请重新提交。")
            if image_engine.held(image_engine.MFLUX_WAITING):
                raise RuntimeError("正在切换到 MFLUX，已暂停接收新工作流。")
            return workflow.post_prompt(body)

    workflow.submit(send)


def history():
    ready_instance()
    workflow.history()


def comfy_service_menu():
    actions = {"1": start, "2": stop, "3": status, "4": follow_logs,
               "5": install, "6": submit, "7": restart, "8": history}
    while True:
        print("\n========== ComfyUI 服务管理 ==========")
        print(f"本机 {ADDRESS} · 与 MFLUX 串行推理")
        print(f"启动时监听 {runtime.LISTEN_HOST}:{service.PORT} · 网页和 API 无需密钥，仅限可信网络")
        print("  1. 启动 ComfyUI")
        print("  2. 停止 ComfyUI")
        print("  3. 查看运行状态")
        print("  4. 实时查看日志")
        print("  5. 安装 / 升级 ComfyUI")
        print("  6. 提交工作流（API 格式 JSON）")
        print("  7. 重启 ComfyUI")
        print("  8. 查看队列 / 任务结果")
        print("  0. 返回模型管理")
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
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            print(f"ComfyUI 操作失败：{exc}")
