#!/usr/bin/env bash
# TTYTools optional GPU-temperature fan controller.
# Requires Apple Silicon, the local clang toolchain, and sudo for SMC writes.

TTYTOOLS_FAN_LABEL="com.cibeder.ttytools.gpufan"
TTYTOOLS_FAN_BIN="/usr/local/bin/ttytools-fanctl"
TTYTOOLS_FAN_CONF="/usr/local/etc/ttytools-gpu-fan.conf"
TTYTOOLS_FAN_PLIST="/Library/LaunchDaemons/${TTYTOOLS_FAN_LABEL}.plist"
TTYTOOLS_FAN_LOG="/usr/local/var/log/ttytools-gpu-fan.log"
TTYTOOLS_FAN_STATE_DIR="${HOME}/Library/Application Support/TTYTools/gpu-fan"
TTYTOOLS_FAN_CURVE_FILE="${TTYTOOLS_FAN_STATE_DIR}/curve.tsv"
TTYTOOLS_FAN_TEMPS=(20 30 40 50 60 70 80 90 100)
TTYTOOLS_FAN_DEFAULT_PCTS=(0 0 10 20 35 50 70 85 100)
TTYTOOLS_FAN_PCTS=()
TTYTOOLS_FAN_RPM_OVERRIDES=()

ttytools_fan_require_macos() {
  if [ "$(uname -s)" != "Darwin" ]; then
    printf "\nGPU 温控风扇仅支持 macOS。\n"
    return 1
  fi
  if [ "$(uname -m)" != "arm64" ]; then
    printf "\nGPU 温控风扇目前仅适配 Apple Silicon（arm64）。\n"
    return 1
  fi
  return 0
}

ttytools_fan_pause_screen() {
  printf "\n"
  read -r -p "按回车返回 GPU 温控风扇菜单..." _
}

ttytools_fan_load_curve() {
  TTYTOOLS_FAN_PCTS=("${TTYTOOLS_FAN_DEFAULT_PCTS[@]}")
  TTYTOOLS_FAN_RPM_OVERRIDES=()
  local i
  for i in "${!TTYTOOLS_FAN_TEMPS[@]}"; do
    TTYTOOLS_FAN_RPM_OVERRIDES[$i]=""
  done
  [ -f "$TTYTOOLS_FAN_CURVE_FILE" ] || return 0

  local temp value index
  while IFS='=' read -r temp value; do
    case "$temp" in
      20) index=0 ;;
      30) index=1 ;;
      40) index=2 ;;
      50) index=3 ;;
      60) index=4 ;;
      70) index=5 ;;
      80) index=6 ;;
      90) index=7 ;;
      100) index=8 ;;
      *) continue ;;
    esac

    # New files store explicit units. Legacy unit-less values remain percentages.
    if [[ "$value" =~ ^([0-9]{1,5})rpm$ ]]; then
      TTYTOOLS_FAN_RPM_OVERRIDES[$index]="${BASH_REMATCH[1]}"
    elif [[ "$value" =~ ^([0-9]{1,3})%$ ]]; then
      TTYTOOLS_FAN_PCTS[$index]="${BASH_REMATCH[1]}"
    elif [[ "$value" =~ ^[0-9]{1,3}$ ]] && [ "$value" -le 100 ]; then
      TTYTOOLS_FAN_PCTS[$index]="$value"
    fi
  done < "$TTYTOOLS_FAN_CURVE_FILE"
}

ttytools_fan_validate_curve() {
  local max_rpm="${1:-6200}"
  if ! [[ "$max_rpm" =~ ^[0-9]+$ ]] || [ "$max_rpm" -le 1000 ]; then
    printf "硬件最大转速无效，无法校验温控曲线。\n"
    return 1
  fi

  local i pct rpm previous=-1 override
  for i in "${!TTYTOOLS_FAN_TEMPS[@]}"; do
    pct="${TTYTOOLS_FAN_PCTS[$i]}"
    override="${TTYTOOLS_FAN_RPM_OVERRIDES[$i]:-}"
    if [ -n "$override" ]; then
      if ! [[ "$override" =~ ^[0-9]{1,5}$ ]] || [ "$override" -lt 1000 ] || [ "$override" -gt "$max_rpm" ]; then
        printf "温度 %s°C 的目标转速必须在 1000–%s RPM 之间。\n" "${TTYTOOLS_FAN_TEMPS[$i]}" "$max_rpm"
        return 1
      fi
    elif ! [[ "$pct" =~ ^[0-9]{1,3}$ ]] || [ "$pct" -gt 100 ]; then
      printf "温度 %s°C 的转速百分比必须是 0–100 的整数。\n" "${TTYTOOLS_FAN_TEMPS[$i]}"
      return 1
    fi

    rpm="$(ttytools_fan_curve_value_to_rpm "$i" "$max_rpm")"
    if [ "$rpm" -lt "$previous" ]; then
      printf "曲线不能随温度升高而降低：请检查 %s°C 档位。\n" "${TTYTOOLS_FAN_TEMPS[$i]}"
      return 1
    fi
    previous="$rpm"
  done
  return 0
}

