#!/usr/bin/env python3
"""Interactive TTYTools model-download menu."""
import shutil
import os
import select as terminal_select
import subprocess
import sys
import time
from pathlib import Path
import model_download_hf as hf
import model_download_queue as queue

STATES = {"queued": "等待", "downloading": "下载中", "paused": "已暂停",
          "waiting_disk": "等待磁盘", "starting": "准备中", "pausing": "暂停中", "cancelling": "取消中", "verifying": "校验中", "complete": "已完成",
          "failed": "失败", "cancelled": "已取消"}


def size(n):
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if n < 1024 or unit == "TiB":
            return f"{n:.1f} {unit}"
        n /= 1024


def select(items, prompt):
    answer = input(prompt).strip()
    if not answer or answer == "0":
        return None
    if not answer.isdigit() or not 1 <= int(answer) <= len(items):
        raise ValueError("无效编号")
    return items[int(answer) - 1]


def ensure_aria2():
    if shutil.which("aria2c"):
        return True
    if input("未安装 aria2，是否通过 Homebrew 安装？[y/N]：").strip().lower() != "y":
        return False
    brew = shutil.which("brew")
    if not brew:
        raise RuntimeError("请先安装 Homebrew")
    subprocess.run([brew, "install", "aria2"], check=True)
    return bool(shutil.which("aria2c"))


def choose_model(search):
    config = queue.settings()
    base = config["endpoint"]
    auth = hf.token() if base == hf.OFFICIAL else ""
    if search:
        query = input("搜索模型关键词：").strip()
        if not query:
            return
        models = hf.search(base, query, auth)
        if not models:
            print("未找到模型。")
            return
        for i, model in enumerate(models, 1):
            print(f"  {i:2d}. {model}")
        repo = select(models, "选择模型（0 返回）：")
        if not repo:
            return
    else:
        raw = input("输入 Hugging Face 仓库地址或 作者/模型（回车返回）：").strip()
        if not raw:
            return
        repo = hf.repo_id(raw)
    revision, siblings = hf.model_info(base, repo, auth)
    variants = hf.groups(repo, siblings)
    visual = hf.projectors(siblings)
    visual_repo = not variants and bool(visual)
    if visual_repo:
        quant = input("该仓库只有视觉文件。请输入要关联的量化目录名（如 Q4_K_M，回车返回）：").strip()
        if not quant:
            return
        variants = {hf.component(quant): []}
    elif not variants:
        print("没有发现可安全识别的完整 GGUF 量化版本或根目录 MLX 模型。")
        return
    identity = queue.repository_identity()
    root = queue.mounted_repository(identity)
    existing = queue.tasks()
    names = list(variants)
    print(f"\n模型：{repo}\n版本：{revision}\n外置仓库：{root}")
    for i, name in enumerate(names, 1):
        files = variants[name]
        dest = root / repo / name
        state = "未下载"
        if queue.verify_directory(dest, files, hashes=False):
            state = "主模型已下载"
        elif dest.exists():
            state = "主模型缺失或不完整"
        else:
            task = next((t for t in reversed(existing) if t["repository"] == identity and
                         t["repo"] == repo and t["quant"] == name), None)
            if task:
                state = STATES.get(task["state"], task["state"])
        print(f"  {i:2d}. {name}  {size(sum(f['size'] for f in files))} · {len(files)} 文件 [{state}]")
    answer = input("选择量化版本（逗号多选，A 全选，0 返回）：").strip()
    if answer in ("", "0"):
        return
    if answer.lower() == "a":
        chosen = names
    else:
        indexes = [p.strip() for p in answer.split(",")]
        if any(not p.isdigit() or not 1 <= int(p) <= len(names) for p in indexes):
            raise ValueError("无效量化版本编号")
        chosen = list(dict.fromkeys(names[int(p) - 1] for p in indexes))
    mode = "visual" if visual_repo else "model"
    selected_visual = []
    if visual and not visual_repo and all(name != "MLX" and not name.startswith("MLX-") for name in chosen):
        print("下载内容：1. 主模型  2. 视觉文件  3. 主模型 + 视觉文件")
        mode = {"1": "model", "2": "visual", "3": "both"}.get(input("请选择 [1/2/3，回车默认 3]：").strip() or "3")
        if mode is None:
            raise ValueError("无效下载内容")
    if mode != "model":
            for i, file in enumerate(visual, 1):
                print(f"  {i}. {file['remote']} · {size(file['size'])}")
            if len(visual) == 1:
                selected_visual = visual
            else:
                pick = input("选择视觉文件编号（逗号多选，A 全选，0 返回）：").strip()
                if pick in ("", "0"):
                    return
                indexes = list(range(1, len(visual) + 1)) if pick.lower() == "a" else [int(p.strip()) for p in pick.split(",") if p.strip().isdigit()]
                if not indexes or any(i < 1 or i > len(visual) for i in indexes) or (pick.lower() != "a" and len(indexes) != len(pick.split(","))):
                    raise ValueError("无效视觉文件编号")
                selected_visual = [visual[i - 1] for i in dict.fromkeys(indexes)]
    selected = {name: (variants[name] if mode != "visual" else []) +
                (selected_visual if mode != "model" else []) for name in chosen}
    print(f"选中 {len(chosen)} 个量化版本，共 {size(sum(f['size'] for files in selected.values() for f in files))}")
    reserved, free = queue.check_batch_space(root, identity, repo, selected)
    print(f"待下载总容量约 {size(reserved)} · 外置盘可用 {size(free)}")
    if input("创建后台下载任务？[y/N]：").strip().lower() != "y":
        return
    if not ensure_aria2():
        return
    for name in chosen:
        task_id = queue.enqueue(repo, revision, name, selected[name], base, kind=mode)
        if task_id:
            print(f"任务已就绪：{name} · {task_id}")
    queue.service_start()


