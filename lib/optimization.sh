#!/usr/bin/env bash
#
# TTYTools AI Lite Mode
#
# Conservative and reversible actions only:
# - Disable Spotlight indexing on a user-selected external model volume.
# - Inspect memory-heavy processes.
# - Open Login Items settings for manual review.
#
# Never modifies SIP, system LaunchDaemons, thermal management, SSH, or
# the internal startup volume.
#

TTYTOOLS_OPT_STATE_DIR="${HOME}/Library/Application Support/TTYTools/optimization"
TTYTOOLS_OPT_STATE_FILE="$TTYTOOLS_OPT_STATE_DIR/spotlight-volumes.txt"

ttytools_opt_pause() {
  printf "\n"
  read -r -p "按回车返回精简模式菜单..." _
}

ttytools_opt_require_macos() {
  if [ "$(uname -s)" != "Darwin" ]; then
    printf "\n此功能仅支持 macOS。\n"
    return 1
  fi
  return 0
}

ttytools_opt_memory_report() {
  ttytools_opt_require_macos || return

  printf "\033[1;36m内存压力\033[0m\n"
  if command -v memory_pressure >/dev/null 2>&1; then
    memory_pressure | sed -n '1,6p'
  else
    printf "当前系统没有 memory_pressure 命令。\n"
  fi

  printf "\n\033[1;36m当前 RSS 最高的 15 个进程（MB）\033[0m\n"
  ps -axo pid=,rss=,comm= 2>/dev/null \
    | sort -k2,2nr \
    | head -n 15 \
    | awk '{
        pid=$1;
        rss=$2;
        $1="";
        $2="";
        sub(/^[ \t]+/, "");
        printf "%-7s %9.1f MB  %s\n", pid, rss/1024, $0;
      }'
  printf "\n提示：RSS 是进程驻留内存，多个进程可能共享内存映射；不要把 RSS 简单相加当成实际可回收内存。\n"
  ttytools_opt_pause
}

ttytools_opt_is_model_volume() {
  local volume="$1"
  local child
  for child in "$volume"/*; do
    [ -d "$child" ] || continue
    case "${child##*/}" in
      模型|Models|models|AI|ai|LLM|llm|ollama|HuggingFace|huggingface|GGUF|gguf)
        return 0
        ;;
    esac
  done
  return 1
}

