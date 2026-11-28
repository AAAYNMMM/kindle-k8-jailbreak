#!/bin/sh
# 公共函数：屏幕提示 + 找 python3
# 被同目录其他脚本 source。

TND=/mnt/us/tnd

# show 多行消息：优先用 KUAL 自带的 screen_msg（$KUAL 1），它会显示在 KUAL 界面的
# 报告区、不会被菜单覆盖；没有 KUAL 环境（比如手动执行脚本）时退回 eips。
# 注意 KUAL2 不捕获 stdout，所以想让人看到结果必须走 $KUAL 1，echo 是没用的。
show() {
  if [ -n "$KUAL" ]; then
    msg="$1"; shift
    for l in "$@"; do
      msg=$(printf '%s\n%s' "$msg" "$l")
    done
    $KUAL 1 "$msg" 2>/dev/null
    return 0
  fi
  command -v eips >/dev/null 2>&1 || return 0
  title="$1"; shift
  eips -c 2>/dev/null
  eips 2 3 "$title" 2>/dev/null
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
