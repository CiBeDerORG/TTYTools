"""Hugging Face metadata and quantization manifests; aria2 transfers the files."""
import hashlib
import json
import os
import re
import stat
import subprocess
import unicodedata
from pathlib import Path, PurePosixPath
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, urlopen, build_opener, HTTPRedirectHandler
from urllib.error import HTTPError
from urllib.parse import urljoin

OFFICIAL = "https://huggingface.co"
KEYCHAIN = "org.cibeder.ttytools.huggingface"
REPO_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*")
QUANT_RE = re.compile(r"(?i)(?:UD-)?(?:IQ[1-8]|Q[1-8])(?:_[A-Z0-9]+)+|(?i:BF16|FP16|F16|F32|Q[1-8])")
# A quantization token must begin at a separator, not in a model name
# such as Qwen4. Keep every subsequent variant suffix intact.
QUANT_START = re.compile(r"(?i)(?:^|[-_])((?:(?:UD)-)?(?:IQ[1-8]|Q[1-8]|BF16|FP16|F16|F32)(?=$|[-_.]))")
SHARD = re.compile(r"-(\d{5})-of-(\d{5})\.gguf$", re.I)
IMAGE_PRECISION = r"(?:Q[1-8]|BF16|FP?16|FP?32)"
IMAGE_WEIGHT_DIR = re.compile(r"(?:transformer|unet|vae|text_encoder|image_encoder|controlnet|safety_checker)(?:_\d+)?")
IMAGE_DATA_DIR = re.compile(r"(?:tokenizer|processor|feature_extractor|image_processor|scheduler)(?:_\d+)?")
IMAGE_METADATA = {
    "model_index.json", "modular_model_index.json", "mflux_model.json", "manifest.json", "config.json",
    "generation_config.json", "scheduler_config.json", "preprocessor_config.json", "processor_config.json",
    "video_preprocessor_config.json", "tokenizer_config.json", "special_tokens_map.json", "added_tokens.json",
    "chat_template.jinja", "chat_template.json", "merges.txt", "vocab.json", "vocab.txt",
}
TOKENIZER_FILES = {"tokenizer.json", "tokenizer.model", "spiece.model", "sentencepiece.bpe.model", "vocab.txt"}
IMAGE_INDEX = re.compile(r".+\.safetensors\.index(?:\.[a-zA-Z0-9_-]+)?\.json")
IMAGE_SHARD = re.compile(r"(.+)-(\d{5})-of-(\d{5})(\.(?:[\w-]+\.)?safetensors)")


def component(name):
    if not name or name.startswith(".") or any(c in name for c in "/\\\r\n\0") or name in ("..", "."):
        raise ValueError("非法目录或文件名")
    return name


def relative_name(name):
    """Validate untrusted POSIX paths before joining them or passing them to aria2."""
    if not isinstance(name, str) or not name.isprintable():
        raise ValueError("非法相对文件名")
    for part in name.split("/"):
        component(part)
        if (part.strip() != part or part.casefold().endswith((".", ".aria2")) or any(c in part for c in ':*?"<>|')
                or re.search(r"%[0-9a-fA-F]{2}", part)):
            raise ValueError("非法相对文件名")
    return name


def is_image_variant(name):
    return isinstance(name, str) and bool(re.fullmatch(r"IMAGE(?:-" + IMAGE_PRECISION + r")?", name))


def repo_id(value):
    value = value.strip()
    if value.startswith("https://"):
        u = urlsplit(value)
        if u.netloc != "huggingface.co":
            raise ValueError("请输入 Hugging Face 官方仓库链接或作者/模型名称")
        value = "/".join(u.path.strip("/").split("/")[:2])
    if not REPO_RE.fullmatch(value):
        raise ValueError("仓库名称格式为 作者/模型")
    for part in value.split("/"):
        component(part)
    return value


def endpoint(value):
    u = urlsplit(value.rstrip("/"))
    if u.scheme != "https" or not u.hostname or u.username or u.password or u.query or u.fragment or u.path not in ("", "/"):
        raise ValueError("镜像必须是 HTTPS 根地址")
    return value.rstrip("/")


def token():
    result = subprocess.run(["/usr/bin/security", "find-generic-password", "-s", KEYCHAIN,
                             "-a", "huggingface", "-w"], capture_output=True, text=True)
    return result.stdout.strip() if result.returncode == 0 else ""


