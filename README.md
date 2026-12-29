# TTYTools

A lightweight macOS command-line toolbox.

## Requirements

- macOS 14 or later
- Apple Silicon (arm64) for the hardware monitor
- [Homebrew](https://brew.sh/)
- [macmon](https://github.com/vladkens/macmon) for the system monitor
- Xcode Command Line Tools for compiling the optional GPU fan controller

Install the monitor dependency:

```bash
brew install macmon
```

## Run

```bash
git clone https://github.com/CiBeDerORG/TTYTools.git
cd TTYTools
./ttytools
```

## Splash launcher

The launcher starts Splash in the background by default, so closing the terminal or SSH session does not stop the model server.

```bash
./start-splash.sh                         # interactive setup, then start in background
./start-splash.sh --foreground            # keep the terminal attached and show live logs
./start-splash.sh --logs                  # follow the latest background log (default port 8000)
./start-splash.sh --logs --port 8001       # follow logs for another port
./start-splash.sh --status --port 8000    # inspect startup/readiness
./start-splash.sh --stop --port 8000      # stop the background server
./start-splash.sh --gpu-memory 24         # interactive setup, GPU limit set to 24 GiB
./start-splash.sh --model-dir /models/Qwen4 # launch an explicit local model path
./start-splash.sh -y --gpu-memory 23      # non-interactive setup, GPU limit set to 23 GiB
```

The GPU limit accepts 17–24 GiB; the default is 23 GiB in both interactive and saved-default startup. The limit is not preallocated memory. On a 24 GB unified-memory Mac, choosing 24 GiB can leave little practical headroom for macOS and other processes, so monitor memory pressure.

Background logs are stored in `~/Library/Logs/TTYTools/splash-<port>.log`. Use `--foreground` when you want the original interactive, live-log behavior.

## Menu

- **1. System monitor** — opens macmon's live terminal monitor for memory, CPU/GPU activity, CPU/GPU temperatures, and fan RPM.
- **2. Model management** — **1. Model publishing**, **2. Model downloading**, **3. Model repository**, **4. Splash service management**, **[5. MFLUX service management](#mflux-service-management)** and **[6. Headless ComfyUI](#headless-comfyui)**.
- **3. System tools**
  - **1. AI Lite Mode** — manage third-party LaunchAgents, group Siri/AirDrop/FaceTime/iCloud controls in one Apple Services submenu, fully disable FaceTime media services, stop Spotlight indexing on a selected external model volume, inspect memory pressure, and restore TTYTools-managed changes.
  - **2. GPU fan control** — run a background GPU-temperature fan curve with nine editable points from 20°C to 100°C. CPU/GPU thermal sensors remain active as an independent emergency full-speed override.
  - **3. Disk space analysis** — inspect internal/external disks, configured model libraries, Splash model cache and custom folders using ncdu with confirmed file deletion.
- **9. Update toolbox** — fast-forward `main` from `origin` in the real installation directory, including when launched through a symlink. Restart the toolbox after a successful update. No forced reset or branch switching.
- **0. Exit**

## Disk space analysis

**3. System tools → 3. Disk space analysis** uses [ncdu](https://dev.yorhel.nl/ncdu), with an optional Homebrew installation prompt (`brew install ncdu`). Select the internal data volume, a mounted external disk, the configured internal/external model repository, the Splash model cache, or a custom absolute directory. External model repository analysis reuses the existing volume UUID and mount logic.

Scans use `--ignore-config -x --enable-delete --confirm-delete --disable-shell` so they stay on the selected filesystem, support deletion with confirmation, and cannot spawn a shell. Press `d` to delete a selected file or directory permanently (not via Trash). ncdu does not perform TTYTools model backup or running-process safety checks. Administrator scans also enable deletion with elevated privileges; use caution. When supported by the installed ncdu release, eight scanner threads are enabled. Older releases omit the thread argument. Internal data-volume scans offer optional administrator privileges; macOS Full Disk Access may still be needed. The tool does not request administrative privileges for other directory scans. Press `q` to return to the menu.

Disk analysis option **7. Cache cleanup** starts with **1. Clean all**, which confirms once and sequentially processes Homebrew, Xet, pip, npm, uv, pnpm, Go and Easy logs, showing completed-step progress, current operation, elapsed time, skip/failure reasons and measured home-volume free-space change. Missing tools and failed operations do not stop the remaining steps; Ctrl+C stops the batch. Hub model/data repositories, Maven/Gradle, Docker logs, Splash cache and Trash are excluded from the batch. Individual entries provide separate, confirmed cleanup for Homebrew download archives, Hugging Face Xet transfer cache, individual Hub repositories via the installed `hf cache` CLI, pip, npm, uv, pnpm and Go. It shows allocated size before cleanup, uses tool-specific cache paths, rejects symlinks, protected model libraries and custom paths outside known user cache roots, and reports actual available-space changes. Hub repositories may contain actual model weights and datasets: choose a numbered repository, review the CLI dry run and confirm deletion. Maven and Gradle are inspection-only. No package manager is installed automatically by cleanup. Stop relevant downloads/builds before cleaning.

The **Easy project logs** entry recognizes current-user EasyHostAgent stdout/stderr under `~/Library/Application Support/EasyHostAgent`, and known deployment lifecycle/update log files under `$SOFTWARE_ROOT/deploy/state` (default `/opt/software`). Select individual logs or all, then confirm; files are truncated in place without restarting the agent, and busy deployment logs are skipped. Symlinks and hardlinked logs are rejected. Docker-managed EasyNetTopo logs are not modified; use Docker-supported logging configuration for rotation. Application databases, credentials and deployment state are not cleanup targets.

Disk analysis option **9. Empty Trash** permanently removes the contents of the current user's `~/.Trash` after displaying allocated size and receiving `[y/N]` confirmation. It retains the Trash directory, does not follow symlinks, does not clear other mounted disks' `.Trashes`, and requires no ncdu installation. It reports the change in available disk space and any items that could not be removed. macOS may require Full Disk Access; the operation does not automatically elevate privileges. APFS snapshots or shared blocks can reduce actual recovered space.

## Model publishing

Open **2. 模型管理 → 1. 模型发布** and choose one of the following options.

| Menu item | Action |
| --- | --- |
| **1. 语言模型** | Select a GGUF or MLX language model and launch Splash. GGUF projectors stay with their language model. |
| **2. 视觉模型** | Select a [complete MFLUX model](#complete-mflux-downloads) and precision. TTYTools copies an external selection into the local library, starts or reuses [MFLUX](#mflux-service-management), and checks that the service found the selected local path. You can submit a generation or editing job immediately. Weights load when inference begins. |
| **3. 模型卸载** | Choose a local copy from the combined list labeled 语言模型 or 视觉模型. TTYTools keeps the external original and blocks removal while the model is in use or has queued MFLUX jobs. |

Uninstall frees local disk space. The MFLUX service can still use the external copy while its drive is mounted. Shared Omni components stay in the external component library.

Model management uses the same directory layout for both the external repository and local model library:

```text
<root>/
  <author>/
    <model>/
      <quantization>/
        model.gguf (or GGUF shards, MLX files or MFLUX component folders)
```

When publishing starts Splash, the launcher searches for `mmproj` beside the local GGUF, in its model directory, and in the matching configured external repository quantization. It ignores stale Splash.app projector paths and asks for an explicit local `mmproj` path when no unique projector can be found (or use `./start-splash.sh --mmproj /absolute/path/mmproj.gguf`). If none is supplied for a GGUF model, it starts in text-only mode. In SSH auto mode (`-y`), an unreadable login Keychain now prompts for the existing Splash API Key without echoing or saving it; unattended runs still stop with a clear error. The same manually entered key may be needed again until Keychain access is restored. If authentication was disabled on a previous loopback-only run, network listening still requires a nonempty key; an interactive terminal can enter it manually.

The local model library defaults to `~/AI/models/`. Repository submenu option **4** lets you select the default or a custom absolute directory; the path is stored in `~/.config/ttytools/model-local.path`. Switching directories does not migrate existing data. The local and external roots must not overlap.

The external repository defaults to `/Volumes/爱国者1T/models` when selected through Model repository → **3. Set/change external repository** → **1. Default**. Option **2** in the repository path selection dialog accepts a custom existing folder. The saved path is read from `~/.config/ttytools/model-repository.path` when publishing; if the saved external volume is not mounted, TTYTools discovers it with `diskutil` and attempts to mount it. The volume UUID and relative repository path are saved in `model-repository.volume.json` so subsequent mounts can follow the originally selected disk even when its mount point changes. Legacy path-only configurations are upgraded on successful access.

Each publishing menu combines the local and external libraries and lists usable local models first. A complete local model can start even if the external disk is unavailable. When copies differ, the menu lists missing files and offers repair or replacement. Replacement requires a complete external source, explicit confirmation and an idle model. TTYTools reserves disk space and verifies the new copy in a hidden staging directory under a per-model lock. Selecting the same quantization again resumes an interrupted rsync copy. A replacement retains a recoverable backup until the new copy is in place. External originals remain untouched.

For language models, a directory containing only projector files can supply missing files for an existing GGUF model. TTYTools skips projectors already present and requires the full model for replacement. It passes the selected local target to `start-splash.sh --model-dir PATH` with either interactive or saved-default startup settings.

Uninstall removes only the selected local quantization when an intact matching external copy exists, after checking for running processes, displaying its full relative path and obtaining y/n confirmation, and comparing the actual file contents before deletion. Model management → Splash service management → **6. Clean Splash cache** explicitly clears the contents of `~/Library/Application Support/Splash/models` after showing the estimated allocated size, verifying the configured model repositories do not overlap, requiring `[y/N]` confirmation, stopping identifiable Splash.app and inference processes (SIGTERM followed by SIGKILL if needed), and verifying that no Splash processes or cache file holders remain. It never follows symlinks or deletes configured model repositories, runtime logs, preferences, or credentials. Cached models may need to be downloaded again. Existing saved repository paths are preserved when the default changes; select the default again to change a previously saved path. Splash CLI upgrades use Homebrew when the `splash` formula is installed; Splash.app upgrades use the `splash-app` cask when present.

### Headless SMB sharing

The model repository submenu includes **5. SMB network sharing**. It uses macOS built-in `sharing`, `launchctl`, `pwpolicy`, `dscl`, and `smbutil`; no Samba package, desktop session, or GUI is required for creating/removing the share point and managing the `smbd` launchd service. The share is limited to the configured model repository, guest access is disabled, and read-only is the default. Read/write mode is available but remains subject to the mounted volume's filesystem ownership and ACLs.

The SMB share definition is stored in `~/.config/ttytools/model-smb-share.json` with mode `0600`; it contains no password. Disabling the feature removes only the share point whose record name and path both match the TTYTools configuration. It deliberately leaves the global SMB daemon enabled so other macOS shares are not disrupted. The configured external volume must be mounted before enabling the share.

For headless account setup, menu item **6. Initialize / check Mac SMB authentication** offers an explicit opt-in flow: it enables the legacy `SMB-NT` password-hash type through `pwpolicy`, then invokes `dscl` without a password argument so macOS prompts directly in the terminal. The user must re-enter the existing Mac account password as the password to apply; the secret is never passed in argv or saved by TTYTools. This legacy hash setup is not documented as a supported Apple automation API and must be validated on the target macOS release. Apple warns that Windows file-sharing passwords may be stored less securely; use this only on a trusted LAN. If the local macOS release rejects the legacy command, TTYTools reports the failure rather than attempting undocumented database edits.

After setup, use menu item **7. Test local SMB login** to validate the current account against the local SMB server. Windows connects using `\\<Mac-LAN-IP>\\<share-name>` and the Mac account credentials. TTYTools never opens firewall ports or configures router port forwarding.

## Model downloading (aria2)

Open **2. Model management → 2. Model downloading**. Choose **1. 语言模型下载** for GGUF and MLX language models or **2. 视觉模型下载** for image generation and editing. Both menus offer Hugging Face search (1) and repository URLs or IDs (2).

Open **下载任务管理** from **1. 语言模型下载 → 5** or **2. 视觉模型下载 → 6** to pause, resume, retry or cancel downloads in the shared queue. The header shows total, used and available space on the download repository’s drive, even when the queue is empty. Press **R** to refresh.

From the model downloading menu, open **3. aria2 服务管理**. Choose **1** to install or start aria2 and **5. 下载配置** to manage the download source, concurrency, rate limit, RPC port and Hugging Face token.

Under **2. 视觉模型下载**, recommended models (3) offers complete MFLUX downloads and a guided Omni selection. Custom combinations (4) and shared component management (5) work with individual image components.

### Shared components and Omni

Paste the [ChatR Labs Omni repository URL](https://huggingface.co/chatrlabs/Qwen-Image-2.1-Uncensored-Omni-Quantized/tree/main) or use **2 → 3 → 6** from the download menu. Choose a release, **one** transformer and a download mode. The defaults are v0.2, Q4_K_M and 35 steps. The standard ComfyUI selection adds the Qwen3-VL INT8 ConvRot encoder and BF16 VAE from [Comfy-Org](https://huggingface.co/Comfy-Org/Qwen-Image-2.1), plus the matching text-to-image and editing workflow JSON files. The v0.2 4-step and 8-step modes each add their own Turbo LoRA. The main Omni adapter is already merged. Weights-only and transformer-only downloads are available. Diffusers builds offer an optional encoder, processor and VAE from the original [Qwen repository](https://huggingface.co/Qwen/Qwen-Image-2.1).

At the preview, enter a row number to replace a component, **A** to add from another repository, **D** to remove from this selection, **Y** to confirm, or **0** to leave without queuing. The preview includes each source revision, file sizes, shared tasks and disk reservations. Custom combinations can mix incompatible components. Check the selected loader, encoder, sampling steps and adapter before inference. The supplied workflows keep their original JSON and may refer to BF16 filenames and a sample input. Select the actual weights and your own input in ComfyUI. GGUF requires a loader that recognizes `qwen_image21`. INT8 ConvRot support varies by backend.

Each missing component becomes one resumable aria2 task. Verified files are shared across combinations. A second selection of the same pinned component reuses its existing task. A conflicting file or incomplete component directory stops the import without overwriting data. The component library lives in `<external-repository>/Image/` with role folders such as `diffusion_models/`, `text_encoders/`, `vae/`, `loras/` and `workflows/`. The `manifests/` directory records confirmed selections, including pending ones. **2 → 5** lists file status, reference counts and disk usage, verifies hashes on request and can requeue missing components from the pinned revisions. Deleting a download task leaves shared files and combination records intact. These files are excluded from Splash launch and draft discovery.

#### Omni v0.2 INT8 ConvRot in the ComfyUI browser

Open [ComfyUI](#headless-comfyui) and drag either canvas JSON onto the page. Save it with **Ctrl+S** to reopen it from **Workflows** (`W`). These examples use built-in nodes and the [Omni v0.2 standard settings](https://huggingface.co/chatrlabs/Qwen-Image-2.1-Uncensored-Omni-Quantized) of 35 steps, CFG 5, `er_sde` and `simple`. Choose the **INT8 ConvRot** transformer when downloading this combination.

| Workflow | To run |
| --- | --- |
| [Text to image](workflows/Qwen-Omni-INT8-T2I.json) | Replace the text in the upper prompt field and click **Run**. Width and height start at 512 and can be changed in multiples of 32. |
| [Reference image editing](workflows/Qwen-Omni-INT8-Edit.json) | Upload a reference image, describe the change in the upper prompt field and click **Run**. Output follows the input aspect ratio within 1:4 to 4:1, rounded to multiples of 32 at about 512 × 512 pixels. |

Both canvases select `qwen-image-2.1-omni-v0.2-INT8-ConvRot-comfy.safetensors`, `qwen3vl_8b_int8_convrot.safetensors` and `qwen_image_2.1_vae_bf16.safetensors`. TTYTools saves the results in `~/AI/outputs/comfyui/Qwen-Omni/` on the Mac. For terminal submission, export the canvas in API format first.

### Complete MFLUX downloads

Use **2 → 3 → 1–5** from the download menu. Select a model and a precision, then review the file count, download size, available disk space and destination before confirming. Enter accepts the default precision. The shortcuts use these [mflux-community](https://huggingface.co/mflux-community) repositories with Q3, Q4, Q5, Q6, Q8 or BF16 weights.

| Model | Default | Default repository |
| --- | --- | --- |
| FLUX.2 Klein 4B | Q8 | `mflux-community/flux2-klein-4b-mflux-q8` |
| FLUX.2 Klein 9B | Q6 | `mflux-community/flux2-klein-9b-mflux-q6` |
| FLUX 3 Image Klein | Q8 | `mflux-community/flux-3-image-klein-mflux-q8` |
| Qwen-Image 2.1 | Q6 | `mflux-community/qwen-image-2-1-mflux-q6` |
| Qwen-Image 2.1 Turbo | Q6 | `mflux-community/qwen-image-2-1-turbo-mflux-q6` |

Search and direct repository URLs also recognize compatible multi-component Safetensors pipelines. A single task preserves component paths such as `transformer/0.safetensors` and `vae/0.safetensors`, along with the text encoder, tokenizer, configuration and shard indexes. Remote scripts, pickle weights and sample images are skipped. The displayed size measures files on disk. Memory requirements depend on the inference engine and image settings.

Resume or retry under **2. 视觉模型下载 → 6. 下载任务管理**. Image tasks verify the pinned files and indexes before moving the complete directory into `<external-repository>/<author>/<model>/IMAGE-Q8/` (or the detected precision, with `IMAGE` for unspecified precision). An already verified copy is reused. A conflicting or incomplete final directory is left untouched for manual review. Repository management can list, check and copy these models. The Splash launch menu skips them and their text encoders. Image generation requires a separate compatible engine. GGUF vision projectors (`mmproj`) remain available via the primary model's download options.

### MFLUX service management

On an Apple Silicon Mac, open **2. 模型管理 → 5. MFLUX 服务管理**. TTYTools runs a local HTTP adapter for the [MFLUX command-line tools](https://github.com/mflux-community/mflux/blob/v.0.25.0/pyproject.toml#L89-L145) at **`http://127.0.0.1:8001`**. Splash keeps its own port and lifecycle. If another process owns 8001, startup reports a conflict and leaves it alone.

1. Choose **5. 安装 / 升级 MFLUX** for an isolated Python 3.13 environment under `~/.local/share/ttytools/mflux`. The menu offers to install `uv` via Homebrew if needed. Existing MFLUX commands on PATH or in `~/.local/bin` also work. Stop the service before upgrading.
2. Download a [complete model](#complete-mflux-downloads) from **模型下载 → 视觉模型下载 → 推荐模型下载 → 1–5**. The service checks the configured internal library first, then the mounted external repository. With external volumes it verifies the saved volume identity. Incomplete downloads, standalone components and Omni GGUF combinations are excluded.
3. Choose **1. 启动 MFLUX**, then **6. 提交任务**. Enter your prompt. For text-to-image, press Enter at the first reference image prompt. For editing, enter one existing image file per line (e.g. `~/Pictures/portrait.jpg`) and press Enter on a blank line to finish. You can correct an invalid path without retyping the prompt. Default size is 768×1024. Each task uses one seed and `--low-ram`. The adapter runs the CLI offline with a local model path and waits for the process to exit before starting the next job. Release other memory-intensive models yourself before running large jobs. One job can still exceed available memory.
4. **3. 查看运行状态 / 任务结果** lists the current job, up to eight waiting jobs and the last twelve results. PNG files are saved under `~/AI/outputs/mflux/`. **4. 实时查看日志** follows `~/Library/Logs/TTYTools/mflux.log`. Ctrl+C ends the log view.
5. **2. 停止 MFLUX** and **7. 重启 MFLUX** ask for confirmation before interrupting inference and dropping waiting jobs. The queue is in memory. Existing output files are retained. Closing the menu leaves the service running. It does not start automatically after a reboot.

For scripts, send a bearer token from `~/.config/ttytools/mflux/token` (mode 0600, renewed each start). This is a TTYTools API. `GET /models` lists usable IDs, `POST /jobs` returns HTTP 202 and a job ID, and `GET /status` lists jobs with their state and output path. `POST /stop` immediately requests shutdown. Use the exact ID returned by `/models`. Optional job fields are `images` (local file paths), `seed`, `width` and `height` (multiples of 32 from 256 through 2048).

```bash
api=http://127.0.0.1:8001
auth="Authorization: Bearer $(cat "$HOME/.config/ttytools/mflux/token")"
curl -sS -H "$auth" "$api/models"
curl -sS -H "$auth" -H 'Content-Type: application/json' \
  -d '{"model":"flux-3-image-klein-mflux-q8","prompt":"A lighthouse at dusk","seed":42}' "$api/jobs"
curl -sS -H "$auth" "$api/status"
```

### DeepSeek Harness (DSH) on another computer

The management API above stays on the Mac. To [add a custom model provider in DSH](https://github.com/deepseek-ai/deepseek-harness/blob/master/docs/user/guide/providers.md), enable a separate listener on the Mac’s private IPv4 address. Any device that can reach that address can list models and submit jobs with the correct API key. There is no client IP allowlist. HTTP carries the key, messages and images without encryption. Use a trusted LAN and keep port 8001 off the public internet.

1. Update TTYTools with **9. 更新工具箱**. If MFLUX is running an older version, wait for all jobs to finish and use **2. 模型管理 → 5. MFLUX 服务管理 → 7. 重启 MFLUX** once.
2. Under **MFLUX 服务管理 → 8. DSH 局域网接入 → 1**, confirm the Mac’s LAN address and enable access. Enter a dedicated API key at the hidden prompt. On first use, pressing Enter generates a random key and displays it once. Use a different key from Splash and the local management token.
3. In DSH, choose **自定义模型 API** and **OpenAI Chat Completions**. Use a provider ID such as `flux`, the displayed URL (`http://<Mac-IP>:8001/v1`) and the same key. Click **获取可用模型**, select a complete model such as `flux-3-image-klein-mflux-q8` and save. If the list is empty, check the download state and the mounted model repository.
4. Select that model in a new chat and send **画图：黄昏海边的灯塔**. The reply links to a progress page that refreshes until the PNG is ready. Anyone with that private link and network access can view that single result for up to one hour without entering the key again. Keep it private. Rotating the key, disabling access or restarting MFLUX invalidates the link. The PNG stays in `~/AI/outputs/mflux/`.

The adapter implements model discovery and text-to-image submission via `/v1/models` and `/v1/chat/completions` (also accepted without `/v1`). It sends only the latest explicit `画图：` or `/draw ` command to the serial queue. Ordinary messages return usage help. Keep a language model as your usual chat and auxiliary model. For reference image editing, use MFLUX menu option **6** on the Mac.

The listener is off by default. TTYTools saves the Mac’s address and a salted key verifier in `~/.config/ttytools/mflux/dsh.json` (mode 0600). The setting survives service restarts. Use **8 → 1** to change the key or press Enter to keep it, **8 → 2** to see connection instructions and **8 → 3** to disable access and revoke the key. If the Mac’s address changes, disable and re-enable access. The DSH key cannot call the private management endpoints.

### Headless ComfyUI

Open **2. 模型管理 → 6. ComfyUI 服务管理（纯后台）** from a Mac terminal or an SSH session. TTYTools runs the [official ComfyUI source release](https://github.com/Comfy-Org/ComfyUI/releases/latest) in the background with `--listen 0.0.0.0 --port 8188 --disable-auto-launch --cache-none`. The toolbox uses `127.0.0.1:8188` for local queue and workflow requests.

**Windows browser access** — Open `http://<Mac-LAN-IP>:8188/` on the same network. Option **3** shows the Mac’s address when available from SSH. After updating an existing installation, let all workflows finish and choose **7. 重启 ComfyUI** once to apply the new listen address. The Web UI and API accept connections on every IPv4 interface without an API key. Anyone who can reach the port can submit workflows. Use a trusted network and keep port 8188 off the public internet.

1. Choose **5. 安装 / 升级**. This installs the latest official stable tag and a separate uv Python 3.12 environment in `~/.local/share/ttytools/comfyui/`. Stop ComfyUI before upgrading. Model weights and custom nodes are separate downloads.
2. Choose **1. 启动** and **3. 查看运行状态**. The first start can take time. **4** follows `~/Library/Logs/TTYTools/comfyui.log`. Ctrl+C stops following the log. **2** stops the managed process and **7** restarts it after confirmation. The service does not start on reboot.
3. Put reference files under `~/AI/inputs/comfyui/`. Choose **6. 提交工作流** and enter the path of a trusted API-format JSON on the Mac. **8** shows the queue and the last ten results while the server is running. Saved images remain under `~/AI/outputs/comfyui/` after shutdown. To verify this without a model, put a PNG named `test.png` in the input folder and submit a file containing the graph below.

```json
{
  "1": {"class_type": "LoadImage", "inputs": {"image": "test.png"}},
  "2": {"class_type": "SaveImage", "inputs": {"images": ["1", 0], "filename_prefix": "ttytools-test"}}
}
```

The native [ComfyUI API](https://docs.comfy.org/development/comfyui-server/comms_routes) accepts API graphs at `POST /prompt`. Its format differs from the canvas JSON included with Omni. You can export a compatible graph on another machine with **Export (API)**. Match the loader, weights and input filenames to your Mac. At startup TTYTools adds the shared `Image/` model directories from configured libraries, including verified mounted external disks. Restart after changing libraries. GGUF workflows require an appropriate loader. The installer does not add third-party plugins.

**Serial execution with MFLUX** — If an older MFLUX service is already running when you update TTYTools, finish its jobs and restart it once from **模型管理 → 5 → 7**. The lightweight MFLUX API on port 8001 can stay up. ComfyUI waits for the current MFLUX batch before launching. If MFLUX receives a job while ComfyUI is running, the job stays queued. ComfyUI finishes its queue and exits after two seconds of confirmed idle time. Only then can MFLUX run. If the queue cannot be read, the service keeps waiting. Start ComfyUI again when needed. Native API clients should finish submitting their batch before switching engines. The shared lock covers TTYTools services for the same user. Separately started servers and Splash are outside this lock.

### GGUF and MLX language models

The destination is the external repository configured in Model management → **3. Model repository**. Downloads require a mounted, verified external disk under `/Volumes`. Each task pins the selected Hub commit SHA, records the volume UUID, groups all GGUF shards of one quantization (or a root-level MLX checkpoint), and preserves original filenames. Discovery cross-checks the pinned recursive Hub tree (including pagination), groups files by their complete remote stem, and retains custom names and variant suffixes such as AD, Quality, NoMTP and v2. Distinct stems are never merged; name collisions receive deterministic unique identifiers. Incomplete or invalid groups are reported rather than silently discarded. The menu prints file/group counts and records discovery diagnostics in model-workflow.log. An existing directory or task is reused only when its manifest matches; no existing directory or pending task is renamed. Mirrors without the tree API fall back with an explicit completeness warning. Choose per quantization whether to download the primary model only, one or more `mmproj` vision files only, or both (the default when vision files exist). Multiple projectors are listed individually; same-name projectors from distinct remote paths receive deterministic unique filenames rather than blocking the primary model download. A vision-only repository can be assigned a quantization directory name. Downloads of missing files merge into an existing matching external quantization directory without overwriting conflicting files.

Data is written to `<repository>/.ttytools-downloads/<task-id>/` and promoted to `<repository>/<author>/<model>/<quantization>/` only after expected files, sizes, available hashes and model structure pass verification. Existing files are never overwritten; a task may add verified missing files to an existing destination. Filename conflicts stop that task for manual review. Partial downloads are not visible to the publishing menu. The worker uses disk UUID checks and directory descriptors to avoid creating a substitute mount directory; avoid forcibly ejecting an active disk. If the disk is unavailable, the task waits or can be retried after reconnection.

The downloader prefers the LaunchAgent `org.cibeder.ttytools.model-download` in the GUI user domain when available, then tries the user domain. Only if neither succeeds does it report the launchd diagnostics and fall back to a detached current-user worker with no controlling terminal. In aria2 service management, option 4 explicitly starts LaunchAgent or switches an active SSH worker to LaunchAgent after waking the Mac or logging in. The handoff requests cooperative shutdown, waits for the worker lock to be released and resumes the same tasks from their saved partial files; adding or resuming tasks does not interrupt an already running worker. If neither launchd user domain is reachable, it keeps an active SSH worker running without interruption. If LaunchAgent registration still fails after handoff, it restores SSH background mode once it confirms that no launchd worker remains. The same queue lock prevents duplicate workers in either mode. The service menu reports the actual worker state and supports cooperative stopping without deleting task manifests or partial files. The detached mode does not automatically restart after a Mac reboot; start the service again to resume. Actual SSH logout survival and removable-volume access are subject to macOS session and privacy policy. It processes one quantization task at a time, with up to three concurrent files by default and 16 connections per file. aria2 RPC is loopback-only, protected by a random secret; the configured port defaults to 6800. Resume uses durable task manifests and aria2's per-file .aria2 control files rather than a shared session file. Cancellation preserves partial data; use retry or reselect the quantization to resume it. Pause/cancel requests remain transitional until the worker finishes stopping. Task management supports live progress (`L`) and batch disk-space preflight. Task option 5 permanently deletes the selected task record and its hidden staging directory, including partial files and aria2 resume files; it automatically cancels an active task and waits for its writer to stop. Published models and other tasks are left alone. If the external disk is unavailable or the worker has not stopped, the record remains available for retrying deletion. The service can be stopped explicitly; queued tasks and partial downloads are retained. Menu 9 requests graceful reload of either download-worker mode only when the toolbox commit changes; an already up-to-date check leaves the worker alone. The running Splash instance is not affected.

Settings and task manifests live in `~/.config/ttytools/aria2/` and service logs in `~/Library/Logs/TTYTools/aria2.log`, with structured workflow events also written to the size-rotated `model-workflow.log`. Optional Hugging Face credentials are stored in macOS Keychain, used only for the official endpoint; HTTPS mirrors are configurable without forwarding those credentials. Configuration changes apply to the next task. Real Mac LaunchAgent, disk mounting, Keychain and gated-repository downloads require on-device validation.

## GPU fan control

**3. System tools → 2. GPU fan control** builds a local AppleSMC controller on the Mac and installs an opt-in LaunchDaemon. The normal fan curve is driven only by detected GPU temperature sensors (Tg**), with editable speed percentages at 20, 30, 40, 50, 60, 70, 80, 90 and 100°C. Percentages are mapped from a 1000-RPM baseline to the hardware-detected maximum RPM.

The default curve is 0, 0, 10, 20, 35, 50, 70, 85 and 100 percent. The curve must be non-decreasing as temperature rises. It uses temperature smoothing, hysteresis, a short step-up delay and RPM ramp limiting to reduce oscillation and sudden fan noise.

A separate safety sensor set samples the available CPU, GPU and memory sensor families. If any selected safety sensor reaches 95°C, the controller requests maximum fan speed regardless of the GPU curve. If either the complete GPU control set or the safety set becomes unreadable for three consecutive polls, the controller releases fan control back to the SMC. The controller also returns the fan to macOS automatic control when stopped or paused.

The service runs independently of the terminal and is enabled at boot only after the user explicitly starts it. SMC writes require administrator privileges. Before starting, TTYTools checks for common competing fan-control apps and launchd helpers; do not run multiple SMC fan controllers at once. The feature currently targets Apple Silicon Macs; it does not modify GPU drivers, kernel extensions or thermal-management configuration.

## AI Lite Mode

Open **3. System tools → 1. AI Lite Mode** to manage background services and restore saved settings.

- **Third-party LaunchAgents:** scans only `~/Library/LaunchAgents` and `/Library/LaunchAgents`, excludes Apple-owned labels, and lets the user disable one selected item at a time. It uses `launchctl disable` to persist the disabled state and `launchctl bootout` to unload the current instance. TTYTools records the exact label and plist path, then restores with `launchctl enable` and `launchctl bootstrap`.
- **Siri:** stores the current values of the user-level Siri preferences, then disables the main Siri switch, voice activation, Type to Siri, lock-screen access, and the menu-bar icon. Restore writes the exact previous Boolean values or removes keys that were originally unset. This is a user preference change, not an MDM-enforced restriction; a managed profile can override it. Dictation is not disabled.
- **AirDrop:** generates a macOS Restrictions profile (`com.apple.applicationaccess`, `allowAirDrop=false`) and opens it for user review and installation in System Settings → General → Device Management. This is the supported full AirDrop restriction; TTYTools verifies the profile identifier and removes only its own profile during restore. macOS 11 and later require profile installation through System Settings rather than the `profiles` CLI.
- **FaceTime (full disable):** requires the user to sign out in FaceTime, then quits FaceTime and disables the current user launchd service `com.apple.videoconference.camera` (`/System/Library/LaunchAgents/com.apple.avconferenced.plist`) with `launchctl disable`, followed by `bootout` to stop the current instance. If present, it also terminates the current `avconferenced` and `AvatarPickerMemojiPicker` processes. The avatar picker is a shared extension and may relaunch when another Apple app requests it. The AVConference service is shared by video-conferencing/camera features, so disabling it may break third-party meeting apps. Restore re-enables the service; FaceTime must be signed in again manually. TTYTools does not delete the system app or modify SIP.
- **iCloud:** opens Apple Account → iCloud for selective service toggles, or opens Apple Account settings for a manually confirmed full sign-out. Full sign-out also affects Find My, App Store, iMessage, FaceTime, iCloud Drive, Photos, Keychain and other services. macOS may remove iCloud data from the Mac unless the user chooses to keep a copy. TTYTools never clicks the final sign-out confirmation and cannot automatically restore Apple Account authentication.
- **Spotlight:** detects mounted external physical disks and lets the user select a model-only volume. It disables indexing for that entire volume with `mdutil -i off`; it does not touch the internal startup volume or erase index files. The exact volume is recorded for restoration with `mdutil -i on`.
- **Modern Login Items:** opens System Settings because some newer background items are registered through macOS Background Task Management rather than a standalone LaunchAgent plist.
- **Memory report:** displays memory pressure and the top RSS processes. RSS values may include shared mappings and must not be summed as unique physical memory.

Do not disable agents for software you rely on, including model runtimes, SSH/network tools, security software, input methods, backup/sync tools, or hardware utilities. Disabling a third-party agent may stop its updater, sync, menu-bar app, or background functionality.

TTYTools does not modify Apple system LaunchDaemons, Siri system daemons, third-party MDM profiles, SIP, FileVault, SSH, networking, GPU drivers, kernel extensions or thermal-management configuration. Fan SMC control is performed only when you enable **System tools → GPU fan control**. Pausing, stopping, or losing readable thermal sensors returns control to macOS. The only Apple launch service the AI Lite Mode disables is the per-user AVConference LaunchAgent when the user explicitly chooses full FaceTime disable; its prior launchd enabled/disabled state is recorded and restored. The only configuration profile it creates is its own removable AirDrop restriction profile. It does not promise a fixed RAM saving: the actual benefit depends on which selected agents were resident and how much memory they used.

## Design principles

- CLI-first; no always-running TTYTools application daemon. The optional fan controller runs as a LaunchDaemon only after explicit activation.
- No Docker, Node.js, bundled Python runtime, or database is required; model publishing and the Splash launcher use the system/Homebrew Python 3.
- Changes are opt-in, recorded before application, and have an explicit restore path.

### Splash DFlash2 dependency management

Local Splash startup validates the target, vision projector and compatible DFlash2 draft using the **installed** Splash release's documented `install.local.prepare_local_model` interface before stopping an existing Splash instance. It does not contact the Hub during validation. Missing draft repositories are obtained from Splash's own missing-dependency diagnostic (not from target filenames or hard-coded model families). If the installed release cannot be located, upgrade Splash or set `TTYTOOLS_SPLASH_ROOT` to its installation root (the directory containing `install/local.py` and `python/bin/python3`, or a source checkout with `.venv/bin/python`). The launcher fails closed rather than interrupting a working service.

- **Model downloading → 1. 语言模型下载 → 3. 下载 DFlash2 草稿** downloads a specified DFlash2 repository through the existing background aria2 queue. After selecting a primary model and quantizations, choose **3 (draft only)** in the download-content menu to download just its shared draft: enter the draft repository, or press Enter to identify the missing draft via Splash for already-downloaded targets. No primary or vision download tasks are created. **1 → 4. 检查并补齐草稿** checks a downloaded target and offers to fill missing draft dependencies. Choose **4 (all)** for the primary model, the selected standalone vision projector(s), if available, and a shared draft. For an unknown target, specify the draft repository; if no repository can be identified, cancel the full download or choose option 1 and resolve dependencies later. Main/vision capacity and the draft are confirmed separately.
- Draft tasks pin their Hugging Face commit and publish to `<external-repository>/<owner>/<draft-repo>/DRAFT-<commit>`, retaining compatibility with already-running download workers and capacity calculations. Publishing copies the verified checkpoint once into `<local-models>/.drafts/<owner>/<draft-repo>/DRAFT-<commit>` and validates it with Splash. Drafts are excluded from main-model scanning and uninstall menus. **Model repository → 6** lists managed drafts.
- Supported files are `config.json`, BF16 `model.safetensors` or its indexed shards, and optional `mask_embedding.safetensors`. GGUF drafts are not valid Splash draft checkpoints. The engine performs compatibility checks for every launch, including an explicitly selected manual draft.
- `./start-splash.sh --model-dir PATH --draft-model DIR` selects a local draft explicitly. A successful manual selection is remembered per target. Local cache and existing registered app drafts are still supported. If a draft is missing, the launcher can queue a download or accept an existing absolute directory; it returns without stopping the old Splash service while the download runs. Re-publish after download completes. Default startup can still prompt for the API key when Keychain is inaccessible.
