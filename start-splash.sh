#!/bin/bash
# Interactive Splash launcher for macOS Apple Silicon.
# Use --help for startup and management options.

set -euo pipefail

# Resolve this script location before any helper modules are loaded.
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

CONFIG_DIR="$HOME/.config/splash-launcher"
CONFIG_FILE="$CONFIG_DIR/settings.sh"
KEYCHAIN_SERVICE="com.chatgpt.splash-launcher"
KEYCHAIN_ACCOUNT="${USER:-$(id -un)}"
DISABLED_SENTINEL="__SPLASH_AUTH_DISABLED__"
DEFAULT_GPU_MEMORY=23
AUTO=0
USE_APP_KEY=0
ACTION=start
CLI_PORT=""
CLI_GPU_MEMORY=""
CLI_EXPERT_FILE_CACHE=""
CLI_MODEL_DIR=""
FOREGROUND=0
IMAGE_MODE=""
PROJECTOR_PATH=""
CLI_DRAFT_MODEL=""
BIND_HOST=0.0.0.0
PUBLIC_HOST=49.235.163.195

usage() {
  cat <<'HELP'
用法：
  ./start-splash.sh          交互式选择配置
  ./start-splash.sh -y       使用上次模型、API Key、专家文件缓存和推理设置
  ./start-splash.sh y        同上
  ./start-splash.sh --yes    同上
  ./start-splash.sh --local       只监听本机回环地址
  ./start-splash.sh --app-key     使用 Splash.app 已保存在钥匙串里的 API Key
  ./start-splash.sh --foreground  前台运行，直接显示启动及运行日志
  ./start-splash.sh --logs        跟踪后台实例日志（可搭配 --port）
  ./start-splash.sh --status      查询 Splash 状态及装载进度
  ./start-splash.sh --stop        请求 Splash 正常关闭并等待退出
  --background                   后台运行（默认）
  --gpu-memory GB                设置 GPU 内存上限，支持 17–24，默认 23
  --expert-file-cache on|off     专家文件缓存开关（未指定时沿用上次，首次默认 off）
  --port PORT                    指定启动、查询、关闭或查看日志的端口，默认 8000
  --language-only            仅启用文字输入（也可用 --text-only）
  --mmproj FILE              指定本地 GGUF 视觉投影文件
  --draft-model DIR          手动指定兼容的本地 DFlash2 草稿目录
  --model-dir PATH           直接使用指定的本地 GGUF/MLX 模型路径，跳过模型选择

首次使用请先交互运行一次，选择模型。之后可直接使用 -y。
图片识别、KV 缓存格式、默认思考强度和最大并发数会保存，回车或 -y 沿用上次选择。
默认监听所有 IPv4 网卡，允许公网映射 IP 49.235.163.195，并要求 API Key。
HELP
}

parse_port() {
  [[ "$1" =~ ^[0-9]{1,5}$ ]] || return 1
  local port=$((10#$1))
  (( port >= 1 && port <= 65535 )) || return 1
  printf '%s' "$port"
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    y|-y|--yes) AUTO=1 ;;
    --local) BIND_HOST=127.0.0.1 ;;
    --app-key) USE_APP_KEY=1 ;;
    --foreground|-f) FOREGROUND=1 ;;
    --background) FOREGROUND=0 ;;
    --text-only|--language-only) IMAGE_MODE=off ;;
    --mmproj)
      if [[ -z "${2:-}" || "$2" == --* ]]; then
        echo '--mmproj 需要一个本地视觉投影文件路径。' >&2
        exit 2
      fi
      PROJECTOR_PATH="$2"
      shift
      ;;
    --draft-model)
      if [[ -z "${2:-}" || "$2" == --* ]]; then
        echo '--draft-model 需要一个本地草稿目录。' >&2
        exit 2
      fi
      CLI_DRAFT_MODEL="$2"
      shift
      ;;
    --model-dir)
      if [[ -z "${2:-}" || "$2" == --* ]]; then
        echo '--model-dir 需要一个本地模型文件或目录路径。' >&2
        exit 2
      fi
      CLI_MODEL_DIR="$2"
      shift
      ;;
    status|--status|stop|--stop)
      if [[ "$ACTION" != start && "$ACTION" != "${1#--}" ]]; then
        echo '请勿同时指定多个操作命令。' >&2
        exit 2
      fi
      ACTION="${1#--}"
      ;;
    logs|--logs|log|--log|--follow-logs)
      if [[ "$ACTION" != start && "$ACTION" != logs ]]; then
        echo '请勿同时指定多个操作命令。' >&2
        exit 2
      fi
      ACTION=logs
      ;;
    --expert-file-cache)
      case "${2:-}" in
        on|off) CLI_EXPERT_FILE_CACHE="$2" ;;
        *) echo '--expert-file-cache 需要 on 或 off。' >&2; exit 2 ;;
      esac
      shift
      ;;
    --gpu-memory)
      case "${2:-}" in
        17|18|19|20|21|22|23|24) CLI_GPU_MEMORY="$2" ;;
        *)
          echo '--gpu-memory 需要 17、18、19、20、21、22、23 或 24。' >&2
          exit 2
          ;;
      esac
      shift
      ;;
    --port)
      if ! CLI_PORT=$(parse_port "${2:-}"); then
        echo '--port 需要 1–65535 之间的数字。' >&2
        exit 2
      fi
      shift
      ;;
    -h|--help) usage; exit 0 ;;
    *) echo "未知参数：$1" >&2; usage; exit 2 ;;
  esac
  shift
done

if [[ "$(uname -s)" != "Darwin" || "$(uname -m)" != "arm64" ]]; then
  echo "错误：此脚本仅适用于 Apple Silicon Mac。" >&2
  exit 1
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo '错误：此脚本需要 python3。请先安装 Python 3。' >&2
  exit 1
fi

if [[ "$ACTION" != start ]]; then
  exec python3 - "$ACTION" "${CLI_PORT:-8000}" <<'PY'
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

action, port = sys.argv[1:3]
runtime = Path.home() / "Library/Application Support/Splash/runtime"
lock_path = runtime / f"serve-{port}.lock"
record_path = runtime / f"serve-{port}.json"
log_path = Path.home() / "Library/Logs/TTYTools" / f"splash-{port}.log"

if action == "logs":
    if not log_path.is_file():
        sys.exit(f"没有找到端口 {port} 的启动日志：{log_path}\n请先运行 ./start-splash.sh 启动服务。")
    print(f"正在跟踪 Splash 日志：{log_path}（Ctrl+C 返回）", flush=True)
    os.execv("/usr/bin/tail", ["tail", "-n", "100", "-F", str(log_path)])


def read_record():
    try:
        return json.loads(record_path.read_bytes())
    except (OSError, ValueError):
        return {}


def current_owner():
    if not lock_path.exists():
        return None
    # Splash keeps this descriptor open across model preparation and serving.
    holders = subprocess.run(
        ["/usr/sbin/lsof", "-nP", "-F", "p", str(lock_path)],
        capture_output=True, text=True,
    ).stdout.splitlines()
    if not holders:
        return None
    try:
        metadata = json.loads(lock_path.read_bytes())
    except (OSError, ValueError):
        return {}
    return metadata if f"p{metadata.get('pid')}" in holders else {}


def is_splash_process(pid):
    if not isinstance(pid, int) or pid <= 1:
        return False
    info = subprocess.run(
        ["/bin/ps", "-ww", "-p", str(pid), "-o", "uid=,command="],
        capture_output=True, text=True,
    ).stdout.strip().split(maxsplit=1)
    if len(info) != 2 or info[0] != str(os.getuid()):
        return False
    command = info[1]
    if not re.search(rf"\s--port(?:=|\s+){port}(?:\s|$)", command):
        return False
    launching = "/install/launcher.py serve " in command
    serving = " -m server.server " in command and f" --serve-record {record_path}" in command
    return launching or serving


owner = current_owner()
if owner is None:
    print(f"Splash 未运行 · 端口 {port}")
    failure = read_record().get("failure", {})
    if action == "status" and failure.get("message"):
        print(f"上次失败：{failure['message']}")
    sys.exit(1 if action == "status" else 0)

pid = owner.get("pid")
if not is_splash_process(pid) or current_owner() != owner:
    sys.exit(f"端口 {port} 的 Splash 实例正在切换，或进程身份暂无法确认。请稍后重试。")