def save_token():
    # security's interactive password prompt keeps the token out of argv.
    import getpass
    value = getpass.getpass("Hugging Face Token（留空取消）：").strip()
    if not re.fullmatch(r"hf_[A-Za-z0-9]+", value):
        raise ValueError("Token 格式无效")
    # security -i reads commands from stdin instead of exposing secrets in argv.
    result = subprocess.run(["/usr/bin/security", "-i"], input=(
        f"add-generic-password -U -s {KEYCHAIN} -a huggingface -w {value}\nquit\n"),
        text=True, capture_output=True)
    if result.returncode or token() != value:
        raise RuntimeError("钥匙串保存失败")
    print("Token 已保存至钥匙串。")


def api(base, path, auth=""):
    base = endpoint(base)
    headers = {"User-Agent": "TTYTools/1.0"}
    if auth and base == OFFICIAL:
        headers["Authorization"] = "Bearer " + auth
    with urlopen(Request(base + path, headers=headers), timeout=30) as response:
        return json.load(response)


def search(base, query, auth=""):
    result = api(base, "/api/models?" + urlencode({"search": query, "limit": 30,
                 "sort": "downloads", "direction": -1}), auth)
    return [repo_id(item["id"]) for item in result if "id" in item]


def repository_tree(base, repo, revision, auth=""):
    """Read every page of the pinned recursive tree; never follow foreign links."""
    base = endpoint(base)
    path = "/api/models/" + quote(repo_id(repo), safe="/") + "/tree/" + revision
    url = base + path + "?recursive=true&expand=false&limit=1000"
    headers = {"User-Agent": "TTYTools/1.0"}
    if auth and base == OFFICIAL:
        headers["Authorization"] = "Bearer " + auth
    seen, files = set(), {}
    while url:
        if url in seen:
            raise ValueError("Hugging Face 文件列表分页循环")
        seen.add(url)
        with urlopen(Request(url, headers=headers), timeout=30) as response:
            page = json.load(response)
            link = response.headers.get("Link", "")
        if not isinstance(page, list):
            raise ValueError("Hugging Face 文件列表格式异常")
        for item in page:
            if item.get("type") != "file":
                continue
            name = item["path"]
            lfs = item.get("lfs")
            entry = {"rfilename": name, "size": item["size"], "blobId": item.get("oid", "")}
            if lfs:
                entry["lfs"] = {"sha256": lfs.get("oid", ""), "size": lfs["size"]}
            if name in files and files[name] != entry:
                raise ValueError("文件分页元数据冲突：" + name)
            files[name] = entry
        next_link = re.search(r'<([^>]+)>\s*;\s*rel="?next"?', link, re.I)
        url = urljoin(url, next_link.group(1)) if next_link else ""
        if url:
            u, origin = urlsplit(url), urlsplit(base)
            if (u.scheme, u.netloc, u.path) != (origin.scheme, origin.netloc, path):
                raise ValueError("拒绝异常的 Hugging Face 分页链接")
    return files


def model_info(base, repo, auth=""):
    data = api(base, "/api/models/" + quote(repo_id(repo), safe="/") + "?blobs=true", auth)
    revision = data.get("sha", "")
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("远程仓库未提供有效的提交 SHA，拒绝不固定版本的下载")
    # Siblings may be incomplete on some endpoints. The pinned tree is authoritative.
    old = {f["rfilename"]: f for f in data.get("siblings", [])}
    try:
        tree = repository_tree(base, repo, revision, auth)
    except HTTPError as exc:
        if endpoint(base) == OFFICIAL or exc.code not in (404, 405, 501):
            raise
        print("警告：镜像不支持递归文件接口，使用原始文件清单（无法确认完整性）。")
        return revision, list(old.values())
    # Preserve original manifest metadata and order where it agrees with the tree.
    merged = []
    for name, item in sorted(tree.items()):
        previous = old.get(name, {})
        # Authoritative tree hashes win; matching siblings metadata can fill
        # optional fields without changing existing task-manifest identity.
        merged.append(dict(previous, **item))
    return revision, merged


