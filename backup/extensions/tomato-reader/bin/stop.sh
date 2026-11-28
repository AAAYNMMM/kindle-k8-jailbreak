#!/bin/sh
# 停止番茄阅读服务，并把「是否真的停干净」写进 /mnt/us/tnd/service-status.txt 供电脑核对。
EXT=/mnt/us/extensions/tomato-reader
. "$EXT/bin/common.sh"

PID=/var/tmp/tnd.pid
STOPPED=0
STATUS=$TND/service-status.txt

# 停止前快照
BEFORE=$(ps 2>/dev/null | grep "[r]eader.py" | awk '{print $1}' | tr '\n' ' ')
MEM_BEFORE=$(free 2>/dev/null | awk '/Mem:/{print "total=" $2 " used=" $3 " free=" $4}')

echo "正在停止服务…"

if [ -f "$PID" ]; then
  P=$(cat "$PID" 2>/dev/null)
  if kill -0 "$P" 2>/dev/null; then
    kill "$P" 2>/dev/null
    sleep 1
    kill -9 "$P" 2>/dev/null
    STOPPED=1
  fi
  rm -f "$PID"
fi

# 兜底：清掉可能残留的 reader.py 进程
for p in $(ps 2>/dev/null | grep "[r]eader.py" | awk '{print $1}'); do
  kill -9 "$p" 2>/dev/null
  STOPPED=1
done

# 等 2 秒让进程真正退出、内存归还
sleep 2

AFTER=$(ps 2>/dev/null | grep "[r]eader.py" | awk '{print $1}' | tr '\n' ' ')
MEM_AFTER=$(free 2>/dev/null | awk '/Mem:/{print "total=" $2 " used=" $3 " free=" $4}')

{
  echo "=== 停止服务核对  $(date) ==="
  echo "停止前 reader.py 进程 PID : ${BEFORE:-（无）}"
  echo "停止后 reader.py 进程 PID : ${AFTER:-（无）}"
  echo "内存(停止前): $MEM_BEFORE"
  echo "内存(停止后): $MEM_AFTER"
  if [ -z "$AFTER" ]; then
    echo "结论: 服务已完全停止，进程已释放"
  else
    echo "结论: 仍有残留进程 -> $AFTER"
  fi
} > "$STATUS" 2>&1

echo "========================================"
if [ -z "$AFTER" ]; then
  echo "番茄阅读服务已停止，进程已释放"
  show "TND service: STOPPED" "process released"
else
  echo "注意：仍有残留进程，见 tnd/service-status.txt"
  show "TND ERROR: still running" "PID: $AFTER"
fi
echo "========================================"
exit 0
