#!/usr/bin/env python3
"""Interactive TTYTools model-download menu."""
import hashlib
import shutil
import os
import select as terminal_select
import subprocess
import sys
import time
from pathlib import Path
import image_component_menu as components
import model_download_hf as hf
import model_download_queue as queue
import model_repository as common
import splash_dependencies as dependencies
from mflux_models import IMAGE_MODELS, IMAGE_PRECISIONS

STATES = {"queued": "等待", "downloading": "下载中", "paused": "已暂停",
          "waiting_disk": "等待磁盘", "starting": "准备中", "pausing": "暂停中", "cancelling": "取消中", "verifying": "模型文件校验中", "aria_verifying": "aria2 哈希校验中", "finalizing": "等待 aria2 完成确认 / 收尾", "importing": "模型入库中", "complete": "已完成",
          "failed": "失败", "cancelled": "已取消"}


def task_state_label(task):
    state = task["state"]
    if state in queue.ACTIVE and not queue.worker_running():
        return "Worker 未运行 · 等待恢复"
    if state == "downloading" and task["total"] > 0 and task["done"] >= task["total"] and not task.get("speed", 0):
        return "传输完成 · 等待校验或收尾确认"
    return STATES.get(state, state)


def task_percent(task):
    percent = min(100.0, 100 * task["done"] / max(1, task["total"]))
    return min(99.9, percent) if task["done"] < task["total"] else percent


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


def existing_target_names(variants, root, repo, identity, existing):
    """Preserve old directory/task names only when their file identity matches."""
    relevant = [t for t in existing if t["repository"] == identity and t["repo"] == repo]
    assigned, used = {}, set()

    def main_files(task):
        return {f["remote"]: f for f in task["files"] if hf.gguf_role(f["remote"]) == "primary"}

    def matches_folder(folder, files):
        if not queue.verify_directory(folder, files, hashes=False):
            return False
        expected = {f["name"].casefold() for f in files}
        return {p.name.casefold() for p in folder.iterdir()
                if p.suffix.casefold() == ".gguf" and hf.gguf_role(p.name) == "primary"} == expected

    # Claim exact existing identities first, before assigning fresh names.
    for name, files in variants.items():
        expected = {f["remote"]: f for f in files}
        candidates = [name]
        candidates += [t["quant"] for t in relevant if main_files(t) == expected]
        old_names = {hf.legacy_quantization(f["remote"]) for f in files}
        if len(old_names) == 1:
            candidates += [n for n in old_names if n]
        for candidate in dict.fromkeys(candidates):
            if candidate.casefold() in used:
                continue
            hf.component(candidate)
            tasks = [t for t in relevant if t["quant"].casefold() == candidate.casefold() and main_files(t)]
            if tasks and any(main_files(t) != expected for t in tasks):
                continue
            if tasks or matches_folder(root / repo / candidate, files):
                assigned[name] = candidate
                used.add(candidate.casefold())
                break

    # A legacy directory can occupy another variant's canonical name. Never
    # assign that directory to two different variants or merge their weights.
    for name, files in variants.items():
        if name in assigned:
            continue
        expected_names = {f["name"].casefold() for f in files}
        expected = {f["remote"]: f for f in files}
        candidate = name
        suffix = hashlib.sha256("\n".join(sorted(expected)).encode()).hexdigest()[:12]
        while True:
            folder = root / repo / candidate
            occupied = any(t["quant"].casefold() == candidate.casefold() and
                           main_files(t) and main_files(t) != expected for t in relevant)
            if folder.is_dir() and not folder.is_symlink():
                occupied |= any(p.suffix.casefold() == ".gguf" and hf.gguf_role(p.name) == "primary" and
                                p.name.casefold() not in expected_names for p in folder.iterdir())
            if candidate.casefold() not in used and not occupied:
                break
            candidate = name + "--" + suffix if candidate == name else candidate + "-"
        assigned[name] = candidate
        used.add(candidate.casefold())
    return assigned