def manifest_file(item, output, *, image=False):
    path = item["rfilename"]
    if image:
        if relative_name(path) != output:
            raise ValueError("图片模型必须保留原文件路径")
    else:
        for part in path.split("/"):
            component(part)
        component(output)
    lfs = item.get("lfs") or {}
    if not isinstance(lfs, dict):
        raise ValueError("无效的 LFS 文件信息：" + path)
    size = item.get("size", lfs.get("size"))
    if not isinstance(size, int) or size <= 0:
        raise ValueError("缺少有效文件大小：" + path)
    digest = lfs.get("sha256", "")
    if image and digest == "*" * 64:
        raise ValueError("Hugging Face 隐藏了权重摘要，请先确认仓库访问权限及 Token")
    if not isinstance(digest, str) or (digest and not re.fullmatch(r"[0-9a-fA-F]{64}", digest)):
        raise ValueError("无效 SHA256：" + path)
    blob = item.get("blobId") or ""
    return {"remote": path, "name": output, "size": size, "sha256": digest.lower(),
            "git_blob": blob if not lfs and re.fullmatch(r"[0-9a-f]{40}", blob) else ""}


def legacy_quantization(path):
    """Previous directory naming, only for locating existing tasks/models."""
    p = PurePosixPath(path)
    for part in reversed(p.parts[:-1]):
        if QUANT_RE.fullmatch(part):
            return part.upper()
    stem = re.sub(r"-\d{5}-of-\d{5}$", "", p.stem)
    matches = list(QUANT_RE.finditer(stem))
    return matches[-1].group().upper() if matches else None


def gguf_role(path):
    """Distinguish auxiliary files without excluding full NoMTP/MTP variants."""
    p = PurePosixPath(path)
    name = p.stem.casefold()
    if "mmproj" in name:
        return "visual"
    # Image transformers also ship as GGUF. A GGUF extension alone does not
    # make a diffusion transformer a Splash language model.
    if (any(d.casefold() in ("diffusion_models", "unet", "controlnet") for d in p.parts[:-1])
            or re.match(r"^(?:qwen[-_.]?image(?:[-_.]|$)|flux[-_.]?[123][_.-](?:klein|image|dev|schnell))", name)):
        return "image"
    if any(x in name for x in ("dflash", "draft")) or any(
            re.fullmatch(r"(?:dflash\d*|drafts?|mtp)", d, re.I) for d in p.parts[:-1]):
        return "auxiliary"
    if re.match(r"^mtp(?:[-_.]|$)", name) or (
            re.search(r"[-_]mtp(?:[-_.]|$)", name) and not QUANT_START.search(name)):
        return "auxiliary"
    return "primary"


def is_main_gguf(filename):
    return filename.casefold().endswith(".gguf") and gguf_role(filename) == "primary"


def collision_suffix(name):
    """Stable suffix assigned to colliding variants by discovery/legacy mapping."""
    match = re.search(r"--([0-9a-f]{12})(-*)$", name, re.I)
    return (match.group(1).lower() + match.group(2)) if match else ""


def variant_name(repo, stem):
    p = PurePosixPath(stem)
    # Explicit quantization directories are more reliable than generic shard names.
    for part in reversed(p.parts[:-1]):
        if QUANT_START.match(part) and QUANT_START.match(part).start(1) == 0:
            return part
    name = p.name
    model = re.sub(r"-GGUF$", "", repo.rsplit("/", 1)[-1], flags=re.I)
    if name.casefold().startswith(model.casefold() + "-"):
        return name[len(model) + 1:]
    match = QUANT_START.search(name)
    if match:
        return name[match.start(1):]
    # Unknown formats and custom names are real downloadable variants too.
    return name


def quantization(path):
    """Return the full variant suffix for standalone callers."""
    match = SHARD.search(path)
    stem = path[:match.start()] if match else str(PurePosixPath(path).with_suffix(""))
    return variant_name("", stem)


def _image_layout(has):
    # FLUX.2 and FLUX 3 mflux-save checkpoints need not have a model_index.json.
    components = sum((has("transformer") or has("unet"), has("text_encoder"), has("vae")))
    return components >= 2 or (components == 1 and (has("model_index.json") or has("modular_model_index.json")))


def is_image_folder(folder, entries=None):
    """Keep incomplete IMAGE versions and unmarked pipelines out of Splash discovery."""
    folder = Path(folder)
    if is_image_variant(folder.name):
        return True
    if entries is not None:
        return _image_layout(entries.__contains__)
    return not folder.is_symlink() and _image_layout(lambda name: (folder / name).exists())


def _image_member(path):
    """Only pipeline data, never remote code, pickle weights, demos or alternate root exports."""
    root, sep, _ = path.partition("/")
    name = path.rsplit("/", 1)[-1]
    if not sep:
        return name in IMAGE_METADATA or name in TOKENIZER_FILES
    if IMAGE_WEIGHT_DIR.fullmatch(root):
        if name.endswith(".safetensors") or IMAGE_INDEX.fullmatch(name):
            return True
    elif not IMAGE_DATA_DIR.fullmatch(root):
        return False
    return name in IMAGE_METADATA or name in TOKENIZER_FILES or name.endswith(".tiktoken")


