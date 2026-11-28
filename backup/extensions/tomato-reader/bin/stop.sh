#!/bin/sh
# 停止番茄阅读服务
EXT=/mnt/us/extensions/tomato-reader
. "$EXT/bin/common.sh"

PID=/var/tmp/tnd.pid
STOPPED=0

show "正在停止…" "请稍等"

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

echo "========================================"
if [ "$STOPPED" = "1" ]; then
  echo "番茄阅读服务已停止"
  echo "现在可以安全弹出 USB / 关机"
else
  echo "服务本来就没在运行"
fi
echo "========================================"
show "服务已停止" "可安全弹出 USB"
exit 0
