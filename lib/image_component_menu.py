"""Interactive selection of image components, including multi-repository recipes."""
import image_components as catalog
import image_download_queue as downloads
import model_download_hf as hf
import model_download_queue as queue
from model_repository import format_size

OMNI = "chatrlabs/Qwen-Image-2.1-Uncensored-Omni-Quantized"
COMFY = "Comfy-Org/Qwen-Image-2.1"
QWEN = "Qwen/Qwen-Image-2.1"
ROLES = {"diffusion_models": "主模型", "text_encoders": "编码器", "vae": "VAE",
         "loras": "LoRA", "workflows": "工作流", "controlnet": "ControlNet",
         "model_patches": "模型补丁", "processor": "处理器"}


def _size(item):
    return format_size(sum(f["size"] for f in item["files"]))


def _choose(labels, prompt, default=None, multiple=False):
    for index, label in enumerate(labels, 1):
        print(f"  {index:2d}. {label}")
    if not labels:
        print("没有可选组件。")
        return []
    hint = "可用逗号多选，" if multiple else ""
    if default is not None:
        hint += f"回车默认 {default}，"
    while True:
        answer = input(f"{prompt}（{hint}0 返回）：").strip()
        if not answer and default is not None:
            answer = str(default)
        if answer in ("", "0"):
            return []
        fields = [part.strip() for part in answer.split(",")]
        if (multiple or len(fields) == 1) and all(
                f.isdecimal() and 1 <= int(f) <= len(labels) for f in fields):
            return list(dict.fromkeys(int(f) - 1 for f in fields))
        print("请按列表编号选择。")


def _pick(items, prompt, *, default=None, multiple=False):
    labels = [" · ".join(filter(None, (ROLES[c["role"]], c["version"], c["format"], c["name"], _size(c))))
              for c in items]
    return [items[i] for i in _choose(labels, prompt, default, multiple)]