ttytools_fan_save_curve() {
  mkdir -p "$TTYTOOLS_FAN_STATE_DIR" || return 1
  : > "$TTYTOOLS_FAN_CURVE_FILE" || return 1
  local i value
  for i in "${!TTYTOOLS_FAN_TEMPS[@]}"; do
    if [ -n "${TTYTOOLS_FAN_RPM_OVERRIDES[$i]:-}" ]; then
      value="${TTYTOOLS_FAN_RPM_OVERRIDES[$i]}rpm"
    else
      value="${TTYTOOLS_FAN_PCTS[$i]}%"
    fi
    printf "%s=%s\n" "${TTYTOOLS_FAN_TEMPS[$i]}" "$value" >> "$TTYTOOLS_FAN_CURVE_FILE"
  done
}

ttytools_fan_percent_to_rpm() {
  local pct="$1"
  local max_rpm="$2"
  awk -v low=1000 -v high="$max_rpm" -v p="$pct" 'BEGIN { printf "%.0f", low + (high - low) * p / 100 }'
}

ttytools_fan_rpm_to_percent() {
  local rpm="$1"
  local max_rpm="$2"
  awk -v low=1000 -v high="$max_rpm" -v r="$rpm" 'BEGIN {
    p = (r - low) * 100 / (high - low)
    if (p < 0) p = 0
    if (p > 100) p = 100
    printf "%.0f", p
  }'
}

ttytools_fan_curve_value_to_rpm() {
  local index="$1"
  local max_rpm="$2"
  local override="${TTYTOOLS_FAN_RPM_OVERRIDES[$index]:-}"
  if [ -n "$override" ]; then
    printf "%s\n" "$override"
  else
    ttytools_fan_percent_to_rpm "${TTYTOOLS_FAN_PCTS[$index]}" "$max_rpm"
  fi
}

ttytools_fan_curve_value_for_unit() {
  local index="$1"
  local unit="$2"
  local max_rpm="$3"
  local override="${TTYTOOLS_FAN_RPM_OVERRIDES[$index]:-}"
  if [ "$unit" = "rpm" ]; then
    ttytools_fan_curve_value_to_rpm "$index" "$max_rpm"
  elif [ -n "$override" ]; then
    ttytools_fan_rpm_to_percent "$override" "$max_rpm"
  else
    printf "%s\n" "${TTYTOOLS_FAN_PCTS[$index]}"
  fi
}

ttytools_fan_read_hw_max() {
  local status max_rpm
  status="$(sudo "$TTYTOOLS_FAN_BIN" -j status 2>/dev/null)" || {
    printf "无法读取 AppleSMC 风扇信息；请确认设备支持风扇控制。\n" >&2
    return 1
  }
  if ! printf "%s\n" "$status" | grep -q '"have_temp":true'; then
    printf "未检测到可用 GPU 温度传感器，拒绝启动动态温控。\n" >&2
    return 1
  fi
  if ! printf "%s\n" "$status" | grep -q '"have_safety":true'; then
    printf "未检测到可用安全温度传感器，拒绝启动动态温控。\n" >&2
    return 1
  fi
  max_rpm="$(printf "%s\n" "$status" | sed -n 's/.*"max_rpm":\([0-9][0-9.]*\).*/\1/p' | head -n 1)"
  if ! [[ "$max_rpm" =~ ^[0-9]+$ ]] || [ "$max_rpm" -le 1000 ]; then
    printf "无法从 AppleSMC 读取有效的风扇最高转速。\n" >&2
    return 1
  fi
  printf "%s\n" "$max_rpm"
}

