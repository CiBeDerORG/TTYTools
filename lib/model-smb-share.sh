#!/usr/bin/env bash
# TTYTools headless SMB sharing menu for the configured model repository.

ttytools_model_smb_menu() {
  local helper="$SCRIPT_DIR/lib/model-smb-share.py"

  if [ ! -f "$helper" ]; then
    printf "\\nSMB 共享模块缺失：%s\\n" "$helper"
    pause
    return 1
  fi
  if ! command -v python3 >/dev/null 2>&1; then
    printf "\\nSMB 共享管理需要 Python 3。\\n"
    pause
    return 1
  fi

  python3 "$helper"
  local result=$?
  if [ "$result" -ne 0 ]; then
    printf "\\nSMB 共享模块退出，状态码：%s\\n" "$result"
  fi
  pause
  return "$result"
}
