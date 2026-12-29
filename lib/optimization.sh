#!/usr/bin/env bash
#
# TTYTools AI Lite Mode
#
# Manages selected user LaunchAgents, Apple service preferences, the
# explicitly requested AVConference user agent, and external model volumes.
# Never modifies LaunchDaemons, SIP, SSH, networking, GPU or thermal services.
#

TTYTOOLS_OPT_STATE_DIR="${HOME}/Library/Application Support/TTYTools/optimization"
TTYTOOLS_OPT_SPOTLIGHT_STATE_FILE="$TTYTOOLS_OPT_STATE_DIR/spotlight-volumes.txt"
TTYTOOLS_OPT_AGENT_STATE_FILE="$TTYTOOLS_OPT_STATE_DIR/launch-agents.tsv"
TTYTOOLS_OPT_SIRI_STATE_FILE="$TTYTOOLS_OPT_STATE_DIR/siri-preferences.tsv"
TTYTOOLS_OPT_AIRDROP_PROFILE_ID="org.cibeder.ttytools.optimization.disable-airdrop"
TTYTOOLS_OPT_AIRDROP_PROFILE_FILE="$TTYTOOLS_OPT_STATE_DIR/disable-airdrop.mobileconfig"
TTYTOOLS_OPT_AIRDROP_STATE_FILE="$TTYTOOLS_OPT_STATE_DIR/airdrop-profile-installed"
TTYTOOLS_OPT_FACETIME_STATE_FILE="$TTYTOOLS_OPT_STATE_DIR/facetime-launchagent.tsv"
TTYTOOLS_OPT_FACETIME_LABEL="com.apple.videoconference.camera"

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
    printf "新版 macOS 的部分后台项目由「登录项与扩展」管理，可在「AI 精简模式」中选择「打开系统登录项设置」检查。\n"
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



ttytools_opt_airdrop_profile_is_installed() {
  local profile_output
  profile_output="$(profiles show -type configuration 2>/dev/null)" || return 2
  printf "%s\n" "$profile_output" | grep -Fq "$TTYTOOLS_OPT_AIRDROP_PROFILE_ID"
}

