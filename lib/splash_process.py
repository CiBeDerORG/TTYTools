"""Stop identifiable current-user Splash processes before clearing model cache."""
from __future__ import annotations

import os
import re
import signal
import subprocess
import time
from pathlib import Path


def is_splash_process(executable: str, command: str) -> bool:
    executable = executable.strip()
    if Path(executable).name.casefold() == "splash":
        return True
    if re.search(r"/Splash\.app/Contents/", executable, re.I):
        return True
    if not re.fullmatch(r"python(?:[0-9.]+)?", Path(executable).name, re.I):
        return False
    # Python entrypoints need additional evidence specific to Splash.
    prefix = re.escape(executable)
    args = re.sub(r"^" + prefix + r"\s+", "", command, count=1)
    if args == command:
        args = re.sub(r"^\S+\s+", "", command, count=1)
    if re.match(r"^/[^'\n]*?/Splash/install/launcher\.py\s+serve(?:\s|$)", args, re.I):
        return True
    if re.match(r"^/[^'\n]*?/(?:bin|scripts)/splash(?:\s|$)", args, re.I):
        return True
    runtime = str(Path.home() / "Library/Application Support/Splash/runtime")
    return bool(re.match(r"^-m\s+server\.server(?:\s|$)", args)
                and re.search(r"\s--serve-record(?:=|\s+)\"?" + re.escape(runtime)
                              + r"/serve-\d+\.json\"?(?:\s|$)", args))


def list_processes() -> dict[int, tuple[int, str, str]]:
    # comm is the executable identity, command includes arguments. Obtain them
    # separately because macOS executable paths may contain spaces.
    result = subprocess.run(["/bin/ps", "-axww", "-o", "pid=,uid=,comm="],
                            capture_output=True, text=True, check=True)
    args_result = subprocess.run(["/bin/ps", "-axww", "-o", "pid=,command="],
                                 capture_output=True, text=True, check=True)
    commands = {}
    for line in args_result.stdout.splitlines():
        fields = line.strip().split(maxsplit=1)
        if len(fields) == 2 and fields[0].isdigit():
            commands[int(fields[0])] = fields[1]
    found = {}
    for line in result.stdout.splitlines():
        fields = line.strip().split(maxsplit=2)
        if len(fields) != 3 or not fields[0].isdigit() or not fields[1].isdigit():
            continue
        pid, uid, executable = int(fields[0]), int(fields[1]), fields[2]
        if pid <= 1 or pid == os.getpid() or pid not in commands:
            continue
        if is_splash_process(executable, commands[pid]):
            found[pid] = (uid, executable, commands[pid])
    return found


def has_port_instance(port: int) -> bool:
    """Detect a starting/serving Splash process even before TCP listen."""
    if not 1 <= port <= 65535:
        raise ValueError("无效 Splash 端口")
    flag = re.compile(rf"\s--port(?:=|\s+){port}(?:\s|$)")
    record = re.compile(rf"/serve-{port}\.json(?:[\s\"']|$)")
    return any(uid == os.getuid() and (flag.search(command) or record.search(command))
               for uid, _, command in list_processes().values())


def stop_splash() -> None:
    """Try graceful shutdown, then SIGKILL; fail closed if any remain."""
    def send(sig: int) -> None:
        processes = list_processes()
        if any(identity[0] != os.getuid() for identity in processes.values()):
            raise RuntimeError("检测到其他用户的 Splash 进程，无法安全关闭")
        for pid, identity in processes.items():
            if list_processes().get(pid) != identity:
                continue
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                pass

    if not list_processes():
        return
    print("正在关闭 Splash.app 及推理进程……")
    send(signal.SIGTERM)
    deadline = time.monotonic() + 3
    while list_processes() and time.monotonic() < deadline:
        time.sleep(0.2)
    deadline = time.monotonic() + 5
    while list_processes():
        if time.monotonic() >= deadline:
            raise RuntimeError("Splash 未完全关闭，已取消清理")
        send(signal.SIGKILL)
        time.sleep(0.2)
    print("Splash 已关闭。")
