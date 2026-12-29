"""Discover independently installable image components in a pinned Hub tree."""
import re
import unicodedata
from collections import defaultdict

import model_download_hf as hf


ROLES = frozenset({"diffusion_models", "text_encoders", "vae", "loras", "controlnet",
                   "model_patches", "workflows", "processor"})
_DIR_ROLES = {role: role for role in ROLES}
_DIR_ROLES.update({"transformer": "diffusion_models", "unet": "diffusion_models",
                   "text_encoder": "text_encoders", "comfyui_workflows": "workflows"})
_OMNI = "chatrlabs/qwen-image-2.1-uncensored-omni-quantized"
_VERSION = re.compile(r"(?:^|[/_.-])(v\d+(?:\.\d+)+)(?=$|[/_.-])", re.I)
_FAMILY = re.compile(r"(?:^|[-_.])(?:qwen[-_.]?image|flux[-_.]?[123]|sdxl|stable[-_.]diffusion|z[-_.]image)(?=$|[-_.])", re.I)
_DIFFUSERS = re.compile(r"(diffusion_pytorch_model|model)(?:-\d{5}-of-\d{5})?\.safetensors")
_NUMBERED = re.compile(r"\d+\.safetensors")
_METADATA = hf.IMAGE_METADATA | hf.TOKENIZER_FILES
_PROCESSOR = hf.TOKENIZER_FILES | {
    "added_tokens.json", "chat_template.jinja", "chat_template.json", "merges.txt",
    "preprocessor_config.json", "processor_config.json", "special_tokens_map.json",
    "tokenizer_config.json", "video_preprocessor_config.json", "vocab.json",
}


def _directory_role(parent):
    for part in reversed(parent.casefold().split("/")):
        if part in _DIR_ROLES:
            return _DIR_ROLES[part]
        if re.fullmatch(r"text_encoder_\d+", part):
            return "text_encoders"
    return ""


def _hint(label):
    """Only explicit image labels can classify a standalone weight."""
    for pattern, role in (("controlnet", "controlnet"), ("vae|ae", "vae"),
                          ("text[-_.]encoders?", "text_encoders"), ("loras?", "loras")):
        if re.search(r"(?:^|[-_.])(?:" + pattern + r")(?=$|[-_.])", label, re.I):
            return role
    return ""


def _workflow(name):
    return (name.endswith(".json") and name not in _METADATA
            and not hf.IMAGE_INDEX.fullmatch(name))


def _single_role(repo, path):
    parent, _, name = path.rpartition("/")
    role = _directory_role(parent)
    if role == "workflows" or name.endswith(".json"):
        if _workflow(name) and (role == "workflows" or "workflow" in name.casefold()):
            return "workflows"
        return ""
    if role == "processor" or not name.lower().endswith((".gguf", ".safetensors")):
        return ""
    kind = hf.gguf_role(path)
    if kind in ("visual", "auxiliary"):
        return ""
    if name.lower().endswith(".gguf"):
        if kind == "image" or role in ("diffusion_models", "text_encoders", "controlnet"):
            return role or "diffusion_models"
        return ""
    if _DIFFUSERS.fullmatch(name) or _NUMBERED.fullmatch(name) or name == "adapter_model.safetensors":
        return ""
    if role:
        return role
    if name.casefold().startswith("chatrlabs-omni-turbo-"):
        return "loras"
    model = repo.rsplit("/", 1)[-1]
    hint = _hint(name) or _hint(model)
    family = _FAMILY.search(name) or _FAMILY.search(model)
    if hint in ("vae", "controlnet") or (hint and (family or "comfy" in name.casefold())):
        return hint
    return "diffusion_models" if family else ""


def _diffusers_role(repo, parent, name):
    match = _DIFFUSERS.fullmatch(name)
    if not match:
        return ""
    role = _directory_role(parent)
    if match[1] == "model":
        return role if role == "text_encoders" else ""
    hint = _hint(parent.rsplit("/", 1)[-1]) or _hint(repo.rsplit("/", 1)[-1])
    return role or hint or "diffusion_models"


def is_component_repo(repo, siblings):
    """Detect the layout from paths alone, without rerouting complete pipelines or LLMs."""
    paths = [item["rfilename"] for item in siblings]
    roots = {path.partition("/")[0] for path in paths}
    if hf._image_layout(roots.__contains__):
        return False
    if "config.json" in roots and any(name.startswith("model") and name.endswith(".safetensors")
                                      for name in roots):
        return False
    found = False
    for path in paths:
        parent, _, name = path.rpartition("/")
        role = _single_role(repo, path)
        if not role and hf.is_main_gguf(path):
            return False
        if role or _diffusers_role(repo, parent, name):
            found = True
    return found