ttytools_opt_disable_airdrop() {
  ttytools_opt_require_macos || return

  if ! command -v profiles >/dev/null 2>&1; then
    printf "\n找不到 macOS profiles 工具，无法检查配置描述文件。\n"
    ttytools_opt_pause
    return
  fi

  ttytools_opt_airdrop_profile_is_installed
  local profile_status=$?
  case "$profile_status" in
    0)
      printf "\nTTYTools 的 AirDrop 禁用配置描述文件已经安装。\n"
      printf "AirDrop 已被系统限制禁用。\n"
      printf "如需恢复，请使用精简模式菜单 7「恢复所有 TTYTools 修改」。\n"
      ttytools_opt_pause
      return
      ;;
    2)
      printf "\n无法读取当前配置描述文件列表，为避免重复安装或误判，本次停止。\n"
      ttytools_opt_pause
      return
      ;;
  esac

  printf "\n此操作通过 macOS 官方 Restrictions 配置描述文件禁用 AirDrop 的发送和接收功能。\n"
  printf "需要在系统设置中手动审核并安装配置描述文件；TTYTools 不会绕过系统安装确认。\n"
  printf "安装后可在「系统设置 → 通用 → 设备管理」查看和移除该描述文件。\n\n"

  local answer
  read -r -p "生成并打开 AirDrop 禁用配置描述文件？[y/N] " answer
  case "$answer" in
    y|Y|yes|YES) ;;
    *) printf "\n已取消，没有修改。\n"; ttytools_opt_pause; return ;;
  esac

  ttytools_opt_ensure_state_dir || {
    ttytools_opt_pause
    return
  }

  if [ -e "$TTYTOOLS_OPT_AIRDROP_PROFILE_FILE" ]; then
    rm -f "$TTYTOOLS_OPT_AIRDROP_PROFILE_FILE"
  fi

  (umask 077
  cat > "$TTYTOOLS_OPT_AIRDROP_PROFILE_FILE" <<'MOBILECONFIG'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>PayloadContent</key>
  <array>
    <dict>
      <key>PayloadDescription</key>
      <string>Disables AirDrop on this Mac.</string>
      <key>PayloadDisplayName</key>
      <string>TTYTools AirDrop Restriction</string>
      <key>PayloadIdentifier</key>
      <string>org.cibeder.ttytools.optimization.disable-airdrop.restrictions</string>
      <key>PayloadType</key>
      <string>com.apple.applicationaccess</string>
      <key>PayloadUUID</key>
      <string>7F3A3E51-7F31-4D8B-90A2-2A3B9D27A6F1</string>
      <key>PayloadVersion</key>
      <integer>1</integer>
      <key>allowAirDrop</key>
      <false/>
    </dict>
  </array>
  <key>PayloadDescription</key>
  <string>Disables AirDrop. Created by TTYTools and removable from Device Management.</string>
  <key>PayloadDisplayName</key>
  <string>TTYTools - Disable AirDrop</string>
  <key>PayloadIdentifier</key>
  <string>org.cibeder.ttytools.optimization.disable-airdrop</string>
  <key>PayloadOrganization</key>
  <string>TTYTools</string>
  <key>PayloadRemovalDisallowed</key>
  <false/>
  <key>PayloadScope</key>
  <string>User</string>
  <key>PayloadUUID</key>
  <string>5A9C9A0D-1E2B-4B5C-9D5D-DA7B0F3E1A20</string>
  <key>PayloadVersion</key>
  <integer>1</integer>
</dict>
</plist>
MOBILECONFIG
  ) || {
    rm -f "$TTYTOOLS_OPT_AIRDROP_PROFILE_FILE"
    printf "\n生成配置描述文件失败。\n"
    ttytools_opt_pause
    return
  }

  chmod 600 "$TTYTOOLS_OPT_AIRDROP_PROFILE_FILE"
  printf "\n配置描述文件已生成：\n%s\n" "$TTYTOOLS_OPT_AIRDROP_PROFILE_FILE"
  if ! open "$TTYTOOLS_OPT_AIRDROP_PROFILE_FILE" 2>/dev/null; then
    printf "\n当前没有可用的图形会话。请登录 Mac 桌面后双击上述文件安装。\n"
  fi

  printf "\n请在系统设置中审核并安装「TTYTools - Disable AirDrop」。\n"
  read -r -p "安装完成后按回车，TTYTools 将检查安装状态..." _
  if ttytools_opt_airdrop_profile_is_installed; then
    printf "%s\n" "$TTYTOOLS_OPT_AIRDROP_PROFILE_ID" > "$TTYTOOLS_OPT_AIRDROP_STATE_FILE"
    printf "\n已检测到配置描述文件，AirDrop 已由系统策略禁用。\n"
  else
    printf "\n尚未检测到配置描述文件安装。没有记录为已关闭；你可以稍后重新运行此菜单。\n"
    printf "待安装文件仍保留在：%s\n" "$TTYTOOLS_OPT_AIRDROP_PROFILE_FILE"
  fi
  ttytools_opt_pause
}

ttytools_opt_restore_airdrop() {
  ttytools_opt_airdrop_profile_is_installed
  local profile_status=$?

  if [ "$profile_status" -eq 2 ]; then
    printf "\n无法读取配置描述文件列表，暂不清除 AirDrop 恢复记录。\n"
    return 1
  fi

  if [ "$profile_status" -eq 1 ]; then
    rm -f "$TTYTOOLS_OPT_AIRDROP_STATE_FILE" "$TTYTOOLS_OPT_AIRDROP_PROFILE_FILE"
    printf "未检测到 TTYTools AirDrop 配置描述文件；已清理待安装文件和状态记录。\n"
    return 0
  fi

  printf "\n正在移除 TTYTools 创建的 AirDrop 限制配置描述文件……\n"
  if profiles remove -type configuration -identifier "$TTYTOOLS_OPT_AIRDROP_PROFILE_ID"; then
    rm -f "$TTYTOOLS_OPT_AIRDROP_STATE_FILE" "$TTYTOOLS_OPT_AIRDROP_PROFILE_FILE"
    printf "已移除 TTYTools AirDrop 限制，系统默认 AirDrop 功能恢复。\n"
    return 0
  fi

  printf "当前用户权限不足，尝试请求管理员权限……\n"
  if sudo profiles remove -type configuration -identifier "$TTYTOOLS_OPT_AIRDROP_PROFILE_ID"; then
    rm -f "$TTYTOOLS_OPT_AIRDROP_STATE_FILE" "$TTYTOOLS_OPT_AIRDROP_PROFILE_FILE"
    printf "已移除 TTYTools AirDrop 限制，系统默认 AirDrop 功能恢复。\n"
    return 0
  fi

  printf "\n自动移除失败。请到「系统设置 → 通用 → 设备管理」手动移除：TTYTools - Disable AirDrop。\n"
  printf "恢复记录会保留，之后可以再次尝试。\n"
  open "x-apple.systempreferences:com.apple.DeviceManagement-Settings.extension" 2>/dev/null || open -a "System Settings" 2>/dev/null || true
  return 1
}