def discovery_log(repo, revision, stats, issues):
    summary = f"repo={repo} revision={revision} "
    if stats.get("components"):
        summary += "独立图片组件"
    elif stats.get("image"):
        summary += f"图片模型={stats['variants']} 异常组={stats['invalid']}"
    else:
        summary += (f"GGUF={stats['gguf']} 主模型文件={stats['primary_files']} "
                    f"已分组文件={stats['primary_selected']} 模型版本={stats['variants']} "
                    f"视觉文件={stats['visual']} 辅助文件={stats['auxiliary']} 异常组={stats['invalid']}")
    print("检索统计：" + summary)
    for stem, reason in issues:
        print(f"  [未提供下载] {stem}：{reason}")
    try:
        logger = common.get_logger("MODEL_DOWNLOAD_DISCOVERY")
        logger.info("%s", summary)
        for stem, reason in issues:
            logger.warning("repo=%s variant=%r reason=%r", repo, stem, reason)
    except OSError as exc:
        print("警告：无法写入检索日志：" + type(exc).__name__)


def select_draft_repositories(repo, chosen, variants, targets, root, require_all=False):
    """Select deduplicated repositories; full downloads must not silently omit drafts."""
    raw = input("DFlash2 草稿仓库 作者/模型（回车自动识别已下载主模型，0 返回）：").strip()
    if raw == "0":
        return []
    repositories = []
    if raw:
        repositories = [hf.repo_id(raw)]
    else:
        local = common.configured_path(common.LOCAL_MODELS_CONFIG, common.DEFAULT_LOCAL_MODELS)
        unresolved = []
        for name in chosen:
            # Use complete selected targets only, not repository/model naming guesses.
            candidates = [base / repo / targets[name] for base in (local, root) if base is not None]
            target = next((path for path in dict.fromkeys(candidates)
                           if queue.verify_directory(path, variants[name], hashes=False)), None)
            if target is None:
                unresolved.append(name)
                continue
            try:
                result = dependencies.preflight(target, text_only=True)
            except (OSError, RuntimeError, ValueError) as exc:
                print(f"{name}：无法自动识别草稿：{exc}")
                unresolved.append(name)
                continue
            draft = dependencies.missing_repo(result)
            if draft:
                print(f"{name}：Splash 需要 {draft}")
                if draft not in repositories:
                    repositories.append(draft)
            elif result.get("ok"):
                print(f"{name}：Splash 已有可用草稿。如果还需下载到仓库，请指定草稿仓库。")
                unresolved.append(name)
            else:
                print(f"{name}：Splash 校验未通过：{result.get('error', '未知错误')}")
                unresolved.append(name)
        if unresolved:
            print("以下量化版本未获得明确的草稿仓库：" + "、".join(unresolved))
            prompt = ("手动指定草稿仓库（全部下载需要草稿，回车或 0 取消）："
                      if require_all else "手动指定草稿仓库（回车跳过，0 取消本次全部下载）：")
            raw = input(prompt).strip()
            if raw == "0" or (require_all and not raw):
                return []
            if raw:
                draft = hf.repo_id(raw)
                if draft not in repositories:
                    repositories.append(draft)
    return repositories


def draft_only_download(repo, chosen, variants, targets, root):
    """Download just the shared DFlash2 draft, never target or vision files."""
    print("仅下载草稿模型（同一草稿仓库、同一提交共用一份权重）。")
    repositories = select_draft_repositories(repo, chosen, variants, targets, root)
    if not repositories or not ensure_aria2():
        return
    for draft in repositories:
        dependencies.enqueue_draft(draft, confirm=True)


def choose_image_model():
    print("\n图片生成 / 编辑模型 · Hugging Face")
    for i, (title, _, default) in enumerate(IMAGE_MODELS, 1):
        print(f"  {i}. {title}（默认 {default.upper()}）")
    print("  6. Qwen-Image 2.1 Omni · 多仓库组件组合（ChatR Labs）")
    selected = select([*IMAGE_MODELS, components.OMNI], "选择模型（0 返回）：")
    if not selected:
        return
    if selected == components.OMNI:
        return choose_model(False, image_repo=components.OMNI)
    _, slug, default = selected
    choices = " / ".join(q.upper() for q in IMAGE_PRECISIONS)
    precision = input(f"精度 {choices}（回车默认 {default.upper()}，0 返回）：").strip().lower() or default
    if precision == "0":
        return
    if precision.isdigit():
        precision = "q" + precision
    if precision not in IMAGE_PRECISIONS:
        raise ValueError("无效的图片模型精度")
    choose_model(False, image_repo=f"mflux-community/{slug}-mflux-{precision}")