def _check_image_names(names):
    files, prefixes = set(), {}
    weights, tokenizers = set(), set()
    numbers, shards = {}, {}
    for raw in names:
        path = relative_name(raw)
        if not _image_member(path):
            raise ValueError("非图片模型组件：" + path)
        # APFS normally ignores case and Unicode normalization. Check every prefix,
        # including file/directory collisions in either manifest order.
        parts = path.split("/")
        for i in range(1, len(parts) + 1):
            prefix = "/".join(parts[:i])
            key = unicodedata.normalize("NFC", prefix.casefold())
            if key in prefixes and (prefixes[key] != prefix or prefix in files or prefix == path):
                raise ValueError("图片模型路径冲突：" + prefix)
            prefixes[key] = prefix
        files.add(path)
        root, name = parts[0], parts[-1]
        if name.endswith(".safetensors"):
            weights.add(root)
            if re.fullmatch(r"[0-9]+\.safetensors", name):
                numbers.setdefault(path.rsplit("/", 1)[0], []).append(int(name.split(".")[0]))
            match = IMAGE_SHARD.fullmatch(path)
            if match:
                key = (match[1], match[4])
                shards.setdefault(key, []).append((int(match[2]), int(match[3])))
        elif name in TOKENIZER_FILES or name.endswith(".tiktoken"):
            tokenizers.add(root if len(parts) > 1 else "")
    for path in files:
        p = PurePosixPath(path)
        if p.name == "vocab.json" and str(p.with_name("merges.txt")) in files:
            tokenizers.add(p.parts[0] if len(p.parts) > 1 else "")
    if not weights.intersection(("transformer", "unet")):
        raise ValueError("图片模型缺少 transformer 或 unet 权重")
    for required in ("text_encoder", "vae"):
        if required not in weights:
            raise ValueError("图片模型缺少权重：" + required)
    if not tokenizers.intersection(("", "tokenizer", "processor", "text_encoder")):
        raise ValueError("图片模型缺少 tokenizer 分词文件")
    for root in sorted({p.partition("/")[0] for p in files}):
        if IMAGE_WEIGHT_DIR.fullmatch(root) and root not in weights:
            raise ValueError("图片模型缺少权重：" + root)
        if root.startswith("tokenizer_") and root not in tokenizers and IMAGE_DATA_DIR.fullmatch(root):
            raise ValueError("图片模型缺少分词文件：" + root)
    for parent, indices in numbers.items():
        if sorted(indices) != list(range(len(indices))) or parent + "/model.safetensors.index.json" not in files:
            raise ValueError("MFLUX 分片或索引不完整：" + parent)
    for (prefix, _), indices in shards.items():
        if sorted(indices) != [(n, len(indices)) for n in range(1, len(indices) + 1)]:
            raise ValueError("Safetensors 分片不完整：" + prefix)


def validate_image_manifest(files):
    """Validate the serialized queue manifest too, not just the original Hub tree."""
    if not isinstance(files, (list, tuple)) or not files:
        raise ValueError("图片模型文件清单为空")
    for item in files:
        if not isinstance(item, dict) or item.get("name") != item.get("remote"):
            raise ValueError("图片模型必须保留原文件路径")
        if type(item.get("size")) is not int or item["size"] <= 0:
            raise ValueError("图片模型文件大小无效")
        for field, length in (("sha256", 64), ("git_blob", 40)):
            digest = item.get(field, "")
            if not isinstance(digest, str) or (digest and (len(digest) != length or not re.fullmatch("[0-9a-f]+", digest))):
                raise ValueError("图片模型文件摘要无效：" + field)
    _check_image_names(item.get("name") for item in files)