class ComponentPicker:
    """Snapshot each Hub repository once, even when selecting multiple roles."""

    def __init__(self, base, auth):
        self.base, self.auth = base, auth
        self.sources = {}

    def source(self, repo, snapshot=None):
        repo = hf.repo_id(repo)
        if repo not in self.sources:
            revision, siblings = snapshot or hf.model_info(self.base, repo, self.auth)
            issues = []
            entries = catalog.discover(repo, siblings, issues=issues)
            print(f"组件仓库：{repo} @ {revision[:12]} · {len(entries)} 个可选组件")
            for issue in issues:
                print("  [跳过] " + issue)
            self.sources[repo] = [dict(c, repo=repo, revision=revision) for c in entries]
        return self.sources[repo]

    def add(self, repo=None):
        if repo is None:
            repos = list(self.sources)
            for index, name in enumerate(repos, 1):
                print(f"  {index}. {name}")
            raw = input("输入组件仓库链接、作者/模型或上方的仓库编号（0 返回）：").strip()
            if raw in ("", "0"):
                return []
            repo = repos[int(raw) - 1] if raw.isdecimal() and 1 <= int(raw) <= len(repos) else hf.repo_id(raw)
        items = self.source(repo)
        if not items:
            print("没有可安全识别的独立图片组件。完整模型请用指定仓库下载。")
            return []
        return _pick(items, "选择组件", multiple=True)

    def omni(self, items):
        mains = [c for c in items if c["role"] == "diffusion_models"]
        versions = sorted({c["version"] for c in mains},
                          key=lambda v: tuple(map(int, v.lstrip("v").split("."))), reverse=True)
        choice = _choose(versions, "选择 Omni 版本", 1)
        if not choice:
            return []
        version = versions[choice[0]]
        builds = [c for c in mains if c["version"] == version]
        builds.sort(key=lambda c: (not c["name"].endswith("Q4_K_M.gguf"),
                                   c["format"] != "GGUF", c["format"], c["name"]))
        print("每次选择一个主模型，已包含 Omni 主 LoRA。GGUF 需要支持 qwen_image21 的加载器。")
        default = 1 if builds[0]["name"].endswith("Q4_K_M.gguf") else None
        picked = _pick(builds, "选择主模型", default=default)
        if not picked:
            return []
        if picked[0]["format"] == "Diffusers":
            print("Diffusers 权重可单独下载。其他管线文件请按运行环境配置。")
            modes = ["仅主模型", "加上 Qwen 原版编码器、处理器和 VAE"]
            mode = _choose(modes, "选择下载范围", 1)
            if not mode:
                return []
            if mode[0] == 1:
                roles = {"text_encoders", "processor", "vae"}
                extras = [c for c in self.source(QWEN) if c["role"] in roles]
                if {c["role"] for c in extras} != roles:
                    raise ValueError("原版仓库组件不齐，可选择仅主模型或自定义组合")
                picked.extend(extras)
            return picked

        same = [c for c in items if c["version"] == version]
        options = [("35 步 · 编码器、VAE 和图像编辑/文生图工作流", 35)]
        for steps in (8, 4):
            if any(c["role"] == "loras" and f"-{steps}step-" in c["name"] for c in same):
                options.append((f"{steps} 步 · 编码器、VAE、Turbo LoRA 和可用的同版工作流", steps))
        options.extend([("基础权重 · 主模型、编码器和 VAE", 0), ("仅主模型", None)])
        mode = _choose([label for label, _ in options], "选择下载范围", 1)
        if not mode:
            return []
        steps = options[mode[0]][1]
        if steps is None:
            return picked
        companion = self.source(COMFY)
        for role, name in (("text_encoders", "qwen3vl_8b_int8_convrot.safetensors"),
                           ("vae", "qwen_image_2.1_vae_bf16.safetensors")):
            match = next((c for c in companion if c["role"] == role and c["name"] == name), None)
            if match is None:
                raise ValueError("配套仓库缺少 " + name + "，可选择仅主模型或自定义组合")
            picked.append(match)
        if steps in (8, 4):
            picked.append(next(c for c in same if c["role"] == "loras" and f"-{steps}step-" in c["name"]))
        if steps:
            workflows = [c for c in same if c["role"] == "workflows"
                         and f"-{steps}step-" in c["name"].lower()]
            if not workflows:
                print("该版本未提供对应步数的工作流，保留已选权重。")
            picked.extend(workflows)
        return picked

    def review(self, picked, ensure_aria2):
        if not picked:
            return
        identity = queue.repository_identity()
        root = queue.mounted_repository(identity)
        while picked:
            print(f"\n图片组件下载 · 保存到 {root / 'Image'}")
            plan = downloads.preview(root, identity, picked)
            for i, (c, state) in enumerate(zip(picked, plan["statuses"]), 1):
                print(f"  {i}. {ROLES[c['role']]} · {c['name']} · {_size(c)} [{state}]")
                print(f"     {c['repo']} @ {c['revision'][:12]} → {c['role']}/")
            print(f"组合总量 {format_size(plan['total'])} · 本组待传 {format_size(plan['missing'])}"
                  f" · 含其他队列 {format_size(plan['reserved'])} · 可用 {format_size(plan['free'])}")
            if any(c["role"] == "workflows" for c in picked):
                print("工作流保留作者原始 JSON。导入后请核对加载器、权重文件名和参考图片。")
            if any(c["repo"].casefold() == OMNI.casefold() and c["format"] == "GGUF" for c in picked):
                print("Omni 工作流默认使用 BF16，使用 GGUF 时请换用支持 qwen_image21 的加载器。")
            if any("convrot" in c["name"].lower() for c in picked):
                print("INT8 ConvRot 在 Mac 上依赖运行引擎支持。下载容量不代表推理峰值内存。")
            print("输入编号替换组件 · A 跨仓库添加 · D 移除 · Y 确认下载并复用已有组件 · 0 取消并返回下载菜单")
            cmd = input("请输入选项并按回车：").strip().lower()
            if cmd in ("", "0", "０", "n"):
                print("已取消本次选择，未创建下载任务。", flush=True)
                return
            if cmd == "y":
                if plan["reserved"] > plan["free"]:
                    print("外置盘空间不足，请调整组件。")
                    continue
                if plan["tasks"] and not ensure_aria2():
                    return
                main = next((c for c in picked if c["role"] == "diffusion_models"), picked[0])
                print("正在检查已有组件并保存组合记录……")
                ids = downloads.enqueue_bundle(root, identity, main["name"], picked, self.base)
                if ids:
                    print(f"{len(ids)} 个下载任务已就绪，可在下载任务管理中查看。")
                    queue.service_start()
                else:
                    print("所有组件均已通过校验，已保存组合记录。")
                return
            updated = list(picked)
            if cmd == "a":
                updated.extend(self.add())
            elif cmd == "d":
                rows = _choose([c["name"] for c in picked], "选择要从本组合移除的组件", multiple=True)
                updated = [c for i, c in enumerate(picked) if i not in rows]
            elif cmd.isdecimal() and 1 <= int(cmd) <= len(picked):
                index = int(cmd) - 1
                old = picked[index]
                choices = [c for c in self.sources[old["repo"]] if c["role"] == old["role"]
                           and c["version"] == old["version"]]
                if old["repo"] == COMFY and old["name"].startswith("qwen3vl_8b_"):
                    choices = [c for c in choices if c["name"].startswith("qwen3vl_8b_")]
                replacement = _pick(choices, "替换" + ROLES[old["role"]])
                if replacement:
                    updated[index] = replacement[0]
            else:
                print("无效操作。")
                continue
            keys = {(c["role"], c["name"].casefold()) for c in updated}
            if len(keys) != len(updated):
                print("同一目录下存在重复文件名，请重新选择。")
            else:
                picked = updated


def select_components(base, auth, ensure_aria2, repo=None, snapshot=None):
    picker = ComponentPicker(base, auth)
    if repo:
        items = picker.source(repo, snapshot)
    if repo and repo.casefold() == OMNI.casefold():
        picked = picker.omni(items)
    else:
        picked = picker.add(repo)
    picker.review(picked, ensure_aria2)