def task_menu():
    while True:
        records = queue.tasks()
        if not records:
            print("暂无下载任务。")
            return
        print("\n========== 下载任务 ==========")
        for i, t in enumerate(records, 1):
            percent = min(100, 100 * t["done"] / max(1, t["total"]))
            speed = t.get("speed", 0)
            eta = (t["total"] - t["done"]) / speed if speed else None
            print(f"  {i:2d}. {t['repo']}/{t['quant']} [{STATES.get(t['state'], t['state'])}]")
            print(f"      {percent:.1f}% · {size(t['done'])}/{size(t['total'])}"
                  + (f" · {size(speed)}/s · 剩余约 {max(0, eta)/60:.1f} 分钟" if eta is not None else ""))
            if t.get("error") and t["state"] in ("failed", "waiting_disk"):
                print("      " + t["error"])
        answer = input("选择任务（R 刷新，L 实时进度，0 返回）：").strip()
        if answer.lower() == "l":
            live_progress()
            continue
        if answer.lower() == "r":
            continue
        if answer in ("", "0"):
            return
        if not answer.isdigit() or not 1 <= int(answer) <= len(records):
            continue
        t = records[int(answer) - 1]
        print(f"任务：{t['repo']}/{t['quant']}")
        print("  1. 暂停\n  2. 继续 / 重试\n  3. 取消（保留临时文件）\n  4. 查看服务日志\n  5. 删除任务及关联下载文件\n  0. 返回")
        choice = input("请选择：").strip()
        if choice == "1":
            queue.request(t["id"], "pause")
        elif choice == "2":
            if ensure_aria2():
                queue.request(t["id"], "run")
                queue.service_start()
        elif choice == "3":
            if input("确认取消？临时文件不会自动删除。[y/N]：").lower() == "y":
                queue.request(t["id"], "cancel")
        elif choice == "4":
            show_logs()
        elif choice == "5":
            print(f"将停止并删除：{t['repo']}/{t['quant']}（任务 {t['id']}）")
            print("关联文件：该任务在外置仓库 .ttytools-downloads 中的分片及断点文件。")
            print("已入库的正式模型不会删除。")
            if input("确认永久删除此任务及关联下载文件？[y/N]：").strip().lower() == "y":
                print("正在停止任务并清理文件……")
                queue.delete_task(t["id"])
                print("已删除任务及关联下载文件。")