ttytools_fan_generate_config() {
  local max_rpm="$1"
  ttytools_fan_validate_curve "$max_rpm" || return 1

  local curve="" i rpm threshold tmp
  for i in "${!TTYTOOLS_FAN_TEMPS[@]}"; do
    rpm="$(ttytools_fan_curve_value_to_rpm "$i" "$max_rpm")"
    threshold=0
    [ "$i" -eq 0 ] || threshold="${TTYTOOLS_FAN_TEMPS[$i]}"
    if [ -n "$curve" ]; then curve+=", "; fi
    curve+="$threshold:$rpm"
  done

  mkdir -p "$TTYTOOLS_FAN_STATE_DIR" || return 1
  tmp="$TTYTOOLS_FAN_STATE_DIR/ttytools-gpu-fan.conf.$$"
  cat > "$tmp" <<EOF
# Generated by TTYTools. Edit the curve in menu 5, not this file.
# GPU temperature drives the normal curve; all available thermal sensors
# remain active as an independent emergency override.
curve = $curve
hysteresis = 3
down_delay = 15
up_delay = 3
slew_up = 350
slew_down = 180
mode = auto
min_rpm = 1000
max_rpm = 20000
critical_temp = 98
safety_critical_temp = 95
poll_interval = 3
alpha_up = 0.25
alpha_down = 0.08
sensors = gpu
safety_sensors = auto
aggregate = mean
fans = all
EOF
  if ! sudo install -o root -g wheel -m 644 "$tmp" "$TTYTOOLS_FAN_CONF"; then
    rm -f "$tmp"
    printf "写入风扇配置失败。\n" >&2
    return 1
  fi
  rm -f "$tmp"
  return 0
}

ttytools_fan_install_plist() {
  local tmp="$TTYTOOLS_FAN_STATE_DIR/com.cibeder.ttytools.gpufan.plist"
  mkdir -p "$TTYTOOLS_FAN_STATE_DIR" || return 1
  cat > "$tmp" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>$TTYTOOLS_FAN_LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$TTYTOOLS_FAN_BIN</string>
    <string>-c</string>
    <string>$TTYTOOLS_FAN_CONF</string>
    <string>daemon</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>ThrottleInterval</key>
  <integer>10</integer>
  <key>StandardErrorPath</key>
  <string>$TTYTOOLS_FAN_LOG</string>
  <key>StandardOutPath</key>
  <string>$TTYTOOLS_FAN_LOG</string>
  <key>ExitTimeOut</key>
  <integer>10</integer>
  <key>ProcessType</key>
  <string>Background</string>
</dict>
</plist>
EOF
  if ! plutil -lint "$tmp" >/dev/null 2>&1; then
    printf "生成的 LaunchDaemon plist 校验失败。\n" >&2
    rm -f "$tmp"
    return 1
  fi
  sudo install -o root -g wheel -m 644 "$tmp" "$TTYTOOLS_FAN_PLIST"
  local result=$?
  rm -f "$tmp"
  return "$result"
}

ttytools_fan_build_binary() {
  local source_dir="$SCRIPT_DIR/lib/fanctl"
  local build_dir="$TTYTOOLS_FAN_STATE_DIR/build"
  local build_bin="$build_dir/ttytools-fanctl"

  if ! command -v clang >/dev/null 2>&1; then
    printf "\n未找到 clang。请先安装 Xcode Command Line Tools：xcode-select --install\n"
    return 1
  fi
  if [ ! -f "$source_dir/fanctl.c" ] || [ ! -f "$source_dir/smc.c" ] || [ ! -f "$source_dir/smc.h" ]; then
    printf "\n风扇控制源文件不完整：%s\n" "$source_dir"
    return 1
  fi

  if [ ! -x "$TTYTOOLS_FAN_BIN" ] || [ "$source_dir/fanctl.c" -nt "$TTYTOOLS_FAN_BIN" ] || [ "$source_dir/smc.c" -nt "$TTYTOOLS_FAN_BIN" ] || [ "$source_dir/smc.h" -nt "$TTYTOOLS_FAN_BIN" ]; then
    mkdir -p "$build_dir" || return 1
    printf "\n正在本机编译 AppleSMC 风扇控制器……\n"
    if ! clang -O2 -Wall -Wextra -Wno-unused-parameter -std=c11 -arch arm64 -mmacosx-version-min=13.0 \
      "$source_dir/smc.c" "$source_dir/fanctl.c" \
      -framework IOKit -framework CoreFoundation -o "$build_bin"; then
      printf "\n风扇控制器编译失败。\n"
      return 1
    fi
    sudo install -d -o root -g wheel -m 755 /usr/local/bin /usr/local/etc /usr/local/var/run /usr/local/var/log
    sudo install -o root -g wheel -m 755 "$build_bin" "$TTYTOOLS_FAN_BIN" || return 1
  fi
  return 0
}

