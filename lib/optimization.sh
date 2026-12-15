#!/usr/bin/env bash
#
# TTYTools AI Lite Mode
#
# Manages only reversible, non-Apple per-user LaunchAgents and Spotlight
# indexing on explicitly selected external model volumes.
# Never modifies LaunchDaemons, SIP, SSH, networking, GPU or thermal services.
#

TTYTOOLS_OPT_STATE_DIR="${HOME}/Library/Application Support/TTYTools/optimization"
TTYTOOLS_OPT_SPOTLIGHT_STATE_FILE="$TTYTOOLS_OPT_STATE_DIR/spotlight-volumes.txt"
TTYTOOLS_OPT_AGENT_STATE_FILE="$TTYTOOLS_OPT_STATE_DIR/launch-agents.tsv"
TTYTOOLS_OPT_SIRI_STATE_FILE="$TTYTOOLS_OPT_STATE_DIR/siri-preferences.tsv"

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

ttytools_opt_ensure_state_dir() {
  mkdir -p "$TTYTOOLS_OPT_STATE_DIR" || {
    printf "\n无法创建状态目录：%s\n" "$TTYTOOLS_OPT_STATE_DIR"
    return 1
  }
  return 0
}

ttytools_opt_memory_report() {
  ttytools_opt_require_macos || return

  printf "\033[1;36m内存压力\033[0m\n"
  if command -v memory_pressure >/dev/null 2>&1; then
    memory_pressure | sed -n '1,8p'
  else
    printf "当前系统没有 memory_pressure 命令。\n"
  fi

  printf "\n\033[1;36m当前 RSS 最高的 20 个进程（MB）\033[0m\n"
  ps -axo pid=,rss=,comm= 2>/dev/null \
    | sort -k2,2nr \
    | head -n 20 \
    | awk '{
        pid=$1;
        rss=$2;
        $1="";
        $2="";
        sub(/^[ \t]+/, "");
        printf "%-7s %9.1f MB  %s\n", pid, rss/1024, $0;
      }'
  printf "\nRSS 可能包含共享映射，不能直接把各进程 RSS 相加当作实际内存占用。\n"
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
    ttytools_opt_pause
    return
  fi

  printf "\n选择专门存放模型的外置磁盘：\n"
  local index=1
  local volume
  while [ "$index" -le "$TTYTOOLS_OPT_VOLUME_COUNT" ]; do
    volume="${TTYTOOLS_OPT_VOLUMES[$((index - 1))]}"
    if ttytools_opt_is_model_volume "$volume"; then
      printf "  %s. %s  [检测到模型目录]\n" "$index" "$volume"
    else
      printf "  %s. %s\n" "$index" "$volume"
    fi
    index=$((index + 1))
  done
  printf "  0. 返回\n"
  printf "\n这会关闭所选整个外置卷的 Spotlight 索引，不是只排除模型文件夹。\n"
  printf "不要选择还存放日常文档、且需要 Spotlight 搜索的磁盘。\n"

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

  if [ -f "$TTYTOOLS_OPT_SPOTLIGHT_STATE_FILE" ] && grep -Fqx "$volume" "$TTYTOOLS_OPT_SPOTLIGHT_STATE_FILE"; then
    printf "\n该磁盘已经由 TTYTools 管理。\n"
    ttytools_opt_pause
    return
  fi

  printf "\n该操作主要减少模型盘的索引扫描和后台 I/O，不保证释放固定数量的 RAM。\n"
  local answer
  read -r -p "确认关闭此磁盘的 Spotlight 索引？[y/N] " answer
  case "$answer" in
    y|Y|yes|YES) ;;
    *) printf "\n已取消，没有修改。\n"; ttytools_opt_pause; return ;;
  esac

  ttytools_opt_ensure_state_dir || {
    ttytools_opt_pause
    return
  }

  # Persist the rollback entry before changing the system.
  if ! printf "%s\n" "$volume" >> "$TTYTOOLS_OPT_SPOTLIGHT_STATE_FILE"; then
    printf "\n无法保存恢复记录，本次取消。\n"
    ttytools_opt_pause
    return
  fi

  printf "\n需要管理员权限修改 Spotlight 索引状态。\n"
  if ! sudo mdutil -i off "$volume"; then
    printf "\n关闭索引失败；恢复记录已保留，可在恢复菜单中重新启用。\n"
  else
    printf "\n已关闭索引。以后可通过「恢复所有 TTYTools 修改」重新启用。\n"
    mdutil -s "$volume" 2>&1
  fi
  ttytools_opt_pause
}