def live_progress():
    print("实时下载进度，每 2 秒刷新；按回车返回。")
    while True:
        if sys.stdout.isatty():
            print("\033[2J\033[H", end="")
        print("实时下载进度（回车返回）")
        for t in queue.tasks():
            percent = min(100, 100 * t["done"] / max(1, t["total"]))
            print(f"{t['repo']}/{t['quant']} [{STATES.get(t['state'], t['state'])}] {percent:.1f}% · {size(t.get('speed', 0))}/s")
        if terminal_select.select([sys.stdin], [], [], 2)[0]:
            sys.stdin.readline()
            return


def show_logs():
    if queue.LOG.exists():
        subprocess.run(["/usr/bin/tail", "-n", "50", str(queue.LOG)], check=False)
    else:
        print("暂无服务日志。")


def config_menu():
    while True:
        cfg = queue.settings()
        print("\n========== 下载配置 ==========")
        print("  1. 下载源：" + cfg["endpoint"])
        print("  2. 同时下载文件数：" + str(cfg["concurrent"]))
        print("  3. 单文件并发连接：" + str(cfg["connections"]))
        print("  4. 总限速：" + str(cfg["limit"]) + "（0 不限速）")
        print("  5. RPC 端口：" + str(cfg["port"]))
        print("  6. 设置 Hugging Face Token（钥匙串）")
        print("  0. 返回")
        choice = input("请选择：").strip()
        if choice == "0":
            return
        if choice == "6":
            hf.save_token()
            continue
        if choice == "1":
            value = input("HTTPS 镜像根地址（回车恢复官方）：").strip() or hf.OFFICIAL
            cfg["endpoint"] = hf.endpoint(value)
        elif choice in ("2", "3", "5"):
            key = {"2": "concurrent", "3": "connections", "5": "port"}[choice]
            value = input("请输入新值：").strip()
            if not value.isdigit():
                raise ValueError("请输入整数")
            cfg[key] = int(value)
            if not (1024 <= cfg[key] <= 65535 if key == "port" else 1 <= cfg[key] <= 16):
                raise ValueError("配置超出范围")
        elif choice == "4":
            import re
            value = input("限速（例如 20M，0 不限速）：").strip().upper()
            if not re.fullmatch(r"\d+[KMG]?", value):
                raise ValueError("无效限速")
            cfg["limit"] = value
        else:
            continue
        queue.prepare()
        queue.write_json(queue.ROOT / "settings.json", cfg)
        print("配置已保存；下一任务生效。")


def service_menu():
    while True:
        print("\n========== aria2 服务管理 ==========")
        print("服务：" + queue.service_status())
        print("  1. 安装 / 启动服务\n  2. 停止服务（保留任务）\n  3. 查看日志\n  0. 返回")
        choice = input("请选择：").strip()
        if choice == "0":
            return
        if choice == "1" and ensure_aria2():
            queue.service_start()
        elif choice == "2":
            queue.service_stop()
        elif choice == "3":
            show_logs()


def main():
    if sys.platform != "darwin":
        print("模型下载仅支持 macOS。")
        return 1
    queue.prepare()
    while True:
        print("\n========== TTYTools · 模型下载 ==========")
        print("下载引擎：aria2")
        print("外置仓库：" + str(queue.publish_module().repository_path() or "未设置"))
        print("  1. 搜索 Hugging Face 模型")
        print("  2. 指定模型地址下载")
        print("  3. 下载任务管理")
        print("  4. 下载配置")
        print("  5. aria2 服务管理")
        print("  0. 返回主菜单")
        try:
            choice = input("请选择：").strip()
            if choice in ("0", ""):
                return 0
            if choice in ("1", "2"):
                choose_model(choice == "1")
            elif choice == "3":
                task_menu()
            elif choice == "4":
                config_menu()
            elif choice == "5":
                service_menu()
        except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as exc:
            print("操作失败：" + (str(exc) if isinstance(exc, (ValueError, RuntimeError)) else type(exc).__name__))


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (KeyboardInterrupt, EOFError):
        print("\n已返回，后台任务不受影响。")