def language_menu():
    while True:
        print("\n========== 语言模型下载 · GGUF / MLX ==========")
        print("  1. 搜索 Hugging Face 模型")
        print("  2. 指定模型地址下载")
        print("  3. 下载 DFlash2 草稿")
        print("  4. 检查并补齐草稿")
        print("  5. 下载任务管理")
        print("  0. 返回模型下载")
        choice = input("请选择：").strip()
        if choice in ("0", ""):
            return
        if choice in ("1", "2"):
            choose_model(choice == "1")
        elif choice == "3":
            raw = input("输入 DFlash2 草稿仓库（回车或 0 返回）：").strip()
            if raw not in ("", "0"):
                repo = hf.repo_id(raw)
                if ensure_aria2():
                    dependencies.enqueue_draft(repo)
        elif choice == "4":
            check_downloaded_dependencies()
        elif choice == "5":
            task_menu()


def image_menu():
    while True:
        print("\n========== 视觉模型下载 · 图片生成 / 编辑 ==========")
        print("  1. 搜索 Hugging Face\n  2. 指定仓库地址")
        print("  3. 推荐模型下载（MFLUX 整包 / Omni 组合）")
        print("  4. 自定义组件组合（可跨仓库）\n  5. 公共组件管理 / 校验 / 补齐")
        print("  6. 下载任务管理")
        print("  0. 返回模型下载")
        choice = input("请选择：").strip()
        if choice in ("0", ""):
            return
        if choice in ("1", "2"):
            choose_model(choice == "1", image_only=True)
        elif choice == "3":
            choose_image_model()
        elif choice == "4":
            base = queue.settings()["endpoint"]
            auth = hf.token() if base == hf.OFFICIAL else ""
            components.select_components(base, auth, ensure_aria2)
        elif choice == "5":
            from image_library import library_menu
            library_menu()
        elif choice == "6":
            task_menu()


def download_image(repo, revision, variants, base):
    if not variants:
        print("图片模型组件不完整，无法创建下载任务。")
        return
    # MFLUX publishes each precision as a separate Hugging Face repository.
    quant, files = next(iter(variants.items()))
    identity = queue.repository_identity()
    root = queue.mounted_repository(identity)
    dest = root / repo / quant
    print(f"\n图片生成 / 编辑模型：{repo} · {quant}")
    print("组件：" + "、".join(sorted({f["name"].split("/")[0] for f in files if "/" in f["name"]})))
    print(f"共 {len(files)} 个文件 · {size(sum(f['size'] for f in files))}\n保存目录：{dest}")
    print("保留模型组件目录，仅下载和校验，不启动 Splash。")
    if dest.exists():
        print("目标目录已存在，确认后将核对文件，不会覆盖已有内容。")
    reserved, free = queue.check_batch_space(root, identity, repo, variants, revision=revision)
    print(f"含队列待下载约 {size(reserved)} · 外置盘可用 {size(free)}")
    if input("创建图片模型后台下载任务？[y/N]：").strip().lower() != "y" or not ensure_aria2():
        return
    task_id = queue.enqueue(repo, revision, quant, files, base, kind="image")
    if task_id:
        print(f"任务已就绪：{quant} · {task_id}")
        queue.service_start()