ttytools_fan_ensure_installed() {
  ttytools_fan_build_binary || return 1
  sudo install -d -o root -g wheel -m 755 /usr/local/bin /usr/local/etc /usr/local/var/run /usr/local/var/log || return 1

  if [ ! -f "$TTYTOOLS_FAN_CONF" ]; then
    ttytools_fan_load_curve
    local max_rpm
    max_rpm="$(ttytools_fan_read_hw_max)" || return 1
    ttytools_fan_generate_config "$max_rpm" || return 1
    ttytools_fan_save_curve || return 1
  fi
  return 0
}

ttytools_fan_check_conflicts() {
  local found helper
  found="$(pgrep -fl 'Macs Fan Control|smcFanControl|TG Pro|ThermalForge|FanControl|fanctl' 2>/dev/null | grep -v 'ttytools-fanctl' | grep -v 'pgrep' || true)"
  if [ -n "$found" ]; then
    printf "\n检测到其他风扇控制程序，不能同时写入 AppleSMC：\n%s\n" "$found"
    printf "请先退出这些程序，再启动 TTYTools GPU 温控。\n"
    return 1
  fi

  for helper in \
    com.crystalidea.macsfancontrol.smcwrite \
    com.tunabellysoftware.tgpro.helper \
    com.eidolon.smcFanControl.helper \
    com.local.fanctl; do
    if sudo launchctl print "system/$helper" >/dev/null 2>&1; then
      printf "\n检测到其他风扇控制后台服务：%s\n" "$helper"
      printf "请先停止该服务，再启动 TTYTools GPU 温控。\n"
      return 1
    fi
  done
  return 0
}

ttytools_fan_service_loaded() {
  sudo launchctl print "system/$TTYTOOLS_FAN_LABEL" >/dev/null 2>&1
}

ttytools_fan_start() {
  ttytools_fan_require_macos || return
  ttytools_fan_check_conflicts || return 1
  ttytools_fan_ensure_installed || return
  ttytools_fan_read_hw_max >/dev/null || return 1
  ttytools_fan_install_plist || return 1

  sudo "$TTYTOOLS_FAN_BIN" -c "$TTYTOOLS_FAN_CONF" resume >/dev/null 2>&1 || true
  if ttytools_fan_service_loaded; then
    sudo launchctl kill -HUP "system/$TTYTOOLS_FAN_LABEL" 2>/dev/null || true
    sudo launchctl kickstart -k "system/$TTYTOOLS_FAN_LABEL" || return 1
  else
    sudo launchctl enable "system/$TTYTOOLS_FAN_LABEL" || return 1
    sudo launchctl bootstrap system "$TTYTOOLS_FAN_PLIST" || {
      if ! ttytools_fan_service_loaded; then
        printf "注册 GPU 温控后台服务失败。\n"
        return 1
      fi
    }
    sudo launchctl kickstart "system/$TTYTOOLS_FAN_LABEL" 2>/dev/null || true
  fi

  sleep 2
  printf "\nGPU 动态温控已启动。\n\n"
  sudo "$TTYTOOLS_FAN_BIN" -c "$TTYTOOLS_FAN_CONF" status
}