ttytools_opt_restore_spotlight() {
  [ -s "$TTYTOOLS_OPT_SPOTLIGHT_STATE_FILE" ] || return 0

  local temp_file="$TTYTOOLS_OPT_SPOTLIGHT_STATE_FILE.tmp.$$"
  : > "$temp_file" || return 1
  local volume
  local failed=0

  while IFS= read -r volume; do
    [ -n "$volume" ] || continue
    if [ ! -d "$volume" ]; then
      printf "%s\n" "$volume" >> "$temp_file"
      printf "未挂载，保留待恢复：%s\n" "$volume"
    elif sudo mdutil -i on "$volume"; then
      printf "已恢复 Spotlight：%s\n" "$volume"
    else
      printf "恢复失败，保留待重试：%s\n" "$volume"
      printf "%s\n" "$volume" >> "$temp_file"
      failed=1
    fi
  done < "$TTYTOOLS_OPT_SPOTLIGHT_STATE_FILE"

  if [ -s "$temp_file" ]; then
    mv "$temp_file" "$TTYTOOLS_OPT_SPOTLIGHT_STATE_FILE"
  else
    rm -f "$temp_file" "$TTYTOOLS_OPT_SPOTLIGHT_STATE_FILE"
  fi
  return "$failed"
}

ttytools_opt_agent_recorded() {
  local label="$1"
  local plist="$2"
  [ -f "$TTYTOOLS_OPT_AGENT_STATE_FILE" ] || return 1
  awk -F '\t' -v l="$label" -v p="$plist" '$1 == l && $2 == p { found=1 } END { exit !found }' "$TTYTOOLS_OPT_AGENT_STATE_FILE"
}

ttytools_opt_agent_disabled() {
  local domain="$1"
  local label="$2"
  launchctl print-disabled "$domain" 2>/dev/null \
    | grep -Fq "\"$label\" => disabled"
}