def choose_model(search, image_repo=None, *, image_only=False):
    config = queue.settings()
    base = config["endpoint"]
    auth = hf.token() if base == hf.OFFICIAL else ""
    if image_repo:
        repo = image_repo
    elif search:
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
    variants, stats, issues = hf.scan_groups(repo, siblings)
    discovery_log(repo, revision, stats, issues)
    if stats.get("components"):
        return components.select_components(base, auth, ensure_aria2, repo, (revision, siblings))
    if (image_repo or image_only) and not stats.get("image"):
        raise ValueError("所选仓库未提供可识别的图片模型组件，请检查下载源。")
    if stats.get("image"):
        return download_image(repo, revision, variants, base)
    visual = hf.projectors(siblings)
    visual_repo = not variants and bool(visual)
    if visual_repo:
        quant = input("该仓库只有视觉文件。请输入要关联的量化目录名（如 Q4_K_M，回车返回）：").strip()
        if not quant:
            return
        variants = {hf.component(quant): []}
    elif not variants:
        print("没有发现可安全识别的完整 GGUF、根目录 MLX 或图片模型。")
        return
    identity = queue.repository_identity()
    root = queue.mounted_repository(identity)
    existing = queue.tasks()
    names = list(variants)
    targets = existing_target_names(variants, root, repo, identity, existing) if not visual_repo else {name: name for name in names}
    print(f"\n模型：{repo}\n版本：{revision}\n外置仓库：{root}")
    for i, name in enumerate(names, 1):
        files = variants[name]
        dest = root / repo / targets[name]
        state = "未下载"
        if queue.verify_directory(dest, files, hashes=False):
            state = "主模型已下载"
        elif dest.exists():
            state = "主模型缺失或不完整"
        else:
            task = next((t for t in reversed(existing) if t["repository"] == identity and
                         t["repo"] == repo and t["quant"] == targets[name]), None)
            if task:
                state = STATES.get(task["state"], task["state"])
        print(f"  {i:2d}. {name}  {size(sum(f['size'] for f in files))} · {len(files)} 文件 [{state}]")
        if files:
            print(f"      {files[0]['remote']}" + (f" · 沿用目录 {targets[name]}" if targets[name] != name else ""))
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
    draft_repos = []
    if not visual_repo:
        has_visual = bool(visual) and all(name != "MLX" and not name.startswith("MLX-") for name in chosen)
        print("下载内容：\n  1. 主模型\n  2. 视觉文件\n  3. 草稿\n  4. 全部\n  0. 返回")
        # Keep the previous default of downloading the full available model
        # components when a standalone projector exists; never default to draft-only.
        default = "4" if has_visual else "1"
        while True:
            selection = input(f"请选择 [回车默认 {default}，0 返回]：").strip() or default
            if selection == "0":
                return
            if selection == "2" and not has_visual:
                print("所选模型没有可独立下载的视觉文件，请重新选择。")
                continue
            if selection not in ("1", "2", "3", "4"):
                print("无效下载内容，请重新选择。")
                continue
            break
        if selection == "3":
            draft_only_download(repo, chosen, variants, targets, root)
            return
        mode = {"1": "model", "2": "visual", "4": "both" if has_visual else "model"}[selection]
        if selection == "4":
            draft_repos = select_draft_repositories(repo, chosen, variants, targets, root, require_all=True)
            if not draft_repos:
                print("未指定草稿仓库，取消全部下载；如只需要主模型，请选择 1。")
                return
            if not has_visual:
                print("所选模型没有独立视觉文件；全部下载包含主模型和草稿。")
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
    reserved, free = queue.check_batch_space(root, identity, repo, {targets[name]: files for name, files in selected.items()}, revision=revision)
    print(f"待下载总容量约 {size(reserved)} · 外置盘可用 {size(free)}")
    prompt = "创建主模型/视觉后台任务？（草稿容量及任务将另行确认）[y/N]：" if draft_repos else "创建后台下载任务？[y/N]："
    if input(prompt).strip().lower() != "y":
        return
    if not ensure_aria2():
        return
    for name in chosen:
        files = selected[name]
        # The queue's resume identity includes manifest order. Match it exactly
        # when reselecting an existing task at the same pinned revision.
        previous = next((t for t in existing if t["repository"] == identity and
                         t["repo"] == repo and t["quant"] == targets[name] and
                         t["revision"] == revision and
                         {f["remote"]: f for f in t["files"]} ==
                         {f["remote"]: f for f in files}), None)
        if previous:
            files = previous["files"]
        task_id = queue.enqueue(repo, revision, targets[name], files, base, kind=mode)
        if task_id:
            print(f"任务已就绪：{name} · {task_id}")
    queue.service_start()
    for draft_repo in draft_repos:
        dependencies.enqueue_draft(draft_repo, confirm=True)


