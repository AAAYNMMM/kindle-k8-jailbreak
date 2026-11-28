#!/bin/sh
# 公共函数：屏幕提示 + 找 python3 + 服务进程检测
# 被同目录其他脚本 source。

TND=/mnt/us/tnd
TND_PIDFILE=/var/tmp/tnd.pid

# show 多行消息：优先用 KUAL 自带的 screen_msg（$KUAL 1），它会显示在 KUAL 界面的
# 报告区、不会被菜单覆盖；没有 KUAL 环境（比如手动执行脚本）时退回 eips。
# 注意 KUAL2 不捕获 stdout，所以想让人看到结果必须走 $KUAL 1，echo 是没用的。
show() {
  if [ -n "$KUAL" ]; then
    _kual="$KUAL"
    msg="$1"; shift
    for l in "$@"; do
      msg=$(printf '%s\n%s' "$msg" "$l")
    done
    "$_kual" 1 "$msg" 2>/dev/null
    # KUAL 报告区消息没有关闭按钮、也不会自动清除，只能等下次整屏重绘才会消失。
    # 这里延时后主动清空报告区，让结果显示几秒后自动消失，不必再手动点菜单项。
    ( sleep 3; "$_kual" 1 " " 2>/dev/null ) >/dev/null 2>&1 &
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

# 判断番茄服务是否在运行。运行中时把进程号（可能有多个，空格分隔）写进 TND_PID。
# 返回 0=运行中，1=未运行。
# 说明：run.sh 最后是 exec python reader.py，所以 setsid 记下的 PID 就是 python 进程，
#       kill -0 这个 PID 是 100% 可靠的判断；ps 匹配只是 PID 文件丢失时的兜底。
tnd_running() {
  TND_PID=""
  local p
  if [ -f "$TND_PIDFILE" ]; then
    p=$(cat "$TND_PIDFILE" 2>/dev/null)
    if [ -n "$p" ] && kill -0 "$p" 2>/dev/null; then
      TND_PID="$p"
      return 0
    fi
  fi
  # 兜底：PID 文件丢了但进程可能还在。busybox ps 要加 w 才会显示 argv（reader.py），
  # 同时匹配 python 解释器名以防 w 不生效。
  p=$(ps w 2>/dev/null | grep -E "[r]eader\.py" | awk '{print $1}' | tr '\n' ' ')
  if [ -n "$p" ]; then
    TND_PID="$p"
    return 0
  fi
  return 1
}

# 杀掉番茄服务进程（先 PID 文件，再 ps 兜底），返回杀掉的数量。
tnd_kill() {
  local n=0 p
  if [ -f "$TND_PIDFILE" ]; then
    p=$(cat "$TND_PIDFILE" 2>/dev/null)
    if [ -n "$p" ] && kill -0 "$p" 2>/dev/null; then
      kill "$p" 2>/dev/null; sleep 1
      kill -9 "$p" 2>/dev/null
      n=$((n + 1))
    fi
    rm -f "$TND_PIDFILE"
  fi
  for p in $(ps w 2>/dev/null | grep -E "[r]eader\.py" | awk '{print $1}'); do
    kill -9 "$p" 2>/dev/null
    n=$((n + 1))
  done
  return $n
}