if action == "status":
    record = read_record()
    phase = record.get("phase") if record.get("pid") == pid else "starting"
    labels = {
        "starting": "正在准备模型", "loading": "正在装载模型", "warming": "正在预热",
        "ready": "已就绪", "recovering": "正在恢复", "failed": "启动失败",
    }
    label = labels.get(phase, "正在启动")
    warmup = record.get("warmup", {})
    if phase == "warming" and warmup.get("steps"):
        label += f" {warmup['steps_done']}/{warmup['steps']}"
    print(f"Splash {label} · PID {pid}")
    print(f"模型：{owner.get('model', '未知')}")
    print(f"监听：{owner.get('host', '未知')}:{port}")
    sys.exit(0)

print(f"正在关闭 Splash · 端口 {port} · PID {pid}", flush=True)
try:
    os.kill(pid, signal.SIGTERM)
except ProcessLookupError:
    pass
deadline = time.monotonic() + 20
while time.monotonic() < deadline:
    active_owner = current_owner()
    if active_owner is None or (active_owner and active_owner.get("pid") != pid):
        print(f"Splash 已关闭 · 端口 {port} · PID {pid}")
        sys.exit(0)
    time.sleep(0.2)
sys.exit(f"Splash 尚在关闭 · 端口 {port} · PID {pid}")
PY
fi

if ! command -v splash >/dev/null 2>&1; then
  echo "错误：找不到 splash 命令。请先确认 Splash CLI 已安装并且在 PATH 中。" >&2
  exit 1
fi

if [[ -n "$PROJECTOR_PATH" ]]; then
  if [[ "$IMAGE_MODE" == off ]]; then
    echo '请在 --text-only 和 --mmproj 中选择一种。' >&2
    exit 2
  fi
  IMAGE_MODE=on
fi

mkdir -p "$CONFIG_DIR"
chmod 700 "$CONFIG_DIR"

LAST_MODEL=""
LAST_MODEL_DIR=""
LAST_EXPERT_FILE_CACHE=off
if [[ -f "$CONFIG_FILE" ]]; then
  # This file contains shell-escaped model paths/IDs and launch preferences.
  # shellcheck disable=SC1090
  source "$CONFIG_FILE"
fi
LAST_MODEL="${LAST_MODEL:-}"
LAST_MODEL_DIR="${LAST_MODEL_DIR:-}"
case "${LAST_EXPERT_FILE_CACHE:-off}" in
  on|off) LAST_EXPERT_FILE_CACHE="${LAST_EXPERT_FILE_CACHE:-off}" ;;
  *) echo "警告：上次专家文件缓存配置无效，恢复默认 off。" >&2; LAST_EXPERT_FILE_CACHE=off ;;
esac

TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/splash-launcher.XXXXXX")"
cleanup() { rm -rf "$TMP_DIR"; }
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
MODEL_RESULT="$TMP_DIR/model.json"

save_model_config() {
  local tmp_file="$CONFIG_FILE.tmp.$$"
  {
    printf 'LAST_MODEL=%q\n' "$MODEL"
    printf 'LAST_MODEL_DIR=%q\n' "$MODEL_DIR"
    printf 'LAST_EXPERT_FILE_CACHE=%q\n' "$EXPERT_FILE_CACHE"
    printf 'LAST_IMAGE_MODE=%q\n' "$IMAGE_MODE"
    printf 'LAST_KV_FORMAT=%q\n' "$PREFERRED_KV"
    printf 'LAST_REASONING_EFFORT=%q\n' "$PREFERRED_EFFORT"
    printf 'LAST_MAX_CONCURRENT_REQUESTS=%q\n' "$MAX_CONCURRENT_REQUESTS"
  } > "$tmp_file"
  chmod 600 "$tmp_file"
  mv "$tmp_file" "$CONFIG_FILE"
}

SAVED_KEY=""
KEYCHAIN_READABLE=1
KEYCHAIN_READ_ERROR=""
KEYCHAIN_WRITE_ERROR=""

get_saved_key() {
  local service="$1" account="$2"
  local result status
  SAVED_KEY=""
  KEYCHAIN_READ_ERROR=""

  if result=$(security find-generic-password -s "$service" -a "$account" -w 2>&1); then
    SAVED_KEY="$result"
    KEYCHAIN_READABLE=1
    return 0
  else
    status=$?
    # security returns 44 when the requested item does not exist.
    if [[ "$status" -eq 44 ]]; then
      KEYCHAIN_READABLE=1
      return 0
    fi

    KEYCHAIN_READABLE=0
    KEYCHAIN_READ_ERROR="${result:-security exited with status $status}"
    return 1
  fi
}

save_key() {
  local value="$1"
  local result status
  KEYCHAIN_WRITE_ERROR=""

  if result=$(security add-generic-password -U -s "$KEYCHAIN_SERVICE" -a "$KEYCHAIN_ACCOUNT" -w "$value" 2>&1); then
    return 0
  else
    status=$?
    KEYCHAIN_WRITE_ERROR="${result:-security exited with status $status}"
    return 1
  fi
}

show_keychain_unlock_help() {
  echo "当前 SSH/终端会话无法访问 macOS 登录钥匙串。"
  if [[ -e "$HOME/Library/Keychains/login.keychain-db" ]]; then
    printf '可以先解锁登录钥匙串，再重新运行：\n  security unlock-keychain "%s"\n' "$HOME/Library/Keychains/login.keychain-db"
  else
    echo '可以先执行 security list-keychains -d user 查看登录钥匙串路径。'
  fi
  echo "TTYTools 不会要求你把 Mac 登录密码写入脚本或配置文件。"
}

show_keychain_save_warning() {
  echo "警告：API Key 未能保存到 macOS 钥匙串：${KEYCHAIN_WRITE_ERROR:-未知错误}"
  echo "当前启动仍会使用本次输入的 API Key，但下次运行可能需要重新输入。"
  echo "如需持久保存，请解锁登录钥匙串后重新运行脚本并保存密钥。"
}

# 1) GPU memory selection. Splash's G suffix and sysctl's MB value are binary units.
if [[ -n "$CLI_GPU_MEMORY" ]]; then
  MEMORY_GB="$CLI_GPU_MEMORY"
elif [[ "$AUTO" -eq 1 ]]; then
  MEMORY_GB="$DEFAULT_GPU_MEMORY"
else
  echo
  echo "GPU 内存上限（同时设置 macOS 系统级和 Splash 级别）"
  echo "可选：17G / 18G / 19G / 20G / 21G / 22G / 23G / 24G"
  while true; do
    read -r -p "请选择 [17-24，直接回车默认 ${DEFAULT_GPU_MEMORY}G]：" memory_input
    memory_input="${memory_input:-$DEFAULT_GPU_MEMORY}"
    if [[ "$memory_input" =~ ^(17|18|19|20|21|22|23|24)$ ]]; then
      MEMORY_GB="$memory_input"
      break
    fi
    echo "请输入 17、18、19、20、21、22、23 或 24。"
  done
fi
GPU_LIMIT_MB=$((MEMORY_GB * 1024))
if [[ "$MEMORY_GB" -eq 24 ]]; then
  echo "提示：24G 是 GPU 内存上限而非预分配；请留意 macOS 内存压力和其他应用可用内存。"
fi

# Expert file cache: explicit CLI > interactive choice > last saved value.
EXPERT_FILE_CACHE="$LAST_EXPERT_FILE_CACHE"
if [[ -n "$CLI_EXPERT_FILE_CACHE" ]]; then
  EXPERT_FILE_CACHE="$CLI_EXPERT_FILE_CACHE"
elif [[ "$AUTO" -eq 0 ]]; then
  echo
  echo "专家文件缓存（Splash 1.9.1+，加速重复读取 MoE 专家权重）"
  while true; do
    read -r -p "启用专家文件缓存？[on/off，回车沿用 $LAST_EXPERT_FILE_CACHE]：" cache_input
    case "$cache_input" in
      "") break ;;
      on|y|Y|yes|YES) EXPERT_FILE_CACHE=on; break ;;
      off|n|N|no|NO) EXPERT_FILE_CACHE=off; break ;;
      *) echo "请输入 on 或 off（也可用 y/n）。" ;;
    esac
  done
fi

