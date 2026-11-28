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
  show "检测到旧进程，正在重启…" "请稍等约 3 秒"
  stop_running
fi

if [ ! -f "$TND/reader.py" ]; then
  show "部署不完整" "缺少 $TND/reader.py"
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
    if [ "$WAS_RUN" = "1" ]; then
      show "已重启（新代码生效）" "KOReader 里重新进一次 OPDS"
    else
      show "已启动" "KOReader: OPDS 目录 → 番茄" "${IP:+本机 IP $IP:8080}"
    fi
    exit 0
  fi
  if ! kill -0 "$(cat "$PID" 2>/dev/null)" 2>/dev/null; then
    show "启动失败" "$(tail -3 "$LOG" 2>/dev/null | tr '\n' ' ' | cut -c1-60)" "" "详见 $TND/tnd.log"
    exit 1
  fi
done

show "已拉起但没等到就绪" "看 $TND/tnd.log"