ttytools_opt_facetime_disabled_state() {
  local domain="$1"
  local output
  output="$(launchctl print-disabled "$domain" 2>/dev/null)" || return 2

  if printf "%s\n" "$output" | grep -Fq "\"$TTYTOOLS_OPT_FACETIME_LABEL\" => disabled"; then
    return 0
  fi
  if printf "%s\n" "$output" | grep -Fq "\"$TTYTOOLS_OPT_FACETIME_LABEL\" => enabled"; then
    return 1
  fi

  # launchd treats a service with no explicit override as enabled.
  return 1
}

ttytools_opt_disable_facetime() {
  ttytools_opt_require_macos || return

  if [ -s "$TTYTOOLS_OPT_FACETIME_STATE_FILE" ]; then
    printf "\nFaceTime 媒体服务已由 TTYTools 管理。请在「AI 精简模式」中选择「恢复所有 TTYTools 修改」后再操作。\n"
    ttytools_opt_pause
    return
  fi

  local uid
  local domain
  local disabled_state
  local was_disabled
  uid="$(id -u)"
  domain="gui/$uid"

  ttytools_opt_facetime_disabled_state "$domain"
  disabled_state=$?
  if [ "$disabled_state" -eq 2 ]; then
    printf "\n无法读取当前用户 launchd 服务状态，为避免误操作，本次停止。\n"
    ttytools_opt_pause
    return
  fi

  printf "\n\033[1;31mFaceTime 完整关闭\033[0m\n"
  printf "本操作包含：\n"
  printf "  1. 退出 FaceTime 自身账号（需要你在 FaceTime 界面确认）\n"
  printf "  2. 退出 FaceTime 应用\n"
  printf "  3. 禁用当前用户的 AVConference 启动服务：%s\n" "$TTYTOOLS_OPT_FACETIME_LABEL"
  printf "  4. 卸载当前 AVConference 服务并结束正在运行的 avconferenced\n"
  printf "  5. 尝试结束当前驻留的 AvatarPickerMemojiPicker 进程\n\n"
  printf "\033[1;33m影响：\033[0mAVConference 是 macOS 共享音视频会议引擎。禁用后，FaceTime 以及依赖该引擎的第三方视频会议/摄像头功能可能无法工作。\n"
  printf "不会删除 FaceTime.app 或修改 SIP/系统卷；恢复时会重新启用原来的 launchd 服务。\n\n"

  local answer
  read -r -p "继续？[y/N] " answer
  case "$answer" in
    y|Y|yes|YES) ;;
    *) printf "\n已取消，没有修改。\n"; ttytools_opt_pause; return ;;
  esac

  printf "\n正在打开 FaceTime。若当前已登录，请先执行 FaceTime → 设置 → 通用 → 退出登录。\n"
  printf "如果本来就未登录，确认登录界面没有已登录账号即可。\n"
  open -a "FaceTime" 2>/dev/null || true
  printf "\n请确认 FaceTime 已退出登录或原本未登录。\n"
  local signout_confirm
  read -r -p "确认 FaceTime 已退出登录？[y/N] " signout_confirm || signout_confirm=""
  if [[ ! "$signout_confirm" =~ ^([yY]|[yY][eE][sS])$ ]]; then
    printf "\n未确认 FaceTime 账号已退出，取消后续服务禁用。\n"
    ttytools_opt_pause
    return
  fi

  ttytools_opt_ensure_state_dir || {
    ttytools_opt_pause
    return
  }

  # Convert helper exit status (0=disabled, 1=enabled) to a stored Boolean.
  if [ "$disabled_state" -eq 0 ]; then
    was_disabled=1
  else
    was_disabled=0
  fi

  local temp_file="$TTYTOOLS_OPT_FACETIME_STATE_FILE.tmp.$$"
  (umask 077; printf "%s\t%s\t%s\n" "$domain" "$TTYTOOLS_OPT_FACETIME_LABEL" "$was_disabled" > "$temp_file") || {
    printf "\n无法保存 FaceTime 原始服务状态，本次停止。\n"
    rm -f "$temp_file"
    ttytools_opt_pause
    return
  }
  if ! mv "$temp_file" "$TTYTOOLS_OPT_FACETIME_STATE_FILE"; then
    rm -f "$temp_file"
    printf "\n无法保存 FaceTime 恢复记录，本次停止。\n"
    ttytools_opt_pause
    return
  fi

  osascript -e 'tell application id "com.apple.FaceTime" to quit' >/dev/null 2>&1 || true
  sleep 1
  pkill -TERM -u "$uid" -x FaceTime >/dev/null 2>&1 || true

  if [ "$was_disabled" -eq 0 ]; then
    if ! launchctl disable "$domain/$TTYTOOLS_OPT_FACETIME_LABEL"; then
      printf "\nlaunchctl 禁用 AVConference 服务失败。恢复记录已保留，请检查权限或系统版本。\n"
      ttytools_opt_pause
      return
    fi
  fi

  launchctl bootout "$domain/$TTYTOOLS_OPT_FACETIME_LABEL" >/dev/null 2>&1 || true
  sleep 1

  if pgrep -u "$uid" -x avconferenced >/dev/null 2>&1; then
    pkill -TERM -u "$uid" -x avconferenced >/dev/null 2>&1 || true
    sleep 1
  fi

  # This shared avatar-picker extension is stopped only for the current session.
  if pgrep -u "$uid" -x AvatarPickerMemojiPicker >/dev/null 2>&1; then
    pkill -TERM -u "$uid" -x AvatarPickerMemojiPicker >/dev/null 2>&1 || true
  fi

  ttytools_opt_facetime_disabled_state "$domain"
  local verify_state=$?
  if [ "$verify_state" -eq 0 ]; then
    printf "\nFaceTime 已完成关闭流程：账号退出确认、应用退出、AVConference 启动服务已禁用。\n"
    if pgrep -u "$uid" -x avconferenced >/dev/null 2>&1; then
      printf "警告：avconferenced 仍在运行，可能被其他进程持有；TTYTools 已尝试正常结束它。\n"
    else
      printf "当前用户的 avconferenced 进程已停止。\n"
    fi
    if pgrep -u "$uid" -x AvatarPickerMemojiPicker >/dev/null 2>&1; then
      printf "AvatarPickerMemojiPicker 仍在运行；它是共享头像扩展，可能被其他 Apple 应用重新启动。\n"
    else
      printf "当前驻留的 AvatarPickerMemojiPicker 已退出（后续可能按需重新启动）。\n"
    fi
    printf "恢复入口：主菜单 → 系统工具 → AI 精简模式 → 恢复所有 TTYTools 修改。\n"
  else
    printf "\n无法验证 AVConference 服务已禁用。恢复记录已保留；请检查 launchctl 状态。\n"
  fi
  ttytools_opt_pause
}