# Validate support before replacing a running instance. Older Splash versions
# can still start with their original behavior when the cache is disabled.
CACHE_FLAG_SUPPORTED=0
if splash_help=$(splash serve --help 2>&1) && [[ "$splash_help" == *--expert-file-cache* ]]; then
  CACHE_FLAG_SUPPORTED=1
elif [[ "$EXPERT_FILE_CACHE" == on ]]; then
  echo "错误：当前 Splash CLI 未确认支持 --expert-file-cache，请升级至 1.9.1 或更高版本，或选择 off。" >&2
  exit 2
fi

# 2) Select a model: last choice, local model scan, Hugging Face search, or manual ID/path.
LAST_IMAGE_MODE="${LAST_IMAGE_MODE:-on}" LAST_KV_FORMAT="${LAST_KV_FORMAT:-int8}" \
LAST_REASONING_EFFORT="${LAST_REASONING_EFFORT:-}" LAST_MAX_CONCURRENT_REQUESTS="${LAST_MAX_CONCURRENT_REQUESTS:-}" \
PYTHONPATH="$SCRIPT_DIR/lib${PYTHONPATH:+:$PYTHONPATH}" python3 - "$LAST_MODEL" "$LAST_MODEL_DIR" "$AUTO" "$MODEL_RESULT" "$IMAGE_MODE" "$PROJECTOR_PATH" "$CLI_MODEL_DIR" <<'PY'
import json
import os
import plistlib
import re
import sys
import urllib.parse
import urllib.request
from model_download_hf import is_image_folder, is_main_gguf, collision_suffix
from splash_dependencies import excluded_splash_path, has_excluded_link, looks_like_draft

# This Python program is supplied through a shell heredoc, so sys.stdin contains
# the Python source rather than the user's terminal. Read interactive answers
# from /dev/tty to avoid EOFError at the first model-selection prompt.
try:
    _prompt_tty = open("/dev/tty", "r", encoding="utf-8")
except OSError:
    _prompt_tty = None


def prompt_input(prompt=""):
    if _prompt_tty is None:
        raise RuntimeError("无法打开终端输入设备 /dev/tty；请在 macOS 终端中运行此脚本，或使用 -y 自动模式。")
    print(prompt, end="", flush=True)
    line = _prompt_tty.readline()
    if line == "":
        raise EOFError("终端输入已关闭。")
    return line.rstrip("\r\n")


last_model, last_model_dir, auto_text, output_path, image_mode, projector_path, cli_model_dir = sys.argv[1:8]
auto = auto_text == "1"


def read_app_preferences():
    preferences = os.path.expanduser("~/Library/Preferences/ai.inco.splash.plist")
    try:
        with open(preferences, "rb") as f:
            return plistlib.load(f)
    except FileNotFoundError:
        return {}


def path_key(path):
    if path:
        try:
            stat = os.stat(os.path.expanduser(path))
            return stat.st_dev, stat.st_ino
        except OSError:
            pass
    return None


def app_files_for_model(model_dir):
    model_key = path_key(model_dir)
    if model_key is not None:
        for configured_model, files in app_model_files.items():
            if path_key(configured_model) == model_key:
                return files
    return {}


def gguf_identity(filename):
    stem = os.path.splitext(os.path.basename(filename))[0]
    stem = re.sub(r"-\d{5}-of-\d{5}$", "", stem, flags=re.I)
    match = re.search(r"-(UD-Q\d+(?:_[A-Z0-9]+)+|I?Q\d+(?:_[A-Z0-9]+)+|BF16|F16|FP16)$", stem, re.I)
    model_name = stem[:match.start()] if match else stem
    model_name = re.sub(r"-GGUF$", "", model_name, flags=re.I)
    return model_name or stem or "GGUF 模型", match.group(1).upper() if match else None


def gguf_target_identity(model_path):
    if not model_path or excluded_splash_path(model_path):
        return None
    model_path = os.path.abspath(os.path.expanduser(model_path))
    directory = model_path
    if os.path.isfile(model_path):
        if not is_main_gguf(os.path.basename(model_path)):
            return None
        directory = os.path.dirname(model_path)
    try:
        filenames = os.listdir(directory)
    except OSError:
        return None
    identities = {gguf_identity(filename) for filename in filenames if is_main_gguf(filename)}
    if len(identities) == 1:
        model_name, variant = identities.pop()
        return directory, model_name.casefold(), variant
    return None


def gguf_quantization_group(model_path):
    identity = gguf_target_identity(model_path)
    if identity is not None:
        directory, model_name, variant = identity
        if variant == os.path.basename(directory).upper():
            return os.path.realpath(os.path.dirname(directory)), model_name
    return None


def draft_for_model(model_dir, configured_draft):
    if configured_draft:
        return os.path.expanduser(configured_draft)
    group = gguf_quantization_group(model_dir)
    drafts = set()
    if group is not None:
        for registered_path in app_models.values():
            if gguf_quantization_group(registered_path) == group:
                draft = os.path.expanduser(app_files_for_model(registered_path).get("draft", ""))
                if os.path.isdir(draft):
                    drafts.add(os.path.realpath(draft))
    if drafts:
        return drafts.pop() if len(drafts) == 1 else ""

    return ""


def find_projector(model_dir, configured_projector):
    if not model_dir:
        return ""
    directory = os.path.dirname(model_dir) if os.path.isfile(model_dir) else model_dir
    if not any(name.lower().endswith(".gguf") and is_main_gguf(name) for name in os.listdir(directory)):
        return ""

    # Splash.app may still reference a file at an old repository location.
    for configured in (projector_path, configured_projector):
        if configured:
            path = os.path.abspath(os.path.expanduser(configured))
            if os.path.isfile(path) and path.lower().endswith(".gguf"):
                return path
            if configured == projector_path:
                raise ValueError(f"--mmproj 指定的视觉投影文件不存在：{path}")
            print(f"视觉投影文件已失效：{path}，继续搜索当前模型仓库。", file=sys.stderr)

    search_dirs = [directory, os.path.dirname(directory)]
    # The publishing menu copies an external model into the local library. Its
    # matching external quantization can hold mmproj when the local copy does not.
    local_root_file = os.path.expanduser("~/.config/ttytools/model-local.path")
    repo_root_file = os.path.expanduser("~/.config/ttytools/model-repository.path")
    try:
        local_root = os.path.realpath(open(local_root_file, encoding="utf-8").read().strip()) if os.path.isfile(local_root_file) else os.path.realpath(os.path.expanduser("~/AI/models"))
        relative = os.path.relpath(directory, local_root)
        if relative != ".." and not relative.startswith("../") and os.path.isfile(repo_root_file):
            repo_root = open(repo_root_file, encoding="utf-8").read().strip()
            if repo_root and os.path.isabs(repo_root):
                external = os.path.join(repo_root, relative)
                search_dirs += [external, os.path.dirname(external)]
    except OSError:
        pass
    matches = []
    for search_dir in dict.fromkeys(search_dirs):
        if not os.path.isdir(search_dir):
            continue
        try:
            names = os.listdir(search_dir)
        except OSError:
            continue
        for name in names:
            path = os.path.join(search_dir, name)
            if "mmproj" in name.lower() and name.lower().endswith(".gguf") and os.path.isfile(path):
                matches.append(path)
        if matches:
            break
    matches = list(dict.fromkeys(matches))
    if len(matches) == 1:
        return matches[0]
    bf16 = [p for p in matches if os.path.basename(p).lower() == "mmproj-bf16.gguf"]
    if len(bf16) == 1:
        return bf16[0]
    if auto and (not matches or _prompt_tty is None):
        if matches:
            sys.exit("找到多个视觉投影文件，请指定 --mmproj FILE 或 --text-only。")
        return ""
    if matches:
        print("找到多个视觉投影文件，请手动选择：", file=sys.stderr)
        for index, path in enumerate(matches, 1):
            print(f"  {index}. {path}", file=sys.stderr)
        answer = prompt_input("投影文件编号或绝对路径（回车暂不启用图片识别）：").strip()
        if answer.isdigit() and 1 <= int(answer) <= len(matches):
            return matches[int(answer) - 1]
    else:
        answer = prompt_input("未找到视觉投影文件；请输入 mmproj 的绝对路径（回车暂不启用图片识别）：").strip()
    if not answer:
        return ""
    path = os.path.abspath(os.path.expanduser(answer))
    if not os.path.isfile(path) or "mmproj" not in os.path.basename(path).lower() or not path.lower().endswith(".gguf"):
        raise ValueError(f"视觉投影文件无效：{path}")
    return path