ttytools_fan_refresh_status_panel() {
  local max_rpm="$1"
  local unit_label="$2"
  local status have_temp temp rpm

  status="$(sudo "$TTYTOOLS_FAN_BIN" -j -c "$TTYTOOLS_FAN_CONF" status 2>/dev/null)" || status=""
  have_temp="$(printf "%s\n" "$status" | sed -n 's/.*"have_temp":\(true\|false\).*/\1/p' | head -n 1)"
  temp="$(printf "%s\n" "$status" | sed -n 's/.*"temp":\([-0-9.]*\).*/\1/p' | head -n 1)"
  # Only the top-level rpm is the current reading. The arrays also contain rpm.
  rpm="$(printf "%s\n" "$status" | sed -n 's/,"fans":.*//;s/.*"rpm":\([-0-9.]*\).*/\1/p' | head -n 1)"

  if [ "$have_temp" != "true" ] || ! [[ "$temp" =~ ^[0-9]+([.][0-9]+)?$ ]]; then
    temp="N/A"
  else
    temp="${temp} °C"
  fi
  if ! [[ "$rpm" =~ ^[0-9]+([.][0-9]+)?$ ]]; then
    rpm="N/A"
  else
    rpm="${rpm} RPM"
  fi

  # Keep the live telemetry pinned at the top while the prompts advance below.
  printf '\033[s\033[6;1H'
  printf "  当前 GPU 温度：%-18s\033[K\n" "$temp"
  printf "  当前风扇转速：%-18s\033[K\n" "$rpm"
  printf "  硬件最大转速：%-18s\033[K\n" "${max_rpm} RPM"
  printf "  输入单位：%-22s\033[K\n" "$unit_label"
  printf '\033[u'
}

ttytools_fan_edit_curve() {
  ttytools_fan_require_macos || return
  ttytools_fan_ensure_installed || return
  ttytools_fan_load_curve

  local max_rpm
  max_rpm="$(ttytools_fan_read_hw_max)" || return 1

  clear 2>/dev/null || true
  show_header
  printf "\n"
  printf "  当前 GPU 温度：读取中……\n"
  printf "  当前风扇转速：读取中……\n"
  printf "  硬件最大转速：%s RPM\n" "$max_rpm"
  printf "  输入单位：待选择\n"
  printf "\n"
  printf "  温度曲线编辑\n"
  printf "  百分比模式：输入 0–100；RPM 模式：输入 1000–%s。\n" "$max_rpm"
  printf "  留空保留当前值；温度升高时目标转速不能降低。\n\n"

  local unit_choice unit unit_label
  ttytools_fan_refresh_status_panel "$max_rpm" "待选择"
  while true; do
    read -r -p "输入方式：1 百分比  2 目标转速 RPM [1]：" unit_choice || return 1
    case "${unit_choice:-1}" in
      1) unit="pct"; unit_label="百分比" ; break ;;
      2) unit="rpm"; unit_label="RPM" ; break ;;
      *) printf "请输入 1 或 2。\n" ;;
    esac
  done

  local i value current current_rpm prompt
  for i in "${!TTYTOOLS_FAN_TEMPS[@]}"; do
    while true; do
      ttytools_fan_refresh_status_panel "$max_rpm" "$unit_label"
      current="$(ttytools_fan_curve_value_for_unit "$i" "$unit" "$max_rpm")"
      current_rpm="$(ttytools_fan_curve_value_to_rpm "$i" "$max_rpm")"

      if [ "$unit" = "rpm" ]; then
        prompt="GPU ${TTYTOOLS_FAN_TEMPS[$i]}°C → 目标转速 [${current} RPM]："
      else
        prompt="GPU ${TTYTOOLS_FAN_TEMPS[$i]}°C → 风扇转速 [${current}% / 约 ${current_rpm} RPM]："
      fi

      read -r -p "$prompt" value || return 1
      [ -n "$value" ] || break

      if ! [[ "$value" =~ ^[0-9]+$ ]]; then
        printf "请输入整数。\n"
        continue
      fi

      if [ "$unit" = "rpm" ]; then
        if [ "$value" -lt 1000 ] || [ "$value" -gt "$max_rpm" ]; then
          printf "请输入 1000–%s RPM 之间的整数。\n" "$max_rpm"
          continue
        fi
        TTYTOOLS_FAN_RPM_OVERRIDES[$i]="$value"
      else
        if [ "$value" -gt 100 ]; then
          printf "请输入 0–100 之间的整数。\n"
          continue
        fi
        TTYTOOLS_FAN_PCTS[$i]="$value"
        TTYTOOLS_FAN_RPM_OVERRIDES[$i]=""
      fi
      break
    done
  done

  ttytools_fan_validate_curve "$max_rpm" || {
    printf "\n曲线未保存，请重新编辑。\n"
    return 1
  }

  ttytools_fan_generate_config "$max_rpm" || return 1
  ttytools_fan_save_curve || return 1

  if ttytools_fan_service_loaded; then
    sudo launchctl kill -HUP "system/$TTYTOOLS_FAN_LABEL" 2>/dev/null || true
    printf "\n新曲线已保存，后台控制器已收到重载信号。\n"
  else
    printf "\n新曲线已保存；下次启动动态温控时生效。\n"
  fi
}

