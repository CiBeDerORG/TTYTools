"""Hugging Face metadata and quantization manifests; aria2 transfers the files."""
import hashlib
import json
import re
import subprocess
from pathlib import PurePosixPath
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, urlopen, build_opener, HTTPRedirectHandler
from urllib.error import HTTPError
from urllib.parse import urljoin

OFFICIAL = "https://huggingface.co"
KEYCHAIN = "org.cibeder.ttytools.huggingface"
REPO_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*")
QUANT_RE = re.compile(r"(?i)(?:UD-)?(?:IQ[1-8]|Q[1-8])(?:_[A-Z0-9]+)+|(?i:BF16|FP16|F16|F32|Q[1-8])")
SHARD = re.compile(r"-(\d{5})-of-(\d{5})\.gguf$", re.I)


def component(name):
    if not name or name.startswith(".") or any(c in name for c in "/\\\r\n\0") or name in ("..", "."):
        raise ValueError("非法目录或文件名")
    return name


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


def model_info(base, repo, auth=""):
    data = api(base, "/api/models/" + quote(repo_id(repo), safe="/") + "?blobs=true", auth)
    revision = data.get("sha", "")
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("远程仓库未提供有效的提交 SHA，拒绝不固定版本的下载")
    return revision, data.get("siblings", [])


def manifest_file(item, output):
    path = item["rfilename"]
    for part in path.split("/"):
        component(part)
    component(output)
    lfs = item.get("lfs") or {}
    size = item.get("size", lfs.get("size"))
    if not isinstance(size, int) or size <= 0:
        raise ValueError("缺少有效文件大小：" + path)
    digest = lfs.get("sha256", "")
    if digest and not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
        raise ValueError("无效 SHA256：" + path)
    blob = item.get("blobId", "")
    return {"remote": path, "name": output, "size": size, "sha256": digest.lower(),
            "git_blob": blob if not lfs and re.fullmatch(r"[0-9a-f]{40}", blob) else ""}


def quantization(path):
    p = PurePosixPath(path)
    for part in reversed(p.parts[:-1]):
        if QUANT_RE.fullmatch(part):
            return part.upper()
    stem = re.sub(r"-\d{5}-of-\d{5}$", "", p.stem)
    matches = list(QUANT_RE.finditer(stem))
    return matches[-1].group().upper() if matches else None


def groups(repo, siblings):
    """Fail closed on ambiguous variants, duplicate basenames or missing shards."""
    ggufs = [f for f in siblings if f.get("rfilename", "").lower().endswith(".gguf")]
    primary = [f for f in ggufs if not any(
        x in PurePosixPath(f["rfilename"]).name.lower() for x in ("mmproj", "dflash", "draft", "mtp"))]
    result = {}
    if primary:
        raw = {}
        for f in primary:
            name = quantization(f["rfilename"])
            if name is None:
                continue
            raw.setdefault(name, []).append(f)
        for name, files in raw.items():
            stems = {}
            for f in files:
                p = f["rfilename"]
                match = SHARD.search(p)
                stem = p[:match.start()] if match else p
                stems.setdefault(stem, []).append(match)
            if len(stems) != 1:
                continue
            shards = next(iter(stems.values()))
            if any(shards):
                if not all(shards):
                    continue
                counts = {int(m.group(2)) for m in shards}
                if len(counts) != 1 or sorted(int(m.group(1)) for m in shards) != list(range(1, next(iter(counts)) + 1)):
                    continue
            elif len(shards) != 1:
                continue
            result[name] = [manifest_file(f, PurePosixPath(f["rfilename"]).name) for f in files]
    else:
        # MLX repositories typically contain one quantization at the root.
        root = {f["rfilename"]: f for f in siblings if "/" not in f.get("rfilename", "")}
        if "config.json" in root and any(n.endswith(".safetensors") for n in root):
            selected = [f for n, f in root.items() if n.endswith((".json", ".safetensors", ".model", ".tiktoken", ".txt", ".jinja", ".py")) and n not in ("README.md",)]
            bits = re.search(r"(?i)(\d+)[-_]?bit", repo)
            name = "MLX-" + bits.group(1) + "bit" if bits else "MLX"
            result[name] = [manifest_file(f, f["rfilename"]) for f in selected]
    for name, files in result.items():
        component(name)
        if len({f["name"].casefold() for f in files}) != len(files):
            raise ValueError("文件名冲突：" + name)
    return dict(sorted(result.items()))


def projectors(siblings):
    """List independently selectable GGUF projectors, including repositories with no primary model."""
    files = [manifest_file(f, PurePosixPath(f["rfilename"]).name) for f in siblings
             if "mmproj" in PurePosixPath(f.get("rfilename", "")).name.lower()
             and f.get("rfilename", "").lower().endswith(".gguf")]
    if len({f["name"].casefold() for f in files}) != len(files):
        raise ValueError("视觉文件名冲突，无法安全下载到同一目录")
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
