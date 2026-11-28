#!/bin/sh
# 启动（或重启）番茄阅读服务。已在运行时会先停掉，保证加载的是最新代码。
EXT=/mnt/us/extensions/tomato-reader
. "$EXT/bin/common.sh"

PID=/var/tmp/tnd.pid
LOG=$TND/tnd.log

stop_running() {
  P=$(cat "$PID" 2>/dev/null)
  [ -n "$P" ] && kill "$P" 2>/dev/null
  sleep 1
  [ -n "$P" ] && kill -9 "$P" 2>/dev/null
  # 兜底：清掉可能残留的 reader.py 进程
  for p in $(ps 2>/dev/null | grep "[r]eader.py" | awk '{print $1}'); do
    kill -9 "$p" 2>/dev/null
  done
  rm -f "$PID"
  sleep 1
}

WAS_RUN=0
if [ -f "$PID" ] && kill -0 "$(cat "$PID" 2>/dev/null)" 2>/dev/null; then
  WAS_RUN=1
  echo "检测到旧进程，正在重启…（约 3 秒）"
  stop_running
else
  echo "正在启动服务…（最多等 12 秒）"
fi

if [ ! -f "$TND/reader.py" ]; then
  echo "【失败】部署不完整：找不到 $TND/reader.py"
  exit 1
fi

rm -f "$PID"
: > "$LOG"

if command -v setsid >/dev/null 2>&1; then
  setsid "$TND/run.sh" >> "$LOG" 2>&1 < /dev/null &
else
  nohup "$TND/run.sh" >> "$LOG" 2>&1 < /dev/null &
fi
echo $! > "$PID"

# 最多等 12 秒，出现 listening 就算起来（首次可能要注册设备）
i=0
while [ $i -lt 12 ]; do
  sleep 1
  i=$((i + 1))
  if grep -q "listening" "$LOG" 2>/dev/null; then
    IP=$(ifconfig 2>/dev/null | sed -n 's/.*inet addr:\([0-9.]*\).*/\1/p' | grep -v '^127' | head -1)
    echo "========================================"
    if [ "$WAS_RUN" = "1" ]; then
      echo "番茄阅读服务已重启，新代码生效"
      echo "打开 KOReader，重新进入 OPDS 目录即可"
      show "TND service: RESTARTED" "OPDS: 127.0.0.1:8080"
    else
      echo "番茄阅读服务已启动"
      echo "KOReader: OPDS 目录 -> 番茄阅读"
      [ -n "$IP" ] && echo "本机地址: http://$IP:8080"
      show "TND service: STARTED" "OPDS: 127.0.0.1:8080" "${IP:+IP $IP:8080}"
    fi
    echo "========================================"
    exit 0
  fi
  if ! kill -0 "$(cat "$PID" 2>/dev/null)" 2>/dev/null; then
    echo "【失败】服务进程退出了，日志末尾："
    tail -5 "$LOG" 2>/dev/null
    show "TND service: FAILED" "see tnd/tnd.log"
    exit 1
  fi
done

echo "服务已拉起，但 12 秒内没等到就绪，请查看 $TND/tnd.log"
show "TND service: NOT READY" "see tnd/tnd.log"