ttytools_opt_restore_facetime() {
  [ -s "$TTYTOOLS_OPT_FACETIME_STATE_FILE" ] || return 0

  local temp_file="$TTYTOOLS_OPT_FACETIME_STATE_FILE.tmp.$$"
  (umask 077; : > "$temp_file") || return 1

  local domain
  local label
  local was_disabled
  local failed=0

  while IFS="$(printf '\t')" read -r domain label was_disabled; do
    [ -n "$domain" ] || continue

    if [ "$was_disabled" = "1" ]; then
      printf "AVConference 服务原本就是禁用状态，保持原样：%s\n" "$label"
      continue
    fi

    if launchctl enable "$domain/$label"; then
      printf "已恢复 AVConference 服务的启用状态：%s\n" "$label"
    else
      printf "%s\t%s\t%s\n" "$domain" "$label" "$was_disabled" >> "$temp_file"
      printf "恢复 AVConference 服务失败，保留重试记录：%s\n" "$label"
      failed=1
    fi
  done < "$TTYTOOLS_OPT_FACETIME_STATE_FILE"

  if [ -s "$temp_file" ]; then
    mv "$temp_file" "$TTYTOOLS_OPT_FACETIME_STATE_FILE"
  else
    rm -f "$temp_file" "$TTYTOOLS_OPT_FACETIME_STATE_FILE"
  fi

  if [ "$failed" -eq 0 ]; then
    printf "FaceTime 媒体服务已恢复为原始 launchd 启用状态；如需使用 FaceTime，还要在 FaceTime 中重新登录。\n"
  fi
  return "$failed"
}


