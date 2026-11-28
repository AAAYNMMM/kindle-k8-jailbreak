#!/bin/sh
# 状态：写完整报告到 report-status.txt，同时用 KUAL screen_msg 在屏幕报告区显示核心结果。
EXT=/mnt/us/extensions/tomato-reader
. "$EXT/bin/common.sh"

PID=/var/tmp/tnd.pid
OUT=/mnt/us/tnd/report-status.txt

# 进程与内存快照（用 ps 实查，比只看 pid 文件更准）
PROCS=$(ps 2>/dev/null | grep "[r]eader.py" | awk '{print "pid="$1" rss="$4"KB"}')
MEM=$(free 2>/dev/null | awk '/Mem:/{print "total="$2"KB used="$3"KB free="$4"KB"}')
FREEMEM=$(free 2>/dev/null | awk '/Mem:/{print $4}')
CACHED=$(ls "$TND/data/cache" 2>/dev/null | wc -l)

{
  echo "=== 番茄阅读服务状态 ==="
  date
  echo
  echo "--- 进程 ---"
  if [ -n "$PROCS" ]; then
    echo "运行中："
    echo "$PROCS"
  elif [ -f "$PID" ] && kill -0 "$(cat "$PID")" 2>/dev/null; then
    echo "运行中 (pid $(cat "$PID"))"
  else
    echo "未运行（reader.py 进程不存在）"
  fi
  echo "内存   : $MEM"
  echo
  echo "--- 网络 ---"
  if [ -n "$PROCS" ] || { [ -f "$PID" ] && kill -0 "$(cat "$PID")" 2>/dev/null; }; then
    echo "地址   : http://127.0.0.1:8080"
    echo "本机 IP（同一 WiFi 下其他设备也能访问）："
    ifconfig 2>/dev/null | grep "inet addr" | grep -v "127.0.0.1" | head -3
  fi
  echo
  echo "--- 缓存 ---"
  if [ -d "$TND/data/cache" ]; then
    echo "已缓存章节: $CACHED"
    du -sh "$TND/data" 2>/dev/null
  else
    echo "无缓存"
  fi
  echo
  echo "--- 设备凭据 ---"
  if [ -f "$TND/data/device.json" ]; then
    echo "已注册（匿名设备）"
  else
    echo "未注册（首次阅读时自动注册）"
  fi
  echo
  echo "--- 日志尾部 ---"
  tail -20 "$TND/tnd.log" 2>/dev/null || echo "(无日志)"
} > "$OUT" 2>&1

# 屏幕报告区显示核心结果（ASCII，保证能显示出来）
if [ -n "$PROCS" ]; then
  show "TND service: RUNNING" "mem free: ${FREEMEM} KB" "cached: ${CACHED} ch"
else
  show "TND service: STOPPED" "mem free: ${FREEMEM} KB" "cached: ${CACHED} ch"
fi

# stdout 也打印完整报告（手动 ssh 执行时可见；KUAL 下虽不显示，但无副作用）
cat "$OUT"