def _validate_names(role, names, parent):
    if role == "processor":
        if not names <= _PROCESSOR or not (names & (hf.TOKENIZER_FILES | {
                "preprocessor_config.json", "processor_config.json"}) or {"vocab.json", "merges.txt"} <= names):
            raise ValueError("processor 缺少必要文件或包含不支持的文件")
        return
    if role == "workflows":
        if len(names) != 1 or not _workflow(next(iter(names))):
            raise ValueError("工作流仅支持单个 JSON 文件")
        return
    if len(names) == 1:
        name = next(iter(names))
        path = parent + "/" + name if parent else name
        if name.lower().endswith(".gguf"):
            if _single_role("", path) != role or hf.SHARD.search(name):
                raise ValueError("非独立图片 GGUF 权重")
        elif (not name.lower().endswith(".safetensors") or _DIFFUSERS.fullmatch(name) or _NUMBERED.fullmatch(name)
              or hf.IMAGE_SHARD.fullmatch(name) or name == "adapter_model.safetensors"
              or hf.gguf_role(path) in ("visual", "auxiliary")):
            raise ValueError("非独立图片 Safetensors 权重")
        return
    if role not in ("diffusion_models", "text_encoders", "vae", "controlnet") or "config.json" not in names:
        raise ValueError("Diffusers 组件缺少配置或包含无关文件")
    if role == "text_encoders":
        names = names - {"generation_config.json"}
    stem = "model" if role == "text_encoders" else "diffusion_pytorch_model"
    if names == {"config.json", stem + ".safetensors"}:
        return
    count = len(names) - 2
    expected = {"config.json", stem + ".safetensors.index.json"}
    expected.update(f"{stem}-{i:05d}-of-{count:05d}.safetensors" for i in range(1, count + 1))
    if count <= 0 or names != expected:
        raise ValueError("Diffusers 组件权重或分片索引不完整")


def validate_component(role, files):
    """Recheck serialized tasks. A component is always a single, flat directory."""
    if not isinstance(role, str) or role not in ROLES or not isinstance(files, (list, tuple)) or not files:
        raise ValueError("非法图片组件类型或空清单")
    parent = None
    seen, names = set(), set()
    for item in files:
        if not isinstance(item, dict):
            raise ValueError("图片组件文件记录无效")
        remote = hf.relative_name(item.get("remote"))
        name = hf.relative_name(item.get("name"))
        directory, _, basename = remote.rpartition("/")
        if name != basename or (parent is not None and directory != parent):
            raise ValueError("图片组件必须保留同一目录中的原始文件名")
        parent = directory
        expected = _directory_role(directory)
        if expected and role != expected:
            raise ValueError("图片组件类型与目录不符")
        key = unicodedata.normalize("NFC", name.casefold())
        if key in seen:
            raise ValueError("图片组件文件名冲突：" + name)
        seen.add(key)
        names.add(name)
        if type(item.get("size")) is not int or item["size"] <= 0:
            raise ValueError("图片组件文件大小无效：" + name)
        for field, length in (("sha256", 64), ("git_blob", 40)):
            digest = item.get(field, "")
            if not isinstance(digest, str) or (digest and (len(digest) != length or not re.fullmatch("[0-9a-f]+", digest))):
                raise ValueError("图片组件文件摘要无效：" + field)
        if bool(item.get("sha256")) == bool(item.get("git_blob")):
            raise ValueError("图片组件文件摘要缺失或冲突：" + name)
    _validate_names(role, names, parent)


def _candidates(repo, siblings):
    directories = defaultdict(list)
    for item in siblings:
        parent, _, name = item["rfilename"].rpartition("/")
        directories[parent].append((name, item))
    for parent, children in sorted(directories.items()):
        parent_role = _directory_role(parent)
        if parent_role == "processor":
            entries = [f for name, f in children if name in _PROCESSOR]
            if entries:
                yield "processor", parent, "Diffusers", entries
            continue
        weights = []
        role = ""
        for name, item in children:
            path = item["rfilename"]
            if (name == "config.json" or (parent_role == "text_encoders" and name == "generation_config.json")
                    or name in ("model.safetensors.index.json", "diffusion_pytorch_model.safetensors.index.json")):
                weights.append(item)
                continue
            group = _diffusers_role(repo, parent, name)
            if group:
                weights.append(item)
                role = group
                continue
            single = _single_role(repo, path)
            if single:
                fmt = "GGUF" if name.lower().endswith(".gguf") else "ComfyUI"
                yield single, path, fmt, [item]
        if role:
            yield role, parent, "Diffusers", weights


def discover(repo, siblings, *, issues=None):
    """Return validated choices. Optionally collect per-choice errors and keep valid siblings."""
    repo = hf.repo_id(repo)
    # MFLUX numbers tensors within whole-pipeline checkpoints. They are not
    # independent ComfyUI files, even when stored under e.g. vae/.
    if any(re.fullmatch(r"(?:transformer|text_encoder|vae)/\d+\.safetensors", f["rfilename"])
           for f in siblings):
        return []
    found = []
    for role, path, fmt, items in _candidates(repo, siblings):
        try:
            name = hf.relative_name(path or repo.split("/")[1]).rsplit("/", 1)[-1]
            files = []
            for item in sorted(items, key=lambda entry: entry["rfilename"]):
                source = hf.relative_name(item["rfilename"])
                record = hf.manifest_file(item, source, image=True)
                record["name"] = source.rsplit("/", 1)[-1]
                files.append(record)
            validate_component(role, files)
            if len(files) == 1:
                name = files[0]["name"]
            version = _VERSION.search(path)
            default = "v0.1" if repo.casefold() == _OMNI else ""
            found.append({"role": role, "name": name, "version": version[1].lower() if version else default,
                          "format": fmt, "files": files})
        except (TypeError, ValueError) as exc:
            message = f"{path or repo!r}：{exc}"
            if issues is None:
                raise ValueError(message) from exc
            issues.append(message)
    return sorted(found, key=lambda row: (row["role"], row["version"], row["name"], row["files"][0]["remote"]))
