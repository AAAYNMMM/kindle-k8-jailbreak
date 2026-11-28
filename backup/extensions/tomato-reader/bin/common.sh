#!/bin/sh
# 公共函数：屏幕提示 + 找 python3
# 被同目录其他脚本 source。

TND=/mnt/us/tnd

# show 标题 行1 行2 行3 —— 清屏后逐行打印（eips 不可用则静默跳过）
show() {
  command -v eips >/dev/null 2>&1 || return 0
  eips -c 2>/dev/null
  eips 2 3 "$1" 2>/dev/null
  shift
  r=6
  for l in "$@"; do
    eips 2 $r "$l" 2>/dev/null
    r=$((r + 2))
  done
}

# 设置 PY 与 PYDIR（PYDIR 非空时须把它的 lib 加进 LD_LIBRARY_PATH）
find_py() {
  PYDIR=""
  PY=""
  for d in /mnt/us/python3 /mnt/us/python; do
    if [ -x "$d/bin/python3.9" ]; then PYDIR="$d"; PY="$d/bin/python3.9"; return 0; fi
    if [ -x "$d/bin/python3" ]; then PYDIR="$d"; PY="$d/bin/python3"; return 0; fi
  done
  PY=$(command -v python3 2>/dev/null)
  [ -n "$PY" ] && return 0
  return 1
}

# 让 python 能找到 libpython
use_py_env() {
  if [ -n "$PYDIR" ]; then
    export LD_LIBRARY_PATH="$PYDIR/lib:$LD_LIBRARY_PATH"
  fi
}
