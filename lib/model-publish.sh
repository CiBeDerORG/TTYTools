#!/usr/bin/env bash
# TTYTools Splash model publishing menu.

ttytools_model_publish_menu() {
  local helper="$SCRIPT_DIR/lib/model-publish.py"
  local launcher="$SCRIPT_DIR/start-splash.sh"

  if [ ! -f "$helper" ]; then
    printf "\\n模型发布模块缺失：%s\\n" "$helper"
    pause
    return 1
  fi
  if [ ! -f "$launcher" ]; then
    printf "\\nSplash 启动脚本缺失：%s\\n" "$launcher"
    pause
    return 1
  fi
  if ! command -v python3 >/dev/null 2>&1; then
    printf "\\n模型发布需要 Python 3。\\n"
    pause
    return 1
  fi

  python3 "$helper" "$launcher"
  local result=$?
  if [ "$result" -ne 0 ]; then
    printf "\\n模型发布模块退出，状态码：%s\\n" "$result"
    pause
  fi
  return "$result"
}