ttytools_opt_manage_icloud() {
  ttytools_opt_require_macos || return

  while true; do
    printf "\n\033[1;36miCloud 管理\033[0m\n"
    printf "  1. 打开 iCloud 功能设置（逐项关闭同步，推荐）\n"
    printf "  2. 打开 Apple Account 设置，准备退出整个账号\n"
    printf "  0. 返回\n\n"

    local choice
    read -r -p "请选择功能 [0-2]：" choice || return
    case "$choice" in
      1)
        printf "\n即将打开 Apple Account → iCloud。\n"
        printf "你可以按需关闭 iCloud Drive、照片、钥匙串、通讯录、日历、备忘录等单项同步。\n"
        printf "逐项关闭比退出整个 Apple Account 影响更小；关闭某项后，相关数据同步会停止。\n"
        open "x-apple.systempreferences:com.apple.systempreferences.AppleIDSettings?iCloud" 2>/dev/null || open -a "System Settings" 2>/dev/null || true
        ttytools_opt_pause
        ;;
      2)
        printf "\n\033[1;31m重要：退出整个 Apple Account 不只是关闭 iCloud。\033[0m\n"
        printf "它还会退出 App Store、iMessage、FaceTime 等 Apple 服务，并关闭「查找」、iCloud Drive、照片、钥匙串等关联功能。\n"
        printf "Apple 说明：退出时，iCloud 数据可能从这台 Mac 移除；系统会询问是否保留副本。请先确认数据已同步，并选择需要保留在本机的数据。\n"
        printf "TTYTools 不会自动点击最终的「退出登录」，也不会保存账号密码或验证码。\n\n"
        local confirm
        read -r -p "确认打开整个 Apple Account 的退出登录设置？[y/N] " confirm || confirm=""
        if [[ "$confirm" =~ ^([yY]|[yY][eE][sS])$ ]]; then
          open "x-apple.systempreferences:com.apple.systempreferences.AppleIDSettings" 2>/dev/null || open -a "System Settings" 2>/dev/null || true
          printf "\n请在 Apple Account 设置中点击「退出登录」，仔细阅读数据保留提示后再确认。\n"
          printf "以后恢复时，需要在此处重新登录 Apple Account，并重新启用需要的 iCloud 同步项目。\n"
        else
          printf "\n已取消。\n"
        fi
        ttytools_opt_pause
        ;;
      0) return ;;
      *)
        printf "\n无效选项，请输入 0、1 或 2。\n"
        sleep 1
        ;;
    esac
  done
}