def select_option(title, choices, default):
    if default not in choices:
        default = next(iter(choices))
    if auto:
        return default
    print("\n" + title)
    numbers = {str(i): value for i, value in enumerate(choices, 1)}
    for number, value in numbers.items():
        print(f"  {number}. {value} · {choices[value]}")
    while True:
        answer = prompt_input(f"输入编号或名称 [回车选 {default}]：").strip().lower()
        value = numbers.get(answer, answer or default)
        if value in choices:
            return value
        print("请输入上面列出的编号或名称。")


def inference_options(model, model_dir, options):
    # Published MLX and generic model.gguf targets may only name the model in the parent folder.
    folder = os.path.dirname(model_dir) if os.path.isfile(model_dir) else model_dir
    names = [model.rsplit("/", 1)[-1], os.path.basename(folder), os.path.basename(os.path.dirname(folder))]
    name = re.sub(r"[^a-z0-9/]", "", "/".join(names).lower())
    formats = {"int8": "通用，内存和精度均衡", "bf16": "高精度，KV 内存约翻倍"}
    if "qwen435ba3b" in name:
        formats["nvfp4"] = "4 位，适合长上下文"
    elif "museglimmer15" in name:
        formats["q4_gs32_zpf16"] = "4 位，适合长上下文"
    last_kv = os.getenv("LAST_KV_FORMAT", "int8")
    kv = select_option("KV 缓存格式", formats, last_kv)
    if last_kv not in formats:
        print(f"无法确认当前模型支持 {last_kv}，本次使用 {kv}。")
    # An automatic fallback must not replace the user's last explicit choice.
    preferred_kv = last_kv if auto and last_kv in ("nvfp4", "q4_gs32_zpf16") else kv

    efforts = {
        "auto": "跟随 Splash", "none": "尽量关闭思考", "minimal": "极低", "low": "低",
        "medium": "中", "high": "高", "xhigh": "很高", "max": "最高",
    }
    preferred_effort = os.getenv("LAST_REASONING_EFFORT") or str(options.get("--default-reasoning-effort") or "auto")
    if preferred_effort == "off":
        preferred_effort = "none"
    if preferred_effort not in efforts:
        preferred_effort = "auto"
    if re.search(r"(^|/)flint", name) or os.getenv("SPLASH_REASONING_EFFORT"):
        print("当前模型或环境已决定思考方式，跳过默认思考强度。")
        effort = "auto"
    else:
        hint = "Qwen4 实际档位为 none / low / high / xhigh" if "qwen435ba3b" in name else "实际档位取决于模型"
        effort = select_option(f"默认思考强度（请求未指定时生效，{hint}）", efforts, preferred_effort)
        preferred_effort = effort

    limit = os.getenv("LAST_MAX_CONCURRENT_REQUESTS") or str(options.get("--max-concurrent-requests") or 4)
    limits = {str(i) for i in range(1, 65)}
    if limit not in limits:
        limit = "4"
    while not auto:
        answer = prompt_input(f"最大并发请求数 [1–64，单人建议 1–2，回车选 {limit}]：").strip()
        if not answer:
            break
        if answer in limits:
            limit = answer
            break
        print("请输入 1–64 之间的整数。")
    return {
        "kv_format": kv, "reasoning_effort": effort, "max_concurrent_requests": limit,
        "preferred_kv": preferred_kv, "preferred_effort": preferred_effort,
    }


def save(model, model_dir=""):
    configured_path = app_models.get(path_key(model_dir))
    model_dir = configured_path or model_dir
    files = app_files_for_model(model_dir)
    draft_dir = draft_for_model(model_dir, files.get("draft", ""))
    if draft_dir and not os.path.isdir(draft_dir):
        print(f"Splash.app 草稿路径已失效：{draft_dir}，继续检查模型依赖。", file=sys.stderr)
        draft_dir = ""

    image_enabled = (image_mode or os.getenv("LAST_IMAGE_MODE")) != "off"
    if not auto and not image_mode:
        default = "开启" if image_enabled else "关闭（纯文本）"
        while True:
            answer = prompt_input(f"启用图片识别？[y/n，n 为纯文本，回车选{default}]：").strip().lower()
            if not answer:
                break
            if answer in ("y", "yes", "n", "no"):
                image_enabled = answer in ("y", "yes")
                break
            print("请输入 y 或 n。")
    # A missing projector only disables vision for this launch.
    preferred_image_mode = "on" if image_enabled else "off"
    mmproj = find_projector(model_dir, files.get("projector")) if image_enabled else ""
    if image_enabled and model_dir and not mmproj and gguf_target_identity(model_dir):
        image_enabled = False
    app_args = []
    options = app_preferences.get("launchOptions", {}) if configured_path else {}
    for flag in ("--max-context", "--thinking-token-budget"):
        if options.get(flag):
            app_args.extend((flag, str(options[flag])))
    result = {
        "model": model, "model_dir": model_dir, "draft_dir": draft_dir,
        "app_args": app_args, "image_enabled": image_enabled, "mmproj": mmproj,
        "image_mode": preferred_image_mode, **inference_options(model, model_dir, options),
    }
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False)


def local_id(path):
    """Return a stable API model name that always retains a GGUF quantization suffix."""
    path = os.path.abspath(os.path.expanduser(path))
    if excluded_splash_path(path) or is_image_folder(path) or is_image_folder(os.path.dirname(path)):
        raise ValueError("图片生成模型、共享组件或暂存文件不能作为 Splash 主模型启动")
    variant = None
    model_name = ""
    target_dir = path

    if os.path.isfile(path) and path.lower().endswith(".gguf"):
        filename = os.path.basename(path)
        if not is_main_gguf(filename):
            raise ValueError(f"这不是可启动的 GGUF 主模型文件：{filename}")
        model_name, variant = gguf_identity(filename)
        target_dir = os.path.dirname(path)
    elif os.path.isdir(path):
        try:
            files = os.listdir(path)
        except OSError as exc:
            raise ValueError(f"无法读取模型目录：{path}（{exc}）") from exc

        if has_excluded_link(path, files):
            raise ValueError("模型目录引用图片组件或暂存文件")
        # MLX directories use their directory name and are not GGUF quantizations.
        is_mlx = "config.json" in files and any(name.endswith(".safetensors") for name in files)
        if is_mlx:
            model_name = os.path.basename(os.path.normpath(path))
        else:
            gguf_files = [name for name in files if is_main_gguf(name)]
            identities = {gguf_identity(name) for name in gguf_files}
            if len(identities) > 1:
                raise ValueError(
                    "该目录包含多个 GGUF 模型或量化版本，无法生成唯一模型名称。"
                    "请在模型列表中选择具体量化版本，或直接输入对应 GGUF 文件。"
                )
            if identities:
                model_name, variant = next(iter(identities))
            elif any(name.lower().endswith(".gguf") for name in files):
                raise ValueError("该目录没有可启动的 GGUF 主模型")
            else:
                model_name = os.path.basename(os.path.normpath(path))
    else:
        model_name = os.path.basename(os.path.normpath(path))

    # Some repositories put unquantized shard filenames inside a quantization
    # subdirectory, e.g. <model>-GGUF/IQ4_XS. Preserve that directory variant too.
    folder_variant = re.fullmatch(
        r"(UD-Q\d+(?:_[A-Z0-9]+)+|I?Q\d+(?:_[A-Z0-9]+)+|BF16|F16|FP16)",
        os.path.basename(os.path.normpath(target_dir)),
        flags=re.I,
    )
    if variant is None and folder_variant:
        parent_name = os.path.basename(os.path.dirname(target_dir))
        if parent_name.lower().endswith("-gguf"):
            model_name = re.sub(r"-GGUF$", "", parent_name, flags=re.I)
        variant = folder_variant.group(1).upper()

    base_slug = re.sub(r"[^A-Za-z0-9._-]+", "-", model_name).strip("-._").lower() or "model"
    variant_slug = re.sub(r"[^A-Za-z0-9._-]+", "-", variant or "").strip("-._").lower()
    # Reserve room for the quantization suffix so long model names cannot truncate it.
    suffix = "-" + variant_slug if variant_slug else ""
    # Keep distinct remote variants distinguishable even with identical file names.
    collision = collision_suffix(os.path.basename(os.path.normpath(target_dir)))
    if collision:
        suffix += "-" + collision
    suffix = suffix[-70:]
    base_limit = max(1, 80 - len(suffix))
    slug = base_slug[:base_limit].rstrip("-._") + suffix
    return "local/" + slug[:80]