def _check_image_index(index, path, files):
    if not isinstance(index, dict) or not index:
        raise ValueError("索引格式无效")
    if path == "model_index.json":
        # Diffusers declares components as [library, class], optional ones as
        # [null, null]. Other arrays, e.g. Qwen's sample_sigmas, are settings.
        roots = {name.partition("/")[0] for name in files}
        for name, value in index.items():
            if (not name.startswith("_") and isinstance(value, list) and len(value) == 2 and
                    all(isinstance(v, str) and v for v in value) and name not in roots):
                raise ValueError("缺少组件：" + name)
        return
    weight_map = index.get("weight_map")
    if not isinstance(weight_map, dict) or not weight_map:
        raise ValueError("无效的分片索引")
    parent = PurePosixPath(path).parent
    for shard in weight_map.values():
        if not relative_name(shard).endswith(".safetensors"):
            raise ValueError("无效的分片文件名")
        if str(parent / shard) not in files:
            raise ValueError("缺少分片：" + shard)


def check_image_folder(folder: Path) -> list[str]:
    """Check a local pipeline without following symlinks or reading tensor data."""
    if folder.is_symlink() or not folder.is_dir():
        return ["图片模型目录不存在或为符号链接"]
    files, issues = set(), []
    for current, dirs, names in os.walk(folder, onerror=lambda exc: issues.append(str(exc))):
        for name in dirs[:]:
            path = Path(current) / name
            if path.is_symlink():
                dirs.remove(name)
                issues.append("符号链接：" + path.relative_to(folder).as_posix())
        for name in names:
            path = Path(current) / name
            relative = path.relative_to(folder).as_posix()
            try:
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode):
                    issues.append("符号链接或非常规文件：" + relative)
                elif not info.st_size:
                    issues.append("空文件：" + relative)
                elif _image_member(relative):
                    files.add(relative)
            except OSError as exc:
                issues.append(f"无法读取：{relative} ({exc})")
    try:
        _check_image_names(sorted(files))
    except ValueError as exc:
        issues.append(str(exc))
    for name in sorted(files):
        if name != "model_index.json" and not IMAGE_INDEX.fullmatch(PurePosixPath(name).name):
            continue
        try:
            path = folder / name
            if path.stat().st_size > 32 * 1024 * 1024:
                raise ValueError("索引文件过大")
            _check_image_index(json.loads(path.read_text(encoding="utf-8")), name, files)
        except (OSError, ValueError, RecursionError) as exc:
            issues.append(f"索引文件异常：{name} ({exc})")
    return issues


def _image_variant(repo):
    suffix = re.search(r"(?i)[-_](" + IMAGE_PRECISION + r"|[1-8][-_]?bit)$", repo)
    if not suffix:
        return "IMAGE"
    precision = suffix[1].upper()
    return "IMAGE-" + ("Q" + precision[0] if precision.endswith("BIT") else precision)


def scan_groups(repo, siblings):
    """Group by complete remote stem, then assign unique safe display/directory names."""
    ggufs = [f for f in siblings if f.get("rfilename", "").lower().endswith(".gguf")]
    primary, stats, issues = {}, {"gguf": len(ggufs), "primary_files": 0,
                                  "visual": 0, "auxiliary": 0, "invalid": 0}, []
    from image_components import is_component_repo
    if is_component_repo(repo, siblings):
        stats.update(components=True, variants=0, primary_selected=0)
        return {}, stats, issues
    for f in ggufs:
        path = f["rfilename"]
        role = gguf_role(path)
        if role == "image":
            continue
        if role != "primary":
            stats[role] += 1
            continue
        stats["primary_files"] += 1
        match = SHARD.search(path)
        stem = path[:match.start()] if match else path[:-5]
        primary.setdefault(stem, []).append((f, match))
    candidates = []
    for stem, entries in sorted(primary.items()):
        matches = [m for _, m in entries]
        if any(matches):
            counts = {int(m.group(2)) for m in matches if m}
            numbers = sorted(int(m.group(1)) for m in matches if m)
            if (not all(matches) or len(counts) != 1 or
                    numbers != list(range(1, next(iter(counts)) + 1))):
                issues.append((stem, "分片缺失、重复或分片总数冲突"))
                continue
        elif len(entries) != 1:
            issues.append((stem, "文件重复"))
            continue
        try:
            name = component(variant_name(repo, stem))
            files = [manifest_file(f, PurePosixPath(f["rfilename"]).name)
                     for f, _ in sorted(entries, key=lambda item: item[0]["rfilename"])]
            if len({f["name"].casefold() for f in files}) != len(files):
                raise ValueError("文件名冲突")
            candidates.append((name, stem, files))
        except (ValueError, KeyError) as exc:
            issues.append((stem, str(exc)))
    counts = {}
    for name, _, _ in candidates:
        counts[name.casefold()] = counts.get(name.casefold(), 0) + 1
    result, used = {}, set()
    reserved = {name.casefold() for name, _, _ in candidates if counts[name.casefold()] == 1}
    for name, stem, files in candidates:
        if counts[name.casefold()] > 1:
            # Deterministic independent identities, including same basename in different folders.
            suffix = hashlib.sha256(stem.encode()).hexdigest()[:12]
            name = f"{name}--{suffix}"
            while name.casefold() in reserved or name.casefold() in used:
                name += "-"
        used.add(name.casefold())
        result[name] = files
    if not primary:
        root = {f["rfilename"]: f for f in siblings if "/" not in f.get("rfilename", "")}
        top = {f["rfilename"].partition("/")[0] for f in siblings}
        if _image_layout(top.__contains__):
            stats["image"] = True
            name = _image_variant(repo)
            try:
                files = [manifest_file(f, f["rfilename"], image=True)
                         for f in sorted(siblings, key=lambda item: item["rfilename"])
                         if _image_member(f["rfilename"])]
                validate_image_manifest(files)
                result[name] = files
            except (ValueError, KeyError) as exc:
                issues.append((name, str(exc)))
        elif "config.json" in root and any(n.endswith(".safetensors") for n in root):
            selected = [f for n, f in root.items() if n.endswith((".json", ".safetensors", ".model", ".tiktoken", ".txt", ".jinja", ".py")) and n != "README.md"]
            bits = re.search(r"(?i)(\d+)[-_]?bit", repo)
            name = "MLX-" + bits.group(1) + "bit" if bits else "MLX"
            result[name] = [manifest_file(f, f["rfilename"]) for f in selected]
    stats["variants"] = len(result)
    stats["invalid"] = len(issues)
    stats["primary_selected"] = sum(len(files) for files in result.values()) if primary else 0
    return dict(sorted(result.items())), stats, issues


