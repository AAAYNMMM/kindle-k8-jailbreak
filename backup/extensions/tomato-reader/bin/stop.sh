#!/bin/sh
# 停止番茄阅读服务
EXT=/mnt/us/extensions/tomato-reader
. "$EXT/bin/common.sh"

PID=/var/tmp/tnd.pid
STOPPED=0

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

if [ "$STOPPED" = "1" ]; then
  show "番茄阅读服务已停止"
else
  show "服务本来就没在跑"
fi
exit 0