def source_priority(source_name):
    # Prefer paths registered in Splash.app, then other source directories.
    return {
        "Splash.app": 0,
        "同模型量化": 1,
        "oMLX": 2,
        "Models": 3,
        "自定义目录": 4,
        "Hugging Face": 5,
        "Splash 缓存": 6,
    }.get(source_name, 7)


def scan_local_models():
    roots = [("Splash.app", path) for path in app_models.values()]
    roots.extend([
        ("oMLX", os.path.expanduser("~/.omlx/models")),
        ("Models", os.path.expanduser("~/Models")),
        ("Hugging Face", os.path.expanduser("~/.cache/huggingface/hub")),
        ("Splash 缓存", os.path.expanduser("~/Library/Application Support/Splash/models")),
    ])
    extra = os.environ.get("SPLASH_MODEL_SEARCH_PATHS", "")
    roots.extend(("自定义目录", os.path.expanduser(p)) for p in extra.split(":") if p.strip())
    groups = {group for path in app_models.values() if (group := gguf_quantization_group(path))}
    for parent in sorted({parent for parent, _ in groups}):
        try:
            with os.scandir(parent) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False) and gguf_quantization_group(entry.path) in groups:
                        roots.append(("同模型量化", entry.path))
        except OSError:
            continue

    # Dedupe by logical model + quantization, not physical path or shard filename.
    # This collapses split GGUF shards and identical oMLX/Splash cache copies.
    candidates_by_key = {}
    prune = {".git", ".locks", "blobs", "refs", "datasets", "__pycache__", ".cache", ".ttytools-downloads", "image"}
    excluded_parts = {"mtp", "dflash", "draft", "drafts", ".drafts"}
    draft_keys = {key for files in app_model_files.values() if (key := path_key(files.get("draft")))}

    def ignored_path(path):
        parts = [part.lower() for part in os.path.normpath(path).split(os.sep)]
        return any(part in excluded_parts for part in parts)

    for source_name, root in roots:
        if excluded_splash_path(root) or is_image_folder(os.path.dirname(os.path.normpath(root))):
            continue
        is_file = os.path.isfile(root)
        if source_name == "Splash.app" and is_file:
            entries = [(os.path.dirname(root), [], [os.path.basename(root)])]
        elif os.path.isdir(root):
            entries = os.walk(root, followlinks=False)
        else:
            continue
        for current, dirs, files in entries:
            if ignored_path(current) or is_image_folder(current, dirs + files):
                dirs[:] = []
                continue
            dirs[:] = [d for d in dirs if d.lower() not in prune
                       and not d.startswith((".incoming-", ".backup-", ".repair-"))]
            if source_name in ("Splash.app", "同模型量化"):
                dirs[:] = []
            depth = os.path.relpath(current, root).count(os.sep)
            if depth > 10:
                dirs[:] = []
                continue

            if has_excluded_link(current, files):
                continue
            # MLX model directory. Explicitly skip draft/MTP directories above.
            if "config.json" in files and any(f.endswith(".safetensors") for f in files):
                dirs[:] = []
                if path_key(current) in draft_keys or looks_like_draft(current):
                    continue
                model_name = os.path.basename(os.path.normpath(current))
                key = ("mlx", re.sub(r"[^a-z0-9]+", "", model_name.lower()))
                candidate = {
                    "label": f"{model_name} [MLX 目录]",
                    "path": current,
                    "source": source_name,
                }
                old = candidates_by_key.get(key)
                if old is None or source_priority(source_name) < source_priority(old["source"]):
                    candidates_by_key[key] = candidate
                continue

            ggufs = [f for f in files if is_main_gguf(f)]
            if not ggufs:
                continue

            # A quantization folder containing a split GGUF is one selectable item.
            # Group by the target name after removing the shard and quant suffixes.
            groups = {}
            for filename in ggufs:
                model_name, variant = gguf_identity(filename)
                model_key = re.sub(r"[^a-z0-9]+", "", model_name.lower())
                variant_key = re.sub(r"[^a-z0-9]+", "", (variant or "").lower())
                groups.setdefault((model_key, variant_key), []).append(filename)

            for (model_key, variant_key), group_files in groups.items():
                model_name, variant = gguf_identity(sorted(group_files)[0])
                collision = collision_suffix(os.path.basename(current))
                identity = ("gguf", model_key, variant_key, collision)
                # Splash accepts a directory holding one GGUF target (including all
                # its shards). If unrelated targets share a folder, pass one shard.
                target_path = current if len(groups) == 1 and not is_file else os.path.join(current, sorted(group_files)[0])
                variant_text = f" · {variant}" if variant else ""
                if collision:
                    variant_text += f" · {collision}"
                is_split = any(re.search(r"-\d{5}-of-\d{5}\.gguf$", f, re.I) for f in group_files)
                file_text = f"GGUF {len(group_files)} 分片" if is_split else "GGUF"
                candidate = {
                    "label": f"{model_name}{variant_text} [{file_text}]",
                    "path": target_path,
                    "source": source_name,
                }
                old = candidates_by_key.get(identity)
                if old is None or source_priority(source_name) < source_priority(old["source"]):
                    candidates_by_key[identity] = candidate

    candidates = [
        (f"{item['label']}  [{item['source']}]", item["path"])
        for item in candidates_by_key.values()
    ]
    candidates.sort(key=lambda item: item[0].lower())
    return candidates


def variant_from_filename(filename):
    """Extract a quantization label from a GGUF filename, if present."""
    return gguf_identity(filename)[1]


def choose_local():
    """Show one selectable entry per model/quantization directory, not per shard."""
    items = scan_local_models()
    if not items:
        print("没有检索到本地模型。")
        print("可通过 SPLASH_MODEL_SEARCH_PATHS=/path/to/models 指定额外目录。")
        return None

    print("\n本地模型检索结果（按模型/量化目录合并，GGUF 分片不会重复显示）：")
    shown = items[:80]
    for index, (label, path) in enumerate(shown, 1):
        print(f"  {index:2d}. {label}")
        print(f"      {path}")
    if len(items) > len(shown):
        print(f"\n仅显示前 {len(shown)} 项，共检索到 {len(items)} 项。")

    while True:
        answer = prompt_input("选择模型编号（回车返回上一级，q=退出）：").strip().lower()
        if not answer:
            return None
        if answer == "q":
            sys.exit(130)
        if answer.isdigit() and 1 <= int(answer) <= len(shown):
            label, selected_path = shown[int(answer) - 1]
            selected_path = os.path.abspath(os.path.expanduser(selected_path))
            try:
                model_name = local_id(selected_path)
            except ValueError as exc:
                print("无法确定唯一的模型/量化版本：" + str(exc))
                return None
            print(f"\n已选择：{label}")
            print(f"API 模型名称（包含量化版本）：{model_name}")
            print(f"模型目录：{selected_path}")
            return model_name, selected_path
        print("编号无效，请重新输入。")


def manual_path_or_id(value):
    """Accept either a local model directory or a Hugging Face repo[:variant]."""
    value = os.path.expanduser(value.strip())
    if os.path.isdir(value):
        path = os.path.abspath(value)
        try:
            return local_id(path), path
        except ValueError as exc:
            print(str(exc))
            return None
    if os.path.isfile(value):
        if value.lower().endswith(".gguf"):
            parent = os.path.dirname(os.path.abspath(value))
            print("提示：检测到你输入的是 GGUF 文件，将按该文件锁定具体量化版本。")
            try:
                model_name = local_id(value)
                # Keep the directory for a single-variant folder; keep the file
                # path when multiple variants share a directory so -y can
                # identify the same quantization unambiguously next time.
                try:
                    local_id(parent)
                    model_path = parent
                except ValueError:
                    model_path = os.path.abspath(value)
                return model_name, model_path
            except ValueError as exc:
                print(str(exc))
                return None
        print("不支持直接选择该文件，请输入包含模型文件的目录。")
        return None
    # Non-path input is interpreted as Hugging Face OWNER/REPO[:VARIANT].
    if "/" not in value or value.startswith("/"):
        print("请输入有效的本地模型目录，或 Hugging Face OWNER/REPO[:VARIANT]。")
        return None
    return value, ""