def check_downloaded_dependencies():
    pub = queue.publish_module()
    targets = pub.scan_targets(pub.local_models_dir())
    try:
        targets += pub.scan_targets(pub.active_repository())
    except (OSError, ValueError, RuntimeError) as exc:
        print("外置仓库暂不可用：" + str(exc))
    if not targets:
        print("未找到已下载的主模型")
        return
    for i, target in enumerate(targets, 1):
        print(f"  {i}. {target['label']} · {target['path']}")
    target = select(targets, "选择要检查的主模型（0 返回）：")
    if target:
        print("正在检查主模型与草稿依赖；视觉文件将在发布时一并校验。")
        result = dependencies.resolve(target["path"], text_only=True)
        if result is not None:
            print("主模型与草稿依赖检查通过。")


def show_download_storage():
    try:
        root = queue.configured_repository()
        usage = shutil.disk_usage(root) if root is not None else None
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        usage = None
    if usage is None:
        print("下载仓库未设置或暂不可用，请检查仓库路径和磁盘挂载状态。")
        print("总存储量 — · 已使用 — · 可用 —")
        return
    print(f"下载仓库：{root}")
    print(f"总存储量 {size(usage.total)} · 已使用 {size(usage.used)} · 可用 {size(usage.free)}")


def task_menu():
    while True:
        print("\n========== 下载任务管理 ==========")
        show_download_storage()
        records = queue.tasks()
        if not records:
            print("暂无下载任务。")
        for i, t in enumerate(records, 1):
            percent = task_percent(t)
            speed = t.get("speed", 0)
            eta = (t["total"] - t["done"]) / speed if speed else None
            print(f"  {i:2d}. {t['repo']}/{t['quant']} [{task_state_label(t)}]")
            print(f"      {percent:.1f}% · {size(t['done'])}/{size(t['total'])}"
                  + (f" · {size(speed)}/s · 剩余约 {max(0, eta)/60:.1f} 分钟" if eta is not None else ""))
            if t.get("error") and t["state"] in ("failed", "waiting_disk"):
                print("      " + t["error"])
        prompt = "选择任务（R 刷新，L 实时进度，0 返回）：" if records else "R 刷新，0 返回："
        answer = input(prompt).strip()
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
            input("\n按回车返回当前菜单...")
        elif choice == "3":
            if input("确认取消？临时文件不会自动删除。[y/N]：").lower() == "y":
                queue.request(t["id"], "cancel")
        elif choice == "4":
            show_logs()
            input("\n按回车返回当前菜单...")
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
        show_download_storage()
        for t in queue.tasks():
            percent = task_percent(t)
            print(f"{t['repo']}/{t['quant']} [{task_state_label(t)}] {percent:.1f}% · {size(t.get('speed', 0))}/s")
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
        print("  0. 返回 aria2 服务管理")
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
        print("  1. 安装 / 启动服务（自动）\n  2. 停止服务（保留任务）\n  3. 查看日志")
        print("  4. 使用 LaunchAgent 启动 / 切换（保留断点）\n  5. 下载配置\n  0. 返回模型下载")
        choice = input("请选择：").strip()
        if choice == "0":
            return
        if choice == "1" and ensure_aria2():
            queue.service_start()
        elif choice == "2":
            queue.service_stop()
            input("\n按回车返回当前菜单...")
        elif choice == "3":
            show_logs()
        elif choice == "4" and ensure_aria2():
            try:
                queue.service_start(prefer_launchagent=True)
            except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                print("LaunchAgent 启动 / 切换失败：" + str(exc))
            input("\n按回车返回当前菜单...")
        elif choice == "5":
            config_menu()


def main():
    if sys.platform != "darwin":
        print("模型下载仅支持 macOS。")
        return 1
    queue.prepare()
    while True:
        print("\n========== TTYTools · 模型下载 ==========")
        print("下载引擎：aria2")
        print("外置仓库：" + str(queue.publish_module().repository_path() or "未设置"))
        print("  1. 语言模型下载（GGUF / MLX）")
        print("  2. 视觉模型下载（图片生成 / 编辑）")
        print("  3. aria2 服务管理")
        print("  0. 返回模型管理")
        try:
            choice = input("请选择：").strip()
            if choice in ("0", ""):
                return 0
            if choice == "1":
                language_menu()
            elif choice == "2":
                image_menu()
            elif choice == "3":
                service_menu()
        except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as exc:
            print("操作失败：" + (str(exc) if isinstance(exc, (ValueError, RuntimeError)) else type(exc).__name__))


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (KeyboardInterrupt, EOFError):
        print("\n已返回，后台任务不受影响。")