ttytools_opt_scan_agents() {
  TTYTOOLS_OPT_AGENT_LABELS=()
  TTYTOOLS_OPT_AGENT_PATHS=()
  TTYTOOLS_OPT_AGENT_LOADED=()
  TTYTOOLS_OPT_AGENT_COUNT=0

  local uid
  local domain
  local dir
  local plist
  local label

  uid="$(id -u)"
  domain="gui/$uid"

  for dir in "$HOME/Library/LaunchAgents" "/Library/LaunchAgents"; do
    [ -d "$dir" ] || continue
    for plist in "$dir"/*.plist; do
      [ -f "$plist" ] || continue
      label="$(/usr/libexec/PlistBuddy -c 'Print :Label' "$plist" 2>/dev/null || true)"
      [ -n "$label" ] || continue

      # Never offer Apple's own agents or entries already managed by TTYTools.
      case "$label" in
        com.apple.*|apple.*) continue ;;
      esac
      ttytools_opt_agent_recorded "$label" "$plist" && continue
      ttytools_opt_agent_disabled "$domain" "$label" && continue

      TTYTOOLS_OPT_AGENT_LABELS[$TTYTOOLS_OPT_AGENT_COUNT]="$label"
      TTYTOOLS_OPT_AGENT_PATHS[$TTYTOOLS_OPT_AGENT_COUNT]="$plist"
      if launchctl print "$domain/$label" >/dev/null 2>&1; then
        TTYTOOLS_OPT_AGENT_LOADED[$TTYTOOLS_OPT_AGENT_COUNT]="已加载"
      else
        TTYTOOLS_OPT_AGENT_LOADED[$TTYTOOLS_OPT_AGENT_COUNT]="未加载/按需启动"
      fi
      TTYTOOLS_OPT_AGENT_COUNT=$((TTYTOOLS_OPT_AGENT_COUNT + 1))
    done
  done
}

ttytools_opt_manage_agents() {
  ttytools_opt_require_macos || return
  ttytools_opt_scan_agents

  if [ "$TTYTOOLS_OPT_AGENT_COUNT" -eq 0 ]; then
    printf "\n没有发现可管理的第三方 LaunchAgent。\n"
    printf "新版 macOS 的部分后台项目由「登录项与扩展」管理，可用菜单 3 检查。\n"
    ttytools_opt_pause
    return
  fi

  printf "\n发现以下第三方 LaunchAgent（不包含 Apple 系统服务）：\n"
  local index=0
  while [ "$index" -lt "$TTYTOOLS_OPT_AGENT_COUNT" ]; do
    printf "  %s. %s [%s]\n     %s\n" \
      "$((index + 1))" \
      "${TTYTOOLS_OPT_AGENT_LABELS[$index]}" \
      "${TTYTOOLS_OPT_AGENT_LOADED[$index]}" \
      "${TTYTOOLS_OPT_AGENT_PATHS[$index]}"
    index=$((index + 1))
  done

  printf "\n禁用后会阻止该 LaunchAgent 在当前用户 GUI 会话中继续加载，并在登录后持续生效。\n"
  printf "可能影响对应软件的同步、更新、菜单栏或后台功能。不要禁用你正在使用的 oMLX、Splash、DSH、输入法、网络/安全软件。\n"
  local choice
  read -r -p "输入要禁用的编号（0 返回）：" choice
  case "$choice" in
    0|"") return ;;
    *[!0-9]*)
      printf "\n输入无效。\n"
      ttytools_opt_pause
      return
      ;;
  esac
  if [ "$choice" -lt 1 ] || [ "$choice" -gt "$TTYTOOLS_OPT_AGENT_COUNT" ]; then
    printf "\n编号超出范围。\n"
    ttytools_opt_pause
    return
  fi

  local selected=$((choice - 1))
  local label="${TTYTOOLS_OPT_AGENT_LABELS[$selected]}"
  local plist="${TTYTOOLS_OPT_AGENT_PATHS[$selected]}"
  local domain="gui/$(id -u)"
  printf "\n即将禁用：%s\n文件：%s\n" "$label" "$plist"
  local answer
  read -r -p "确认禁用并卸载此后台项？[y/N] " answer
  case "$answer" in
    y|Y|yes|YES) ;;
    *) printf "\n已取消。\n"; ttytools_opt_pause; return ;;
  esac

  ttytools_opt_ensure_state_dir || {
    ttytools_opt_pause
    return
  }
  if ! printf "%s\t%s\n" "$label" "$plist" >> "$TTYTOOLS_OPT_AGENT_STATE_FILE"; then
    printf "\n无法保存恢复记录，本次取消。\n"
    ttytools_opt_pause
    return
  fi

  if launchctl disable "$domain/$label"; then
    # disable is persistent; bootout removes an already-loaded instance now.
    launchctl bootout "$domain" "$plist" >/dev/null 2>&1 || true
    if launchctl print "$domain/$label" >/dev/null 2>&1; then
      printf "\n已设置为禁用，但服务仍显示已加载；可能需要注销当前用户或重启后完全停止。\n"
    else
      printf "\n已禁用并从当前用户会话卸载：%s\n" "$label"
    fi
    printf "恢复记录已保存。\n"
  else
    printf "\nlaunchctl 禁用失败，已保留恢复记录以便排查。\n"
  fi
  ttytools_opt_pause
}

ttytools_opt_restore_agents() {
  [ -s "$TTYTOOLS_OPT_AGENT_STATE_FILE" ] || return 0

  local temp_file="$TTYTOOLS_OPT_AGENT_STATE_FILE.tmp.$$"
  : > "$temp_file" || return 1
  local label
  local plist
  local domain="gui/$(id -u)"
  local failed=0

  while IFS="$(printf '\t')" read -r label plist; do
    [ -n "$label" ] || continue
    if ! launchctl enable "$domain/$label"; then
      printf "恢复启用状态失败：%s\n" "$label"
      printf "%s\t%s\n" "$label" "$plist" >> "$temp_file"
      failed=1
      continue
    fi

    if [ -f "$plist" ]; then
      if launchctl print "$domain/$label" >/dev/null 2>&1; then
        printf "已恢复（原服务已加载）：%s\n" "$label"
      elif launchctl bootstrap "$domain" "$plist"; then
        printf "已重新加载：%s\n" "$label"
      else
        printf "已解除禁用，但重新加载失败，保留重试记录：%s\n" "$label"
        printf "%s\t%s\n" "$label" "$plist" >> "$temp_file"
        failed=1
      fi
    else
      printf "已解除禁用；原 plist 已不存在：%s\n" "$label"
    fi
  done < "$TTYTOOLS_OPT_AGENT_STATE_FILE"

  if [ -s "$temp_file" ]; then
    mv "$temp_file" "$TTYTOOLS_OPT_AGENT_STATE_FILE"
  else
    rm -f "$temp_file" "$TTYTOOLS_OPT_AGENT_STATE_FILE"
  fi
  return "$failed"
}


ttytools_opt_siri_capture_pref() {
  local domain="$1"
  local key="$2"
  local value

  if value="$(defaults read "$domain" "$key" 2>/dev/null)"; then
    case "$value" in
      1|true|TRUE|yes|YES) value=true ;;
      0|false|FALSE|no|NO) value=false ;;
      *)
        printf "无法识别 Siri 偏好设置类型：%s / %s（值：%s）\n" "$domain" "$key" "$value" >&2
        return 1
        ;;
    esac
    printf "%s\t%s\t1\t%s\n" "$domain" "$key" "$value"
  else
    printf "%s\t%s\t0\t-\n" "$domain" "$key"
  fi
}

ttytools_opt_disable_siri() {
  ttytools_opt_require_macos || return

  if [ -s "$TTYTOOLS_OPT_SIRI_STATE_FILE" ]; then
    printf "\nSiri 已由 TTYTools 管理，原始设置备份仍在。请使用「恢复所有 TTYTools 修改」恢复后再重新操作。\n"
    ttytools_opt_pause
    return
  fi

  printf "\n本操作将关闭当前用户的 Siri，并同时关闭语音唤醒、键入 Siri 和锁屏 Siri。\n"
  printf "不会关闭听写（Dictation），不会禁用 Apple 系统守护进程，也不会安装管理描述文件。\n"
  printf "Siri 空闲时未必占用大量内存；此项主要用于停止 Siri 功能及相关监听，不承诺固定 RAM 节省量。\n\n"

  local answer
  read -r -p "确认关闭 Siri？[y/N] " answer
  case "$answer" in
    y|Y|yes|YES) ;;
    *) printf "\n已取消，没有修改。\n"; ttytools_opt_pause; return ;;
  esac

  ttytools_opt_ensure_state_dir || {
    ttytools_opt_pause
    return
  }

  local temp_file="$TTYTOOLS_OPT_SIRI_STATE_FILE.tmp.$$"
  (umask 077; : > "$temp_file") || {
    printf "\n无法创建 Siri 设置备份。\n"
    ttytools_opt_pause
    return
  }

  # Save exact prior presence/value for every Boolean preference before writing.
  if ! ttytools_opt_siri_capture_pref "com.apple.assistant.support" "Assistant Enabled" >> "$temp_file" ||
     ! ttytools_opt_siri_capture_pref "com.apple.Siri" "VoiceTriggerUserEnabled" >> "$temp_file" ||
     ! ttytools_opt_siri_capture_pref "com.apple.Siri" "TypeToSiriEnabled" >> "$temp_file" ||
     ! ttytools_opt_siri_capture_pref "com.apple.Siri" "LockscreenEnabled" >> "$temp_file" ||
     ! ttytools_opt_siri_capture_pref "com.apple.Siri" "StatusMenuVisible" >> "$temp_file"; then
    rm -f "$temp_file"
    printf "\n读取原始设置失败，没有修改 Siri。\n"
    ttytools_opt_pause
    return
  fi

  if ! mv "$temp_file" "$TTYTOOLS_OPT_SIRI_STATE_FILE"; then
    rm -f "$temp_file"
    printf "\n无法保存 Siri 设置备份，没有修改 Siri。\n"
    ttytools_opt_pause
    return
  fi

  local failed=0
  defaults write com.apple.assistant.support "Assistant Enabled" -bool false || failed=1
  defaults write com.apple.Siri VoiceTriggerUserEnabled -bool false || failed=1
  defaults write com.apple.Siri TypeToSiriEnabled -bool false || failed=1
  defaults write com.apple.Siri LockscreenEnabled -bool false || failed=1
  defaults write com.apple.Siri StatusMenuVisible -bool false || failed=1

  if [ "$failed" -ne 0 ]; then
    printf "\n部分 Siri 设置写入失败，正在尝试恢复修改前的设置……\n"
    ttytools_opt_restore_siri
    ttytools_opt_pause
    return
  fi

  local actual
  actual="$(defaults read com.apple.assistant.support "Assistant Enabled" 2>/dev/null || true)"
  if [ "$actual" != "0" ] && [ "$actual" != "false" ]; then
    printf "\nSiri 主开关未能验证为关闭状态。可能存在设备管理策略覆盖。\n"
    printf "正在尝试恢复修改前的设置……\n"
    ttytools_opt_restore_siri
    ttytools_opt_pause
    return
  fi

  printf "\n已写入当前用户的 Siri 关闭设置：\n"
  printf "  - Siri 主功能：关闭\n"
  printf "  - 语音唤醒：关闭\n"
  printf "  - 键入 Siri：关闭\n"
  printf "  - 锁屏 Siri：关闭\n"
  printf "  - 菜单栏 Siri 图标：隐藏\n"
  printf "\n设置备份已保存。部分 macOS 版本可能需要注销或重启后，相关界面和后台进程才完全刷新。\n"
  printf "可在「系统设置 → Siri」检查状态；若设备管理配置强制启用 Siri，用户偏好设置无法覆盖该策略。\n"
  ttytools_opt_pause
}

ttytools_opt_restore_siri() {
  [ -s "$TTYTOOLS_OPT_SIRI_STATE_FILE" ] || return 0

  local temp_file="$TTYTOOLS_OPT_SIRI_STATE_FILE.tmp.$$"
  (umask 077; : > "$temp_file") || return 1
  local domain
  local key
  local present
  local value
  local failed=0

  while IFS="$(printf '\t')" read -r domain key present value; do
    [ -n "$domain" ] || continue

    if [ "$present" = "1" ]; then
      if defaults write "$domain" "$key" -bool "$value"; then
        printf "已恢复 Siri 设置：%s / %s = %s\n" "$domain" "$key" "$value"
      else
        printf "%s\t%s\t%s\t%s\n" "$domain" "$key" "$present" "$value" >> "$temp_file"
        printf "恢复失败，保留重试记录：%s / %s\n" "$domain" "$key"
        failed=1
      fi
    else
      if defaults read "$domain" "$key" >/dev/null 2>&1; then
        if ! defaults delete "$domain" "$key" >/dev/null 2>&1; then
          printf "%s\t%s\t%s\t%s\n" "$domain" "$key" "$present" "$value" >> "$temp_file"
          printf "恢复原始未设置状态失败：%s / %s\n" "$domain" "$key"
          failed=1
          continue
        fi
      fi
      printf "已恢复原始未设置状态：%s / %s\n" "$domain" "$key"
    fi
  done < "$TTYTOOLS_OPT_SIRI_STATE_FILE"

  if [ -s "$temp_file" ]; then
    mv "$temp_file" "$TTYTOOLS_OPT_SIRI_STATE_FILE"
  else
    rm -f "$temp_file" "$TTYTOOLS_OPT_SIRI_STATE_FILE"
  fi
  return "$failed"
}


ttytools_opt_open_login_items() {
  ttytools_opt_require_macos || return

  printf "\n打开「系统设置 → 通用 → 登录项与扩展」。\n"
  printf "这里还会显示由新版 macOS 后台任务管理机制注册的项目，它们不一定有独立 LaunchAgent plist。\n"
  printf "优先检查不需要的第三方更新助手、菜单栏常驻程序和同步程序。\n"
  printf "保留 SSH、网络、安全软件、GPU/温控组件，以及你正在使用的模型服务。\n\n"
  open "x-apple.systempreferences:com.apple.LoginItems-Settings.extension" 2>/dev/null || open -a "System Settings"
  ttytools_opt_pause
}

ttytools_opt_show_status() {
  printf "\n\033[1;36mTTYTools 精简状态\033[0m\n"

  if [ -s "$TTYTOOLS_OPT_AGENT_STATE_FILE" ]; then
    printf "\n已由 TTYTools 禁用的第三方 LaunchAgent：\n"
    while IFS="$(printf '\t')" read -r label plist; do
      [ -n "$label" ] || continue
      printf "  %s\n    %s\n" "$label" "$plist"
    done < "$TTYTOOLS_OPT_AGENT_STATE_FILE"
  else
    printf "\n没有由 TTYTools 禁用的 LaunchAgent。\n"
  fi

  printf "\nSiri 状态："
  if [ -s "$TTYTOOLS_OPT_SIRI_STATE_FILE" ]; then
    local siri_enabled
    siri_enabled="$(defaults read com.apple.assistant.support "Assistant Enabled" 2>/dev/null || true)"
    if [ "$siri_enabled" = "0" ] || [ "$siri_enabled" = "false" ]; then
      printf "已由 TTYTools 关闭（可恢复）\n"
    else
      printf "存在 TTYTools 备份，但当前主开关不是关闭状态\n"
    fi
  else
    local siri_current
    siri_current="$(defaults read com.apple.assistant.support "Assistant Enabled" 2>/dev/null || true)"
    case "$siri_current" in
      0|false) printf "当前用户偏好为关闭\n" ;;
      1|true) printf "当前用户偏好为开启\n" ;;
      *) printf "未设置/无法判断，请在系统设置中确认\n" ;;
    esac
  fi

  if [ -s "$TTYTOOLS_OPT_SPOTLIGHT_STATE_FILE" ]; then
    printf "\n已由 TTYTools 关闭索引的外置磁盘：\n"
    local volume
    while IFS= read -r volume; do
      [ -n "$volume" ] || continue
      printf "  %s\n" "$volume"
      if [ -d "$volume" ]; then mdutil -s "$volume" 2>&1; fi
    done < "$TTYTOOLS_OPT_SPOTLIGHT_STATE_FILE"
  else
    printf "\n没有由 TTYTools 修改的 Spotlight 磁盘。\n"
  fi
  ttytools_opt_pause
}

ttytools_opt_restore_all() {
  ttytools_opt_require_macos || return

  if [ ! -s "$TTYTOOLS_OPT_AGENT_STATE_FILE" ] && [ ! -s "$TTYTOOLS_OPT_SPOTLIGHT_STATE_FILE" ] && [ ! -s "$TTYTOOLS_OPT_SIRI_STATE_FILE" ]; then
    printf "\n没有需要恢复的 TTYTools 修改。\n"
    ttytools_opt_pause
    return
  fi

  printf "\n将恢复 TTYTools 管理的 LaunchAgent、Siri 和 Spotlight 修改。\n"
  local answer
  read -r -p "确认恢复？[y/N] " answer
  case "$answer" in
    y|Y|yes|YES) ;;
    *) printf "\n已取消。\n"; ttytools_opt_pause; return ;;
  esac

  ttytools_opt_restore_agents
  local agent_result=$?
  ttytools_opt_restore_spotlight
  local spotlight_result=$?
  ttytools_opt_restore_siri
  local siri_result=$?

  if [ "$agent_result" -eq 0 ] && [ "$spotlight_result" -eq 0 ] && [ "$siri_result" -eq 0 ]; then
    printf "\n恢复操作已完成。\n"
  else
    printf "\n部分项目恢复失败，失败项目仍保留在状态记录中，可再次尝试。\n"
  fi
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
    printf "仅管理第三方用户后台项和指定外置模型盘；不碰 Apple 核心服务。\n\n"
    printf "  1. 扫描并禁用第三方后台启动项（可恢复）\n"
    printf "  2. 关闭 Siri（可恢复）\n"
    printf "  3. 关闭指定外置模型磁盘的 Spotlight 索引\n"
    printf "  4. 打开系统登录项设置（检查新版后台项目）\n"
    printf "  5. 查看内存压力和高内存进程\n"
    printf "  6. 查看当前精简状态\n"
    printf "  7. 恢复所有 TTYTools 修改\n"
    printf "  0. 返回主菜单\n\n"

    local choice
    read -r -p "请选择功能 [0-7]：" choice || return

    case "$choice" in
      1) ttytools_opt_manage_agents ;;
      2) ttytools_opt_disable_siri ;;
      3) ttytools_opt_apply_spotlight ;;
      4) ttytools_opt_open_login_items ;;
      5) ttytools_opt_memory_report ;;
      6) ttytools_opt_show_status ;;
      7) ttytools_opt_restore_all ;;
      0) return ;;
      *)
        printf "\n无效选项，请输入 0-7。\n"
        sleep 1
        ;;
    esac
  done
}