def hf_search():
    query = prompt_input("输入模型关键词（例如 Qwen4-35B-A3B）：").strip()
    if not query:
        return None
    params = urllib.parse.urlencode({
        "search": query,
        "limit": 20,
        "sort": "downloads",
        "direction": -1,
        "full": "true",
    })
    url = "https://huggingface.co/api/models?" + params
    request = urllib.request.Request(url, headers={"User-Agent": "Splash-Launcher/1.0"})
    try:
        with urllib.request.urlopen(request, timeout=25) as response:
            data = json.loads(response.read().decode("utf-8"))
    except Exception as exc:
        print("Hugging Face 搜索失败：" + str(exc))
        return None

    results = []
    for item in data:
        repo = item.get("modelId") or item.get("id")
        if not repo:
            continue
        siblings = item.get("siblings") or []
        filenames = [x.get("rfilename", "") for x in siblings]
        ggufs = [x for x in filenames if is_main_gguf(x)]
        tags = [str(x).lower() for x in (item.get("tags") or [])]
        library = str(item.get("library_name") or "").lower()
        if ggufs:
            fmt = f"GGUF · {len(ggufs)} 个文件"
        elif "mlx" in tags or "mlx" in library:
            fmt = "MLX"
        elif any(t in " ".join(tags) for t in ("model-optimizer", "compressed-tensors", "nvfp4", "fp8", "gptq", "awq")):
            fmt = "量化权重"
        elif any(x.lower().endswith(".safetensors") for x in filenames):
            fmt = "Safetensors（需确认 Splash 架构支持）"
        else:
            fmt = "格式未识别"
        results.append({
            "repo": repo,
            "fmt": fmt,
            "downloads": item.get("downloads", 0),
            "ggufs": ggufs,
        })

    if not results:
        print("没有找到模型结果。")
        return None

    print("\nHugging Face 搜索结果（按下载量排序）：")
    for i, item in enumerate(results[:20], 1):
        print(f"  {i:2d}. {item['repo']}  [{item['fmt']}]  downloads={item['downloads']}")
    while True:
        choice = prompt_input("选择模型编号（回车返回）：").strip()
        if not choice:
            return None
        if choice.isdigit() and 1 <= int(choice) <= min(len(results), 20):
            chosen = results[int(choice) - 1]
            repo = chosen["repo"]
            ggufs = chosen["ggufs"]
            if not ggufs:
                return repo, ""
            variants = sorted(set(v for v in (variant_from_filename(x) for x in ggufs) if v))
            if len(variants) == 1:
                return repo + ":" + variants[0], ""
            if len(variants) > 1:
                print("\n该仓库包含多个 GGUF 量化版本：")
                for j, variant in enumerate(variants, 1):
                    print(f"  {j}. {variant}")
                print("  0. 不指定 variant（由 Splash 自行判断）")
                while True:
                    vchoice = prompt_input("选择量化版本：").strip()
                    if vchoice == "0":
                        return repo, ""
                    if vchoice.isdigit() and 1 <= int(vchoice) <= len(variants):
                        return repo + ":" + variants[int(vchoice) - 1], ""
                    print("编号无效。")
            # One GGUF file whose filename has no recognizable quant suffix.
            return repo, ""
        print("编号无效。")


def main():
    if cli_model_dir:
        selected_path = os.path.abspath(os.path.expanduser(cli_model_dir))
        if not os.path.exists(selected_path):
            raise ValueError("指定的本地模型路径不存在：" + selected_path)
        selected_model = local_id(selected_path)
        print("已指定本地模型：" + selected_path)
        print("API 模型名称：" + selected_model)
        save(selected_model, selected_path)
        return

    if auto:
        if not last_model:
            print("自动模式没有上次保存的模型。请先不带 -y 运行一次并选择模型。", file=sys.stderr)
            sys.exit(3)
        if last_model_dir and not os.path.exists(os.path.expanduser(last_model_dir)):
            print("上次选择的本地模型路径已不存在：" + last_model_dir, file=sys.stderr)
            print("请交互运行脚本重新选择模型。", file=sys.stderr)
            sys.exit(3)
        selected_model = last_model
        if last_model_dir:
            try:
                selected_model = local_id(last_model_dir)
            except ValueError as exc:
                print("无法唯一识别上次本地模型：" + str(exc), file=sys.stderr)
                sys.exit(3)
            if selected_model != last_model:
                print("已更新上次模型标识（现在包含量化版本）：" + selected_model)
        save(selected_model, last_model_dir)
        return

    print("\n模型选择")
    if last_model:
        print("上次模型：" + last_model + ("  [本地]" if last_model_dir else "  [Hugging Face]"))
        choice = prompt_input("回车沿用上次模型；输入 l=检索本地、h=搜索 Hugging Face、m=手动输入：").strip().lower()
        if not choice:
            if last_model_dir and not os.path.exists(os.path.expanduser(last_model_dir)):
                print("上次本地模型路径不存在，请重新选择。")
            else:
                selected_model = last_model
                if last_model_dir:
                    try:
                        selected_model = local_id(last_model_dir)
                    except ValueError as exc:
                        print("无法唯一识别上次本地模型：" + str(exc))
                        choice = "l"
                        selected_model = ""
                    if selected_model and selected_model != last_model:
                        print("已更新上次模型标识（现在包含量化版本）：" + selected_model)
                if selected_model:
                    save(selected_model, last_model_dir)
                    return
    else:
        choice = prompt_input("请选择模型来源：l=检索本地模型、h=搜索 Hugging Face、m=手动输入：").strip().lower()

    while True:
        if choice == "l":
            result = choose_local()
            if result:
                save(result[0], result[1])
                return
        elif choice == "h":
            result = hf_search()
            if result:
                save(result[0], result[1])
                return
        elif choice == "m":
            value = prompt_input("输入 Hugging Face OWNER/REPO[:VARIANT] 或本地路径：").strip()
            if value:
                result = manual_path_or_id(value)
                if result:
                    save(result[0], result[1])
                    return
        else:
            print("请输入 l、h 或 m。")
        choice = prompt_input("重新选择：l=本地、h=在线搜索、m=手动输入、q=退出：").strip().lower()
        if choice == "q":
            sys.exit(130)


try:
    app_preferences = read_app_preferences()
    app_model_files = app_preferences.get("localModelFiles", {})
    app_models = {
        key: os.path.expanduser(path)
        for path in app_preferences.get("localModels", [])
        if (key := path_key(path))
    }
    last_model_dir = app_models.get(path_key(last_model_dir), last_model_dir)
    main()
except KeyboardInterrupt:
    print("\n已取消。", file=sys.stderr)
    sys.exit(130)
except (EOFError, RuntimeError) as exc:
    print("\n交互输入失败：" + str(exc), file=sys.stderr)
    sys.exit(1)
except (OSError, ValueError, plistlib.InvalidFileException) as exc:
    print("\n读取 Splash.app 模型配置失败：" + str(exc), file=sys.stderr)
    sys.exit(1)
PY

