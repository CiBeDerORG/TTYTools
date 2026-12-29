"""Shared DFlash2 dependency management using Splash's public local installer.

No service is launched here. The external draft layout intentionally uses the
existing queue's owner/repo/quant path; old workers can finish these tasks.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import model_download_hf as hf
import model_repository as common
from image_components import ROLES

DRAFT_VERSION = re.compile(r"DRAFT-[0-9a-f]{40}", re.I)
MISSING_DRAFT = re.compile(r"cannot resolve ([A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*):\s*no draft was given", re.I)
SHARD = re.compile(r"model-(\d+)-of-(\d+)\.safetensors")
RESULT_PREFIX = "TTYTOOLS_PREFLIGHT="


def is_draft_version(name):
    return bool(DRAFT_VERSION.fullmatch(name))


def excluded_splash_path(path, *, allow_stage=False):
    """Reject library components and unfinished transfers even via explicit paths."""
    path = Path(path).expanduser()
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError):
        return True
    for candidate in dict.fromkeys((path, resolved)):
        parts = candidate.parts
        for index, part in enumerate(parts):
            if hf.is_image_variant(part):
                return True
            if part.casefold() == "image":
                child = parts[index + 1].casefold() if index + 1 < len(parts) else ""
                if not child or child == "manifests" or child in ROLES:
                    return True
            if not allow_stage and (part.casefold() == ".ttytools-downloads" or
                                    part.casefold().startswith((".incoming-", ".backup-", ".repair-"))):
                return True
    return False


def has_excluded_link(directory, filenames=None):
    """Keep ordinary Hugging Face cache links but reject aliases into reserved folders."""
    if filenames is None:
        try:
            filenames = os.listdir(directory)
        except OSError:
            return True
    for name in filenames:
        if name == "config.json" or name.casefold().endswith((".gguf", ".safetensors")):
            path = Path(directory) / name
            if path.is_symlink() and excluded_splash_path(path):
                return True
    return False


def looks_like_draft(directory):
    """Exclude managed and recognizable legacy drafts from target discovery."""
    directory = Path(directory)
    if any(part.casefold() == ".drafts" or is_draft_version(part) for part in directory.parts):
        return True
    if (directory / "mask_embedding.safetensors").is_file():
        return True
    if (directory / "config.json").is_file() and re.search(r"(?:^|[-_])dflash2?(?:[-_]|$)", directory.name, re.I):
        return True
    try:
        cfg = json.loads((directory / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(cfg, dict):
        return False
    architectures = cfg.get("architectures") or []
    return ("dflash" in str(cfg.get("model_type", "")).casefold()
            or any("dflash" in str(a).casefold() for a in architectures)
            or "dflash_config" in cfg)


def draft_manifest(siblings):
    """Select only the checkpoint files Splash consumes, not tokenizer/code/GGUF."""
    entries = {item["rfilename"]: item for item in siblings if "/" not in item["rfilename"]}
    names = ["config.json"]
    if "config.json" not in entries:
        raise ValueError("草稿仓库缺少 config.json")
    if "model.safetensors" in entries:
        names.append("model.safetensors")
    elif "model.safetensors.index.json" in entries:
        shards = [(n, SHARD.fullmatch(n)) for n in entries]
        shards = [(n, m) for n, m in shards if m]
        totals = {int(m.group(2)) for _, m in shards}
        if len(totals) != 1 or {int(m.group(1)) for _, m in shards} != set(range(1, next(iter(totals)) + 1)):
            raise ValueError("草稿模型分片不完整")
        names += ["model.safetensors.index.json"] + sorted(n for n, _ in shards)
    else:
        raise ValueError("缺少 Splash 所需的 Safetensors 草稿权重（不能使用 GGUF 草稿）")
    if "mask_embedding.safetensors" in entries:
        names.append("mask_embedding.safetensors")
    return [hf.manifest_file(entries[n], n) for n in names]


def checkpoint_files(directory):
    """Validate local layout, including all indexed shards, without reading weights."""
    directory = Path(directory)
    if not directory.is_dir():
        raise ValueError(f"草稿模型目录不存在：{directory}")
    if has_excluded_link(directory):
        raise ValueError("草稿目录引用图片组件或暂存文件")
    cfg = json.loads((directory / "config.json").read_text(encoding="utf-8"))
    if not isinstance(cfg, dict) or not cfg:
        raise ValueError("草稿 config.json 无效")
    names = ["config.json"]
    if (directory / "model.safetensors").is_file():
        names.append("model.safetensors")
    else:
        index_name = "model.safetensors.index.json"
        index = json.loads((directory / index_name).read_text(encoding="utf-8"))
        weights = index.get("weight_map") if isinstance(index, dict) else None
        if not isinstance(weights, dict) or not weights:
            raise ValueError("草稿权重索引无效")
        if any(not isinstance(n, str) or not n.endswith(".safetensors") for n in weights.values()):
            raise ValueError("草稿权重索引包含无效文件名")
        names += [index_name] + sorted({hf.component(n) for n in weights.values()})
    if (directory / "mask_embedding.safetensors").exists():
        names.append("mask_embedding.safetensors")
    for name in names:
        path = directory / name
        if not path.is_file() or path.stat().st_size <= 0:
            raise ValueError(f"草稿缺少文件或文件为空：{name}")
        if path.with_name(name + ".aria2").exists():
            raise ValueError(f"草稿仍在下载：{name}")
    return names


def splash_runtime():
    """Locate the release/checkout behind the active CLI, not a downloaded model."""
    explicit = os.environ.get("TTYTOOLS_SPLASH_ROOT")
    cli = shutil.which("splash")
    candidates = []
    if explicit:
        candidates.append(Path(explicit).expanduser())
    elif cli:
        path = Path(cli).resolve()
        # Homebrew bin/splash is a small wrapper beside libexec.
        for parent in list(path.parents)[:4]:
            candidates.extend((parent, parent / "libexec", parent / "Resources"))
        try:
            if path.stat().st_size < 65536:
                wrapper = path.read_text(encoding="utf-8")
                for match in re.findall(r'["\'](/[^"\']+)/install/launcher\.py["\']', wrapper):
                    candidates.append(Path(match))
        except (OSError, UnicodeError):
            pass
    for root in dict.fromkeys(candidates):
        if not (root / "install/local.py").is_file():
            continue
        for python in (root / "python/bin/python3", root / ".venv/bin/python"):
            if python.is_file() and os.access(python, os.X_OK):
                return root, python
    raise RuntimeError("无法定位当前 Splash 的本地准备接口。请升级 Splash，或设置 TTYTOOLS_SPLASH_ROOT 为当前 CLI 对应的安装根目录。旧服务未停止。")


PREPARE_CODE = """
import json, sys
from install.local import ModelError, prepare_local_model
target, draft, mmproj, text_only = sys.argv[1:]
try:
    model = prepare_local_model(target, draft=draft or None,
                                mmproj=mmproj or None, language_only=text_only == "1")
    result = {"ok": True}