ttytools_opt_apple_services_menu() {
  ttytools_opt_require_macos || return

  while true; do
    clear 2>/dev/null || true
    if command -v show_header >/dev/null 2>&1; then
      show_header
    fi
    printf "\n\033[1;33mApple 服务关闭\033[0m\n"
    printf "将 Siri、AirDrop、FaceTime 和 iCloud 集中管理；各项分别确认，按需关闭。\n\n"
    printf "  1. 关闭 Siri\n"
    printf "  2. 禁用 AirDrop\n"
    printf "  3. 完整关闭 FaceTime（退出账号 + 禁用 AVConference）\n"
    printf "  4. 关闭/管理 iCloud\n"
    printf "  5. 查看 Apple 服务状态\n"
    printf "  0. 返回精简模式菜单\n\n"

    local choice
    read -r -p "请选择功能 [0-5]：" choice || return
    case "$choice" in
      1) ttytools_opt_disable_siri ;;
      2) ttytools_opt_disable_airdrop ;;
      3) ttytools_opt_disable_facetime ;;
      4) ttytools_opt_manage_icloud ;;
      5) ttytools_opt_show_status ;;
      0) return ;;
      *)
        printf "\n无效选项，请输入 0-5。\n"
        sleep 1
        ;;
    esac
  done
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

  printf "\nAirDrop 状态："
  ttytools_opt_airdrop_profile_is_installed
  local airdrop_status=$?
  case "$airdrop_status" in
    0) printf "已通过 TTYTools 配置描述文件禁用（可恢复）\n" ;;
    1)
      if [ -f "$TTYTOOLS_OPT_AIRDROP_PROFILE_FILE" ]; then
        printf "配置描述文件已生成，尚未检测到安装\n"
      else
        printf "未由 TTYTools 禁用\n"
      fi
      ;;
    *) printf "无法读取配置描述文件列表，状态未知\n" ;;
  esac

  printf "\nFaceTime 状态："
  if [ -s "$TTYTOOLS_OPT_FACETIME_STATE_FILE" ]; then
    local ft_domain="gui/$(id -u)"
    ttytools_opt_facetime_disabled_state "$ft_domain"
    local ft_disabled=$?
    if [ "$ft_disabled" -eq 0 ]; then
      printf "AVConference 已由 TTYTools 禁用（可恢复）；FaceTime 账号需手动重新登录\n"
    elif [ "$ft_disabled" -eq 1 ]; then
      printf "存在恢复记录，但服务当前未显示为禁用\n"
    else
      printf "无法读取 launchd 状态\n"
    fi
  else
    printf "未由 TTYTools 禁用媒体服务\n"
  fi
  if pgrep -u "$(id -u)" -x avconferenced >/dev/null 2>&1; then
    printf "  当前 avconferenced：运行中\n"
  else
    printf "  当前 avconferenced：未运行\n"
  fi
  if pgrep -u "$(id -u)" -x AvatarPickerMemojiPicker >/dev/null 2>&1; then
    printf "  当前 AvatarPickerMemojiPicker：运行中（共享头像扩展）\n"
  else
    printf "  当前 AvatarPickerMemojiPicker：未运行\n"
  fi
  printf "iCloud：需在 Apple Account 设置中逐项关闭同步，或手动退出整个账号；TTYTools 不会自动处理账号凭据。\n"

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

  if [ ! -s "$TTYTOOLS_OPT_AGENT_STATE_FILE" ] && [ ! -s "$TTYTOOLS_OPT_SPOTLIGHT_STATE_FILE" ] && [ ! -s "$TTYTOOLS_OPT_SIRI_STATE_FILE" ] && [ ! -s "$TTYTOOLS_OPT_AIRDROP_STATE_FILE" ] && [ ! -f "$TTYTOOLS_OPT_AIRDROP_PROFILE_FILE" ] && [ ! -s "$TTYTOOLS_OPT_FACETIME_STATE_FILE" ]; then
    printf "\n没有需要恢复的 TTYTools 修改。\n"
    ttytools_opt_pause
    return
  fi

  printf "\n将恢复 TTYTools 管理的第三方 LaunchAgent、Siri、AirDrop 配置描述文件、FaceTime AVConference 服务和 Spotlight 修改。FaceTime/iCloud 账号需手动重新登录。\n"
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
  ttytools_opt_restore_airdrop
  local airdrop_result=$?
  ttytools_opt_restore_facetime
  local facetime_result=$?

  if [ "$agent_result" -eq 0 ] && [ "$spotlight_result" -eq 0 ] && [ "$siri_result" -eq 0 ] && [ "$airdrop_result" -eq 0 ] && [ "$facetime_result" -eq 0 ]; then
    printf "\n恢复操作已完成。\n"
  else
    printf "\n部分项目恢复失败，失败项目仍保留在状态记录中，可再次尝试。\n"
  fi
  ttytools_opt_pause
}

ttytools_optimization_menu() {
  ttytools_opt_require_macos || {
    pause "系统工具"
    return
  }

  while true; do
    clear 2>/dev/null || true
    if command -v show_header >/dev/null 2>&1; then
      show_header
    fi
    printf "\n\033[1;33mAI 精简模式\033[0m\n"
    printf "管理第三方后台项、Apple 服务和模型磁盘索引；修改均提供恢复入口。\n\n"
    printf "  1. 扫描并禁用第三方后台启动项（可恢复）\n"
    printf "  2. Apple 服务关闭（Siri / AirDrop / FaceTime / iCloud）\n"
    printf "  3. 关闭指定外置模型磁盘的 Spotlight 索引\n"
    printf "  4. 打开系统登录项设置（检查新版后台项目）\n"
    printf "  5. 查看内存压力和高内存进程\n"
    printf "  6. 查看当前精简状态\n"
    printf "  7. 恢复所有 TTYTools 修改\n"
    printf "  0. 返回系统工具\n\n"

    local choice
    read -r -p "请选择功能 [0-7]：" choice || return

    case "$choice" in
      1) ttytools_opt_manage_agents ;;
      2) ttytools_opt_apple_services_menu ;;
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