MODEL="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["model"])' "$MODEL_RESULT")"
MODEL_DIR="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("model_dir", ""))' "$MODEL_RESULT")"
read -r IMAGE_MODE KV_FORMAT REASONING_EFFORT MAX_CONCURRENT_REQUESTS PREFERRED_KV PREFERRED_EFFORT < <(python3 -c '
import json, sys
s = json.load(open(sys.argv[1]))
print(s["image_mode"], s["kv_format"], s["reasoning_effort"], s["max_concurrent_requests"],
      s["preferred_kv"], s["preferred_effort"])
' "$MODEL_RESULT")

# Older CLIs can still use their defaults. Reject unsupported overrides before stopping a service.
TUNING_ARGS=()
add_tuning_option() {
  if [[ "$splash_help" == *"$1"* ]]; then
    TUNING_ARGS+=("$1" "$2")
  elif [[ "$2" != "$3" ]]; then
    echo "当前 Splash CLI 未确认支持 $1，请升级 Splash 或恢复默认值 $3。" >&2
    exit 2
  fi
}
add_tuning_option --kv-format "$KV_FORMAT" int8
add_tuning_option --max-concurrent-requests "$MAX_CONCURRENT_REQUESTS" 4
if [[ "$REASONING_EFFORT" != auto ]]; then
  add_tuning_option --default-reasoning-effort "$REASONING_EFFORT" auto
fi
unset splash_help

# Validate local dependencies before prompting for secrets or touching a running service.
if [[ -n "$MODEL_DIR" ]]; then
  python3 "$SCRIPT_DIR/lib/splash_dependencies.py" "$MODEL_RESULT" --draft-model "$CLI_DRAFT_MODEL"
elif [[ -n "$CLI_DRAFT_MODEL" ]]; then
  echo '--draft-model 仅支持本地模型，请指定 --model-dir。' >&2
  exit 2
fi
DRAFT_DIR="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["draft_dir"])' "$MODEL_RESULT")"
MMPROJ="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["mmproj"])' "$MODEL_RESULT")"
IMAGE_ENABLED="$(python3 -c 'import json,sys; print(int(json.load(open(sys.argv[1]))["image_enabled"]))' "$MODEL_RESULT")"

# 3) API key: use Keychain when available; allow SSH sessions to continue safely.
MANUAL_KEY=0
generate_key() {
  API_KEY="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
  if save_key "$API_KEY"; then
    echo "已生成 API Key 并保存到 macOS 钥匙串。"
  elif [[ ! -t 1 ]]; then
    echo "无法保存新 API Key，请在交互终端中完成首次启动。" >&2
    exit 1
  else
    show_keychain_save_warning
    MANUAL_KEY=1
  fi
  if [[ -t 1 ]]; then
    printf '请复制保存本次 API Key：%s\n' "$API_KEY"
  fi
}

if [[ "$USE_APP_KEY" -eq 1 ]]; then
  if ! get_saved_key Splash 'API key'; then
    echo "无法读取 Splash.app 的钥匙串条目：$KEYCHAIN_READ_ERROR" >&2
    show_keychain_unlock_help >&2
    exit 1
  fi
  API_KEY="$SAVED_KEY"
  if [[ -z "$API_KEY" ]]; then
    echo 'Splash.app 的钥匙串条目里没有 API Key。请在 App 中检查。' >&2
    exit 1
  fi
elif [[ "$AUTO" -eq 1 ]]; then
  if ! get_saved_key "$KEYCHAIN_SERVICE" "$KEYCHAIN_ACCOUNT"; then
    echo "自动模式无法读取之前保存的 API Key：$KEYCHAIN_READ_ERROR" >&2
    show_keychain_unlock_help >&2
    if [[ ! -t 0 ]]; then
      echo "请在交互式终端手动输入原 API Key 后再启动。" >&2
      exit 1
    fi
    echo "请手动输入原 API Key；不会自动生成新密钥，也不会打印输入内容。" >&2
    read -r -s -p "Splash API Key：" API_KEY
    echo
    if [[ -z "$API_KEY" ]]; then
      echo "API Key 不能为空；已取消启动。" >&2
      exit 1
    fi
    MANUAL_KEY=1
    echo "本次使用手动输入的 API Key，钥匙串仍不可读；下次启动可能需要再次输入。"
  fi

  if [[ "$KEYCHAIN_READABLE" -eq 0 ]]; then
    : # API_KEY was entered manually above.
  elif [[ "$SAVED_KEY" == "$DISABLED_SENTINEL" ]]; then
    API_KEY=""
  elif [[ -n "$SAVED_KEY" ]]; then
    API_KEY="$SAVED_KEY"
  else
    generate_key
  fi
else
  if ! get_saved_key "$KEYCHAIN_SERVICE" "$KEYCHAIN_ACCOUNT"; then
    echo
    echo "警告：无法读取之前保存的 API Key：$KEYCHAIN_READ_ERROR"
    show_keychain_unlock_help
    echo "你仍可继续启动：输入一个新的 API Key，或直接回车生成仅供本次启动使用的密钥。"
    echo "本次密钥若无法写入钥匙串，下次运行时需要重新输入。"
  fi

  echo
  if [[ "$KEYCHAIN_READABLE" -eq 1 ]]; then
    if [[ "$SAVED_KEY" == "$DISABLED_SENTINEL" ]]; then
      echo "当前认证状态：关闭"
    elif [[ -n "$SAVED_KEY" ]]; then
      echo "当前已有 API Key（已保存在 macOS 钥匙串，不显示明文）。"
    else
      echo "尚无已保存的 API Key；直接回车将自动生成一个。"
    fi
    read -r -s -p "输入新的 API Key（回车沿用上次；输入 - 关闭认证）：" key_input
  else
    read -r -s -p "输入新的 API Key（回车生成本次临时密钥；输入 - 关闭认证）：" key_input
  fi
  echo

  if [[ -z "$key_input" ]]; then
    if [[ "$KEYCHAIN_READABLE" -eq 1 && "$SAVED_KEY" == "$DISABLED_SENTINEL" ]]; then
      API_KEY=""
    elif [[ "$KEYCHAIN_READABLE" -eq 1 && -n "$SAVED_KEY" ]]; then
      API_KEY="$SAVED_KEY"
    else
      generate_key
    fi
  elif [[ "$key_input" == "-" ]]; then
    if [[ "$BIND_HOST" != 127.0.0.1 ]]; then
      echo '网络监听需要 API Key。请设置密钥，或用 --local 启动。' >&2
      exit 1
    fi
    API_KEY=""
    if save_key "$DISABLED_SENTINEL"; then
      echo "已关闭 API Key 认证，并保存设置。"
    else
      show_keychain_save_warning
      echo "本次启动已关闭 API Key 认证；该设置不会持久保存。"
    fi
  else
    API_KEY="$key_input"
    if save_key "$API_KEY"; then
      echo "新的 API Key 已保存到 macOS 钥匙串。"
    else
      show_keychain_save_warning
      MANUAL_KEY=1
    fi
  fi
fi

# Never inherit disabled authentication from a previous loopback-only run.
if [[ "$BIND_HOST" != 127.0.0.1 && -z "$API_KEY" ]]; then
  if [[ ! -t 0 ]]; then
    echo "网络监听需要 API Key；请在交互终端输入密钥，或使用 --local。" >&2
    exit 1
  fi
  echo "上次关闭了本机认证。本次网络监听必须输入 API Key。" >&2
  read -r -s -p "Splash API Key：" API_KEY
  echo
  if [[ -z "$API_KEY" ]]; then
    echo "API Key 不能为空；已取消启动。" >&2
    exit 1
  fi
  MANUAL_KEY=1
fi

# 4) Port selection.
if [[ -n "$CLI_PORT" || "$AUTO" -eq 1 ]]; then
  PORT="${CLI_PORT:-8000}"
else
  while true; do
    read -r -p "服务端口 [默认 8000]：" port_input
    if PORT=$(parse_port "${port_input:-8000}"); then
      break
    fi
    echo "请输入 1-65535 之间的端口。"
  done
fi

# Use the same lock and process identity checks as an explicit per-port stop.
SERVE_LOCK="$HOME/Library/Application Support/Splash/runtime/serve-$PORT.lock"
if [[ -f "$SERVE_LOCK" ]]; then
  bash "${BASH_SOURCE[0]}" --stop --port "$PORT"
fi

# A loading instance may not have opened its TCP listener yet.
PORT_HAS_SPLASH=$(PYTHONPATH="$SCRIPT_DIR/lib${PYTHONPATH:+:$PYTHONPATH}" python3 - "$PORT" <<'PY'
import sys
import splash_process

print(int(splash_process.has_port_instance(int(sys.argv[1]))))
PY
)
if [[ "$PORT_HAS_SPLASH" == 1 ]] ||
   /usr/sbin/lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1 ||
   { [[ -f "$SERVE_LOCK" ]] && /usr/sbin/lsof -nP "$SERVE_LOCK" >/dev/null 2>&1; }; then
  echo "端口 $PORT 或对应启动锁仍被占用，请检查后重试或更换端口。" >&2
  /usr/sbin/lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >&2 || true
  exit 1
fi

# 5) Apply the macOS system GPU wired-memory limit if it differs.
if ! ACTUAL_GPU_LIMIT=$(/usr/sbin/sysctl -n iogpu.wired_limit_mb 2>/dev/null); then
  echo "错误：当前 macOS 未提供 iogpu.wired_limit_mb，无法设置系统级 GPU 上限。" >&2
  exit 1
fi

if [[ "$ACTUAL_GPU_LIMIT" != "$GPU_LIMIT_MB" ]]; then
  echo "准备设置系统级 GPU wired limit：${MEMORY_GB} GiB (${GPU_LIMIT_MB} MiB)"
  sudo /usr/sbin/sysctl -w "iogpu.wired_limit_mb=$GPU_LIMIT_MB"
  ACTUAL_GPU_LIMIT=$(/usr/sbin/sysctl -n iogpu.wired_limit_mb)
  if [[ "$ACTUAL_GPU_LIMIT" != "$GPU_LIMIT_MB" ]]; then
    echo "错误：系统级 GPU 上限设置后校验不一致。期望 $GPU_LIMIT_MB，实际 $ACTUAL_GPU_LIMIT。" >&2
    exit 1
  fi
fi

# Save the last selected model and preferences only after validation.
save_model_config

# Splash uses binary G units too. This caps Splash's Metal allocation budget.
ARGS=(serve --model "$MODEL" --port "$PORT" --host "$BIND_HOST" --max-memory "${MEMORY_GB}G")
if (( ${#TUNING_ARGS[@]} )); then
  ARGS+=("${TUNING_ARGS[@]}")
fi
if [[ "$CACHE_FLAG_SUPPORTED" == 1 ]]; then
  ARGS+=(--expert-file-cache "$EXPERT_FILE_CACHE")
fi
if [[ "$BIND_HOST" != 127.0.0.1 ]]; then
  ARGS+=(--allowed-host "$PUBLIC_HOST" --allowed-origin '*')
fi
if [[ -n "$MODEL_DIR" ]]; then
  ARGS+=(--model-dir "$MODEL_DIR")
fi
if [[ -n "$DRAFT_DIR" ]]; then
  ARGS+=(--draft-model "$DRAFT_DIR")
fi
if [[ "$IMAGE_ENABLED" == 0 ]]; then
  ARGS+=(--language-only)
elif [[ -n "$MMPROJ" ]]; then
  ARGS+=(--mmproj "$MMPROJ")
fi
while IFS= read -r -d '' arg; do
  ARGS+=("$arg")
done < <(python3 -c 'import json,sys; sys.stdout.buffer.write(b"".join(arg.encode() + b"\0" for arg in json.load(open(sys.argv[1]))["app_args"]))' "$MODEL_RESULT")

if [[ -n "$API_KEY" ]]; then
  export SPLASH_API_KEY="$API_KEY"
else
  unset SPLASH_API_KEY || true
fi

echo
echo "=============================================="
echo "启动 Splash"
echo "模型：$MODEL"
if [[ -n "$MODEL_DIR" ]]; then echo "本地路径：$MODEL_DIR"; fi
if [[ -n "$DRAFT_DIR" ]]; then echo "草稿模型：$DRAFT_DIR"; fi
if [[ "$IMAGE_ENABLED" == 0 ]]; then
  echo '图片识别：关闭（纯文本）'
elif [[ -n "$MMPROJ" ]]; then
  echo "图片识别：开启 · $MMPROJ"
else
  echo '图片识别：由模型文件决定'
fi
echo "KV 缓存：$KV_FORMAT · 默认思考：$REASONING_EFFORT · 最大并发：$MAX_CONCURRENT_REQUESTS"
echo "macOS GPU 上限：${MEMORY_GB} GiB (${GPU_LIMIT_MB} MiB)"
echo "Splash Metal 上限：${MEMORY_GB}G"
if [[ "$CACHE_FLAG_SUPPORTED" == 1 ]]; then
  echo "专家文件缓存：$EXPERT_FILE_CACHE"
else
  echo "专家文件缓存：off（当前 CLI 未确认支持该参数，沿用原有行为）"
fi
echo "监听：$BIND_HOST:$PORT"
if [[ "$USE_APP_KEY" -eq 1 ]]; then
  echo "API Key：已启用（Splash.app 钥匙串）"
elif [[ "$MANUAL_KEY" -eq 1 ]]; then
  echo "API Key：已启用（仅本次使用）"
elif [[ -n "$API_KEY" ]]; then
  echo "API Key：已启用（保存在 macOS 钥匙串）"
else
  echo "API Key：未启用"
fi
echo "Web UI：http://127.0.0.1:$PORT"
if [[ "$BIND_HOST" != 127.0.0.1 ]]; then
  echo "公网映射地址：${PUBLIC_HOST}（公网端口由转发规则决定）"
  echo '允许的浏览器来源：*'
fi
echo "=============================================="

cleanup
LOG_FILE="$HOME/Library/Logs/TTYTools/splash-$PORT.log"
exec python3 - "$PORT" "$FOREGROUND" "$LOG_FILE" splash "${ARGS[@]}" <<'PY'
import json
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

port, foreground, log_name = sys.argv[1:4]
command = sys.argv[4:]
record = Path.home() / "Library/Application Support/Splash/runtime" / f"serve-{port}.json"

if foreground != "1":
    log_path = Path(log_name)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with log_path.open("a", encoding="utf-8", buffering=1) as log:
            log.write(f"\n\n===== TTYTools 后台启动 · {datetime.now().astimezone().isoformat(timespec='seconds')} =====\n")
            log.write(f"端口：{port}\n")
            log.write(f"启动命令：{' '.join(command)}\n")
            process = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
    except OSError as exc:
        sys.exit(f"无法在后台启动 Splash：{exc}")

    time.sleep(0.8)
    exit_code = process.poll()
    if exit_code not in (None, 0):
        print(f"Splash 后台启动失败（状态码 {exit_code}）。最近日志：", file=sys.stderr)
        try:
            print("\n".join(log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-40:]), file=sys.stderr)
        except OSError:
            pass
        sys.exit(exit_code)

    print("Splash 已提交后台运行。")
    print(f"PID：{process.pid}")
    print(f"日志：{log_path}")
    print(f"实时查看日志：./start-splash.sh --logs --port {port}")
    print(f"查看启动状态：./start-splash.sh --status --port {port}")
    print(f"停止服务：./start-splash.sh --stop --port {port}")
    sys.exit(0)

# Foreground mode preserves the original attached process and live log output.
started = time.monotonic()
process = subprocess.Popen(command, start_new_session=True)
stopping = False


def forward_signal(signum, _frame):
    global stopping
    stopping = True
    if process.poll() is None:
        process.send_signal(signum)


signal.signal(signal.SIGINT, forward_signal)
signal.signal(signal.SIGTERM, forward_signal)
last_message = ""
last_print = 0.0

try:
    while process.poll() is None:
        elapsed = time.monotonic() - started
        try:
            status = json.loads(record.read_bytes())
        except (OSError, ValueError):
            status = {}
        if status.get("pid") != process.pid:
            status = {}

        phase = status.get("phase", "starting")
        if phase == "ready":
            print(f"[4/4] 已就绪 · 启动耗时 {elapsed:.0f}s · 端口 {port}", flush=True)
            break
        if phase == "loading":
            message = "[2/4] 正在装载模型权重"
        elif phase == "warming":
            warmup = status.get("warmup", {})
            steps = warmup.get("steps", 0)
            if steps > 0:
                done = max(0, min(steps, warmup.get("steps_done", 0)))
                filled = done * 20 // steps
                bar = "#" * filled + "-" * (20 - filled)
                message = f"[3/4] 正在预热 [{bar}] {done}/{steps} ({done * 100 // steps}%)"
            else:
                message = "[3/4] 正在预热"
        elif phase == "failed":
            break
        else:
            message = "[1/4] 正在准备模型文件与草稿模型"
        if message != last_message or elapsed - last_print >= 5:
            print(f"{message} · 已等待 {elapsed:.0f}s", flush=True)
            last_message = message
            last_print = elapsed
        time.sleep(0.3)
finally:
    code = process.wait()

exit_code = code if code >= 0 else 128 - code
if exit_code and not stopping:
    print(f"Splash 退出（状态码 {exit_code}）。请查看上方日志。", file=sys.stderr)
sys.exit(exit_code)
PY