except ModelError as exc:
    result = {"ok": False, "error": str(exc)}
print("TTYTOOLS_PREFLIGHT=" + json.dumps(result, ensure_ascii=False))
"""


def preflight(target, draft="", mmproj="", text_only=False):
    """Only the installed Splash is authoritative for target/draft compatibility."""
    if any(excluded_splash_path(p) for p in (target, draft, mmproj) if p):
        return {"ok": False, "error": "图片生成模型、共享组件或暂存文件不能用于 Splash"}
    if draft:
        try:
            checkpoint_files(draft)
        except (ValueError, OSError) as exc:
            return {"ok": False, "error": str(exc)}
    root, python = splash_runtime()
    env = dict(os.environ, PYTHONPATH=str(root), PYTHONDONTWRITEBYTECODE="1")
    env.pop("PYTHONHOME", None)
    env.pop("SPLASH_API_KEY", None)
    print("正在使用 Splash 校验本地模型依赖（首次准备可能需要读取权重文件）……", flush=True)
    proc = subprocess.run([str(python), "-s", "-P", "-c", PREPARE_CODE,
                           str(target), str(draft), str(mmproj), "1" if text_only else "0"],
                          cwd=root, env=env, text=True, capture_output=True, check=False)
    for line in reversed(proc.stdout.splitlines()):
        if line.startswith(RESULT_PREFIX) and proc.returncode == 0:
            return json.loads(line[len(RESULT_PREFIX):])
    raise RuntimeError("Splash 本地准备接口执行失败：" + (proc.stderr.strip() or proc.stdout.strip() or str(proc.returncode))[-1500:])


def missing_repo(result):
    match = MISSING_DRAFT.search(result.get("error", ""))
    return hf.repo_id(match.group(1)) if match else ""


def binding_for(target):
    path = common.CONFIG_DIR / "splash-draft-bindings.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        value = data.get(str(Path(target).resolve()), "")
        return value if isinstance(value, str) else ""
    except (OSError, ValueError, AttributeError):
        return ""


def remember_binding(target, draft):
    """Persist successful manual bindings only; auto-discovery follows Splash upgrades."""
    directory = common.CONFIG_DIR
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "splash-draft-bindings.json"
    with (directory / ".splash-draft-bindings.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            data = {}
        if not isinstance(data, dict):
            raise ValueError("草稿绑定配置格式异常，拒绝覆盖")
        data[str(Path(target).resolve())] = str(Path(draft).resolve())
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False) as tmp:
            tmp_path = Path(tmp.name)
            try:
                json.dump(data, tmp, ensure_ascii=False)
                tmp.flush()
                os.fsync(tmp.fileno())
                tmp_path.replace(path)
            finally:
                tmp_path.unlink(missing_ok=True)


def configured_roots():
    local = common.configured_path(common.LOCAL_MODELS_CONFIG, common.DEFAULT_LOCAL_MODELS)
    external = common.configured_path(common.REPOSITORY_CONFIG)
    if external is not None and sys.platform == "darwin":
        try:
            external = common.repository_module().active_repository()
        except (OSError, ValueError, RuntimeError) as exc:
            print(f"外置仓库暂不可用：{exc}")
            external = None
    return local, external


def managed_candidates(repo, local, external):
    """Prefer internal drafts and then exact external repository identities."""
    repo = hf.repo_id(repo)
    for root, external_side in ((local, False), (external, True)):
        if root is None:
            continue
        bases = [root / ".drafts" / repo, root / repo]
        for base in bases:
            if excluded_splash_path(base):
                continue
            try:
                children = sorted((p for p in base.iterdir() if p.is_dir() and is_draft_version(p.name)),
                                  key=lambda p: p.stat().st_mtime, reverse=True)
                for path in children + [base]:
                    if excluded_splash_path(path):
                        continue
                    try:
                        checkpoint_files(path)
                    except (OSError, ValueError):
                        continue
                    yield path, external_side
            except OSError:
                continue


def copy_external_draft(source, local, repo):
    """Copy a versioned draft once, without ever replacing an existing copy."""
    names = checkpoint_files(source)
    if not is_draft_version(source.name):
        # Legacy directories do not have a pinned revision; do not guess one.
        return source
    parent = local / ".drafts" / hf.repo_id(repo)
    parent.mkdir(parents=True, exist_ok=True)
    destination = parent / source.name
    with (parent / ".copy.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if destination.exists():
            checkpoint_files(destination)
            return destination
        total = sum((source / name).stat().st_size for name in names)
        if shutil.disk_usage(parent).free < total:
            raise RuntimeError("内置盘空间不足，无法复制共享草稿；可手动指定外置草稿目录。")
        print(f"正在复制共享草稿至内置盘：{destination}（{common.format_size(total)}）", flush=True)
        with tempfile.TemporaryDirectory(prefix=".copy-", dir=parent) as tmp:
            stage = Path(tmp) / "draft"
            stage.mkdir()
            for name in names:
                shutil.copy2(source / name, stage / name)
                if (stage / name).stat().st_size != (source / name).stat().st_size:
                    raise RuntimeError("草稿复制期间源文件发生变化")
            checkpoint_files(stage)
            if destination.exists():
                raise RuntimeError("草稿目录已存在，不覆盖")
            stage.rename(destination)
    return destination


def enqueue_draft(repo, confirm=True):
    """Use the same pinned, resumable aria2 queue. No service restart."""
    import model_download_queue as queue
    repo = hf.repo_id(repo)
    config = queue.settings()
    base = config["endpoint"]
    auth = hf.token() if base == hf.OFFICIAL else ""
    revision, siblings = hf.model_info(base, repo, auth)
    files = draft_manifest(siblings)
    quant = "DRAFT-" + revision
    identity = queue.repository_identity()
    root = queue.mounted_repository(identity)
    reserved, free = queue.check_batch_space(root, identity, repo, {quant: files}, revision=revision)
    print(f"草稿仓库：{repo}\n固定版本：{revision}\n草稿大小：{common.format_size(sum(f['size'] for f in files))}\n"
          f"队列待下载：{common.format_size(reserved)} · 可用：{common.format_size(free)}")
    if confirm and input("创建后台草稿下载任务？[y/N]：").strip().lower() != "y":
        return False
    if not shutil.which("aria2c"):
        raise RuntimeError("请先到「模型下载 → 4. aria2 服务管理 → 1. 安装 / 启动服务」安装 aria2。")
    task_id = queue.enqueue(repo, revision, quant, files, base, kind="draft")
    if task_id:
        print(f"草稿任务已就绪：{task_id}")
        queue.service_start()
        print("下载完成后重新发布模型，将自动发现此草稿；现有 Splash 服务保持运行。")
        return False
    return True


def available_drafts(root):
    """Enumerate shared and legacy checkpoint directories, never guess compatibility."""
    if root is None or not root.is_dir() or excluded_splash_path(root):
        return []
    candidates = list((root / ".drafts").glob("*/*/DRAFT-*"))
    for author in root.iterdir():
        if not author.is_dir() or excluded_splash_path(author):
            continue
        candidates.extend(author.glob("*"))
        candidates.extend(author.glob("*/*"))
    found = []
    for path in sorted(set(candidates)):
        if not path.is_dir() or excluded_splash_path(path) or not looks_like_draft(path):
            continue
        if hf.is_image_folder(path) or has_excluded_link(path):
            continue
        if not is_draft_version(path.name) and not (path / "config.json").is_file():
            continue
        found.append(path)
    return found


def list_drafts():
    local, external = configured_roots()
    for root, label in ((local, "内置"), (external, "外置")):
        if root is None:
            continue
        paths = available_drafts(root)
        print(f"\n{label}草稿仓库：{root}")
        if not paths:
            print("  暂无已管理草稿")
        for path in paths:
            try:
                checkpoint_files(path)
                status = "文件完整（兼容性在发布时校验）"
            except (OSError, ValueError) as exc:
                status = "文件异常：" + str(exc)
            print(f"  {path.relative_to(root)} · {status}")


def resolve(target, draft="", mmproj="", text_only=False, explicit=False, ask=input):
    """Return verified draft path, or None when missing/queued/cancelled.

    Empty string means Splash's own cache supplied the compatible draft.
    """
    draft = draft or binding_for(target)
    if draft:
        result = preflight(target, draft, mmproj, text_only)
        if result["ok"]:
            return str(draft)
        print("指定草稿校验失败：" + result.get("error", "未知错误"))
        if explicit:
            return None
    result = preflight(target, "", mmproj, text_only)
    if result["ok"]:
        print("Splash 本地依赖校验通过（使用引擎缓存草稿）。")
        return ""
    repo = missing_repo(result)
    if not repo:
        print("Splash 模型校验失败：" + result.get("error", "未知错误"))
        return None
    print(f"缺少 DFlash2 草稿：{repo}")
    def find():
        local, external = configured_roots()
        for candidate, external_side in managed_candidates(repo, local, external):
            try:
                path = copy_external_draft(candidate, local, repo) if external_side else candidate
                outcome = preflight(target, path, mmproj, text_only)
                if outcome["ok"]:
                    print(f"草稿校验通过：{path}")
                    return str(path)
                print(f"草稿不兼容：{candidate}：{outcome.get('error', '')}")
            except (OSError, ValueError, RuntimeError) as exc:
                print(f"草稿检查失败：{candidate}：{exc}")
        return None

    selected = find()
    if selected is not None:
        return selected
    if not sys.stdin.isatty():
        print(f'请在交互式终端运行，或执行 hf download {repo} 后重试。')
        return None
    while True:
        print("  1. 下载并补全草稿（后台 aria2）\n  2. 手动指定已有草稿目录\n  3. 从已有草稿仓库选择\n  0. 取消发布")
        choice = ask("请选择：").strip()
        if choice in ("0", ""):
            return None
        if choice == "1":
            if enqueue_draft(repo):
                return find()
            return None
        if choice in ("2", "3"):
            if choice == "3":
                local, external = configured_roots()
                paths = list(dict.fromkeys(available_drafts(local) + available_drafts(external)))
                if not paths:
                    print("未发现已有草稿，请手动指定目录或下载。")
                    continue
                for i, path in enumerate(paths, 1):
                    print(f"  {i}. {path}")
                raw = ask("选择草稿编号（0 返回）：").strip()
                if not raw.isdigit() or not 1 <= int(raw) <= len(paths):
                    continue
                path = paths[int(raw) - 1]
            else:
                raw = ask("草稿模型绝对路径（回车返回）：").strip()
                if not raw:
                    continue
                path = Path(raw).expanduser()
                if not path.is_absolute():
                    print("请输入绝对路径")
                    continue
            attempt = preflight(target, path, mmproj, text_only)
            if attempt["ok"]:
                remember_binding(target, path)
                return str(path)
            print("草稿校验失败：" + attempt.get("error", "未知错误"))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("model_json", type=Path)
    parser.add_argument("--draft-model", default="")
    args = parser.parse_args()
    model = json.loads(args.model_json.read_text(encoding="utf-8"))
    if not model.get("model_dir"):
        return 0
    chosen = args.draft_model or binding_for(model["model_dir"]) or model.get("draft_dir", "")
    if chosen:
        chosen = str(Path(chosen).expanduser().absolute())
    try:
        resolved = resolve(model["model_dir"], chosen, model.get("mmproj", ""),
                           not model.get("image_enabled", True), explicit=bool(args.draft_model))
        if resolved is None:
            print("未通过模型依赖校验，取消启动；旧 Splash 服务未停止。", file=sys.stderr)
            return 1
        if args.draft_model and resolved:
            remember_binding(model["model_dir"], resolved)
        model["draft_dir"] = resolved
        args.model_json.write_text(json.dumps(model, ensure_ascii=False), encoding="utf-8")
        return 0
    except (OSError, RuntimeError, ValueError, EOFError, KeyboardInterrupt) as exc:
        print("依赖检查失败，旧服务未停止：" + str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