ttytools_opt_scan_external_volumes() {
  TTYTOOLS_OPT_VOLUMES=()
  TTYTOOLS_OPT_VOLUME_COUNT=0

  local volume
  local info
  for volume in /Volumes/*; do
    [ -d "$volume" ] || continue
    info="$(/usr/sbin/diskutil info "$volume" 2>/dev/null || true)"
    if printf "%s\n" "$info" | grep -Eiq 'Device Location:[[:space:]]*External'; then
      TTYTOOLS_OPT_VOLUMES[$TTYTOOLS_OPT_VOLUME_COUNT]="$volume"
      TTYTOOLS_OPT_VOLUME_COUNT=$((TTYTOOLS_OPT_VOLUME_COUNT + 1))
    fi
  done
}

ttytools_opt_apply_spotlight() {
  ttytools_opt_require_macos || return

  if ! command -v mdutil >/dev/null 2>&1 || ! command -v diskutil >/dev/null 2>&1; then
    printf "\n找不到 macOS 自带的 mdutil 或 diskutil。\n"
    ttytools_opt_pause
    return
  fi

  ttytools_opt_scan_external_volumes
  if [ "$TTYTOOLS_OPT_VOLUME_COUNT" -eq 0 ]; then
    printf "\n没有检测到已挂载的外置物理磁盘。\n"
    printf "本功能只处理外置磁盘，不会关闭 Mac 内置启动盘的 Spotlight。\n"
    ttytools_opt_pause
    return
  fi

  printf "\n选择专门存放模型的外置磁盘：\n"
  local index=1
  local volume
  for volume in "${TTYTOOLS_OPT_VOLUMES[@]}"; do
    if ttytools_opt_is_model_volume "$volume"; then
      printf "  %s. %s  [检测到模型目录]\n" "$index" "$volume"
    else
      printf "  %s. %s\n" "$index" "$volume"
    fi
    index=$((index + 1))
  done
  printf "  0. 返回\n"
  printf "\n注意：关闭的是所选磁盘整个卷的 Spotlight 索引，不是单个文件夹。\n"
  printf "该磁盘上的 Spotlight 搜索结果可能不再更新；不要选择同时存放日常文档的磁盘。\n"

  local choice
  read -r -p "请选择磁盘 [0-$TTYTOOLS_OPT_VOLUME_COUNT]：" choice
  case "$choice" in
    0|"") return ;;
    *[!0-9]*)
      printf "\n输入无效。\n"
      ttytools_opt_pause
      return
      ;;
  esac

  if [ "$choice" -lt 1 ] || [ "$choice" -gt "$TTYTOOLS_OPT_VOLUME_COUNT" ]; then
    printf "\n选项超出范围。\n"
    ttytools_opt_pause
    return
  fi

  volume="${TTYTOOLS_OPT_VOLUMES[$((choice - 1))]}"
  printf "\n目标磁盘：%s\n" "$volume"

  local status
  status="$(mdutil -s "$volume" 2>&1 || true)"
  printf "%s\n" "$status"

  if printf "%s\n" "$status" | grep -Eiq 'Indexing[[:space:]]+disabled|Indexing and searching disabled'; then
    printf "\n该磁盘的 Spotlight 索引已经关闭，无需修改。\n"
    ttytools_opt_pause
    return
  fi

  if ! printf "%s\n" "$status" | grep -Eiq 'Indexing[[:space:]]+enabled'; then
    printf "\n无法确认该磁盘的索引状态，为避免误操作，本次不做修改。\n"
    ttytools_opt_pause
    return
  fi

  if [ -f "$TTYTOOLS_OPT_STATE_FILE" ] && grep -Fqx "$volume" "$TTYTOOLS_OPT_STATE_FILE"; then
    printf "\n该磁盘已经由 TTYTools 管理。若要重新应用，请先恢复再操作。\n"
    ttytools_opt_pause
    return
  fi

  printf "\n本操作只停止该外置磁盘的 Spotlight 索引，不删除已有索引文件。\n"
  printf "主要减少模型文件扫描带来的后台磁盘/CPU 活动，不保证释放固定数量的 RAM。\n"
  local answer
  read -r -p "确认关闭此磁盘的 Spotlight 索引？[y/N] " answer
  case "$answer" in
    y|Y|yes|YES) ;;
    *) printf "\n已取消，没有修改。\n"; ttytools_opt_pause; return ;;
  esac

  mkdir -p "$TTYTOOLS_OPT_STATE_DIR" || {
    printf "\n无法创建状态目录：%s\n" "$TTYTOOLS_OPT_STATE_DIR"
    ttytools_opt_pause
    return
  }

  printf "\n需要管理员权限来修改 Spotlight 索引状态。\n"
  sudo -v || {
    printf "\n未获得管理员权限，没有修改。\n"
    ttytools_opt_pause
    return
  }

  if sudo mdutil -i off "$volume"; then
    printf "%s\n" "$volume" >> "$TTYTOOLS_OPT_STATE_FILE"
    printf "\n已关闭索引，并记录原状态。以后可在精简模式中恢复。\n"
    printf "当前状态：\n"
    mdutil -s "$volume" 2>&1
  else
    printf "\n关闭索引失败，没有写入恢复记录。\n"
  fi
  ttytools_opt_pause
}

ttytools_opt_restore_spotlight() {
  ttytools_opt_require_macos || return

  if [ ! -s "$TTYTOOLS_OPT_STATE_FILE" ]; then
    printf "\n没有 TTYTools 记录的 Spotlight 修改需要恢复。\n"
    ttytools_opt_pause
    return
  fi

  printf "\n将恢复 TTYTools 曾经关闭索引的外置磁盘。\n"
  printf "未挂载的磁盘会保留在恢复清单中，等重新连接后再恢复。\n"
  local answer
  read -r -p "确认恢复 Spotlight 索引？[y/N] " answer
  case "$answer" in
    y|Y|yes|YES) ;;
    *) printf "\n已取消。\n"; ttytools_opt_pause; return ;;
  esac

  sudo -v || {
    printf "\n未获得管理员权限，没有修改。\n"
    ttytools_opt_pause
    return
  }

  local temp_file="${TTYTOOLS_OPT_STATE_FILE}.tmp.$$"
  : > "$temp_file" || {
    printf "\n无法创建临时恢复清单。\n"
    ttytools_opt_pause
    return
  }

  local volume
  while IFS= read -r volume; do
    [ -n "$volume" ] || continue
    if [ ! -d "$volume" ]; then
      printf "%s\n" "$volume" >> "$temp_file"
      printf "未挂载，保留待恢复：%s\n" "$volume"
    elif sudo mdutil -i on "$volume"; then
      printf "已恢复索引：%s\n" "$volume"
    else
      printf "恢复失败，保留待重试：%s\n" "$volume"
      printf "%s\n" "$volume" >> "$temp_file"
    fi
  done < "$TTYTOOLS_OPT_STATE_FILE"

  if [ -s "$temp_file" ]; then
    mv "$temp_file" "$TTYTOOLS_OPT_STATE_FILE"
    printf "\n仍有磁盘未恢复，清单已保留。\n"
  else
    rm -f "$temp_file" "$TTYTOOLS_OPT_STATE_FILE"
    printf "\n所有 TTYTools 修改均已恢复。\n"
  fi
  ttytools_opt_pause
}

ttytools_opt_show_status() {
  ttytools_opt_require_macos || return

  if [ ! -s "$TTYTOOLS_OPT_STATE_FILE" ]; then
    printf "\n当前没有由 TTYTools 修改的 Spotlight 磁盘。\n"
  else
    printf "\nTTYTools 管理的磁盘状态：\n"
    local volume
    while IFS= read -r volume; do
      [ -n "$volume" ] || continue
      printf "\n%s\n" "$volume"
      if [ -d "$volume" ]; then
        mdutil -s "$volume" 2>&1
      else
        printf "当前未挂载，恢复时会保留此记录。\n"
      fi
    done < "$TTYTOOLS_OPT_STATE_FILE"
  fi
  ttytools_opt_pause
}

ttytools_opt_open_login_items() {
  ttytools_opt_require_macos || return

  printf "\n打开「系统设置 → 通用 → 登录项与扩展」。\n"
  printf "优先检查不需要的第三方更新助手、菜单栏常驻程序和后台同步程序。\n"
  printf "不要关闭 SSH、网络、GPU/温控相关组件；需要使用的 oMLX、Splash、DSH 也应保留。\n"
  printf "建议先逐项关闭，观察内存和功能，再决定是否长期禁用。\n\n"

  open "x-apple.systempreferences:com.apple.LoginItems-Settings.extension" 2>/dev/null || open -a "System Settings"
  ttytools_opt_pause
}

ttytools_optimization_menu() {
  ttytools_opt_require_macos || {
    ttytools_opt_pause
    return
  }

  while true; do
    clear 2>/dev/null || true
    if command -v show_header >/dev/null 2>&1; then
      show_header
    fi
    printf "\n\033[1;33mAI 精简模式\033[0m\n"
    printf "只执行保守、可恢复的优化，不修改 SIP 或系统关键服务。\n\n"
    printf "  1. 停止指定外置模型磁盘的 Spotlight 索引\n"
    printf "  2. 查看内存压力和高内存进程\n"
    printf "  3. 打开登录项设置（手动精简后台自启动）\n"
    printf "  4. 查看精简状态\n"
    printf "  5. 恢复 TTYTools 修改\n"
    printf "  0. 返回主菜单\n\n"

    local choice
    read -r -p "请选择功能 [0-5]：" choice || return

    case "$choice" in
      1) ttytools_opt_apply_spotlight ;;
      2) ttytools_opt_memory_report ;;
      3) ttytools_opt_open_login_items ;;
      4) ttytools_opt_show_status ;;
      5) ttytools_opt_restore_spotlight ;;
      0) return ;;
      *)
        printf "\n无效选项，请输入 0-5。\n"
        sleep 1
        ;;
    esac
  done
}