def groups(repo, siblings):
    return scan_groups(repo, siblings)[0]


def projectors(siblings):
    """List independently selectable GGUF projectors, including repositories with no primary model."""
    entries = sorted((f for f in siblings
                      if "mmproj" in PurePosixPath(f.get("rfilename", "")).name.lower()
                      and f.get("rfilename", "").lower().endswith(".gguf")),
                     key=lambda f: f["rfilename"])
    counts = {}
    for item in entries:
        key = PurePosixPath(item["rfilename"]).name.casefold()
        counts[key] = counts.get(key, 0) + 1
    reserved = {name for name, count in counts.items() if count == 1}
    used, files = set(), []
    for item in entries:
        path = PurePosixPath(item["rfilename"])
        name = path.name
        if counts[name.casefold()] > 1:
            digest = hashlib.sha256(str(path).encode()).hexdigest()[:12]
            stem = f"{path.stem}--{digest}"
            name = stem + path.suffix
            while name.casefold() in reserved or name.casefold() in used:
                stem += "-"
                name = stem + path.suffix
        used.add(name.casefold())
        files.append(manifest_file(item, name))
    return files


def resolve_url(base, repo, revision, remote):
    return endpoint(base) + "/" + quote(repo_id(repo), safe="/") + "/resolve/" + quote(revision) + "/" + quote(remote, safe="/")


def verify_file(path, entry, hashes=True):
    if path.is_symlink() or not path.is_file() or path.stat().st_size != entry["size"]:
        return False
    if not hashes:
        return True
    digest = entry.get("sha256") or entry.get("git_blob")
    if not digest:
        return True
    h = hashlib.sha256() if entry.get("sha256") else hashlib.sha1()
    if not entry.get("sha256"):
        h.update(f"blob {entry['size']}\0".encode())
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(4 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest() == digest


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def authorized_url(url, auth):
    """Resolve one authenticated Hub redirect without sending its token to a CDN."""
    if urlsplit(url).netloc != "huggingface.co":
        raise ValueError("仅官方 Hugging Face 支持 Token")
    header = "Authorization: Bearer " + auth
    opener = build_opener(NoRedirect())
    req = Request(url, method="HEAD", headers={"Authorization": "Bearer " + auth})
    try:
        with opener.open(req, timeout=30):
            return url, header
    except HTTPError as exc:
        if exc.code not in (301, 302, 303, 307, 308):
            raise RuntimeError("Hugging Face 授权失败，HTTP " + str(exc.code)) from None
        location = urljoin(url, exc.headers["Location"])
        if urlsplit(location).scheme != "https":
            raise ValueError("拒绝非 HTTPS 下载重定向")
        return location, ""