ttytools_fan_show_status() {
  ttytools_fan_require_macos || return
  if [ ! -x "$TTYTOOLS_FAN_BIN" ]; then
    printf "\n风扇控制器尚未安装。选择菜单 1 可自动编译并安装。\n"
    return 1
  fi
  if ttytools_fan_service_loaded; then
    printf "\n后台服务：已加载\n"
  else
    printf "\n后台服务：未运行\n"
  fi
  if [ -f "$TTYTOOLS_FAN_CONF" ]; then
    sudo "$TTYTOOLS_FAN_BIN" -c "$TTYTOOLS_FAN_CONF" status
  else
    printf "配置文件尚未生成。\n"
  fi
}

ttytools_fan_pause_control() {
  ttytools_fan_require_macos || return
  if [ ! -x "$TTYTOOLS_FAN_BIN" ]; then
    printf "\n风扇控制器尚未安装。\n"
    return 1
  fi
  if ttytools_fan_service_loaded; then
    if sudo "$TTYTOOLS_FAN_BIN" -c "$TTYTOOLS_FAN_CONF" pause; then
      printf "已请求暂停动态曲线，后台控制器将把风扇控制权交还 macOS。\n"
    else
      printf "暂停动态温控失败。\n" >&2
      return 1
    fi
  else
    sudo "$TTYTOOLS_FAN_BIN" -c "$TTYTOOLS_FAN_CONF" auto
  fi
}

ttytools_fan_stop() {
  ttytools_fan_require_macos || return
  if [ ! -x "$TTYTOOLS_FAN_BIN" ]; then
    printf "\n风扇控制器尚未安装。\n"
    return 1
  fi

  if ttytools_fan_service_loaded; then
    sudo "$TTYTOOLS_FAN_BIN" -c "$TTYTOOLS_FAN_CONF" pause || true
    sleep 4
    sudo launchctl bootout "system/$TTYTOOLS_FAN_LABEL" 2>/dev/null || true
  fi
  sudo "$TTYTOOLS_FAN_BIN" -c "$TTYTOOLS_FAN_CONF" auto || return 1
  sudo launchctl disable "system/$TTYTOOLS_FAN_LABEL" 2>/dev/null || true
  printf "\n动态温控已停止，风扇已恢复 macOS 自动控制。\n"
}

ttytools_gpu_fan_menu() {
  ttytools_fan_require_macos || {
    ttytools_fan_pause_screen
    return
  }

  while true; do
    clear 2>/dev/null || true
    show_header
    printf "\n"
    printf "  GPU 温控风扇\n"
    printf "  温度输入：GPU；20–100°C，每 10°C 一档\n"
    printf "  安全保护：CPU/GPU/内存等可用温度传感器，95°C 紧急全速\n"
    printf "\n"
    printf "  1. 启动 / 恢复动态温控\n"
    printf "  2. 编辑温度与风扇转速曲线\n"
    printf "  3. 查看 GPU 温度与风扇状态\n"
    printf "  4. 暂停动态温控（交还 macOS）\n"
    printf "  5. 停止动态温控（恢复 macOS 自动控制）\n"
    printf "  0. 返回主菜单\n"
    printf "\n"
    read -r -p "请选择功能 [0-5]：" choice || return 0

    case "$choice" in
      1)
        ttytools_fan_start
        ttytools_fan_pause_screen
        ;;
      2)
        ttytools_fan_edit_curve
        ttytools_fan_pause_screen
        ;;
      3)
        ttytools_fan_show_status
        ttytools_fan_pause_screen
        ;;
      4)
        ttytools_fan_pause_control
        ttytools_fan_pause_screen
        ;;
      5)
        ttytools_fan_stop
        ttytools_fan_pause_screen
        ;;
      0|"")
        return 0
        ;;
      *)
        printf "\n无效选项，请输入 0–5。\n"
        sleep 1
        ;;
    esac
  done
}
