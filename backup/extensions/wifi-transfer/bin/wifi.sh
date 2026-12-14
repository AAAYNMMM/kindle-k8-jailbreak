#!/bin/sh
# Kindle WiFi 传书 —— KUAL 包装脚本
# 负责找到 python3、后台拉起服务、把 IP 打到屏幕上。
DIR=/mnt/us/extensions/wifi-transfer
LOG=/var/tmp/wifi-transfer.log
PIDF=/var/tmp/wifi-transfer.pid
PORT=8000

show() {
  command -v eips >/dev/null 2>&1 || return 0
  eips -c
  eips 2 3 "$1"
  shift
  r=6
  for l in "$@"; do eips 2 $r "$l"; r=$((r+2)); done
}

find_py() {
  for c in python3 /mnt/us/python3/bin/python3.9 /mnt/us/python3/bin/python3 \
           /mnt/us/python/bin/python3.9 /mnt/us/python/bin/python3 \
           /usr/local/bin/python3 /opt/bin/python3 /mnt/us/python/bin/python; do
    if command -v "$c" >/dev/null 2>&1; then
      echo "$c"
      return 0
    fi
  done
  return 1
}

need_py() {
  PY=$(find_py) || {
    show "!! python3 not found" "" "install kindle-python first:" "mrpackages + ;log mrpi" "" "see wifi-transfer/README"
    exit 1
  }
  if ! "$PY" -c "import http.server" >/dev/null 2>&1; then
    show "!! python3 unusable" "$PY" "see $LOG"
    exit 1
  fi
}

case "$1" in
  start)
    need_py
    if [ -f "$PIDF" ] && kill -0 "$(cat "$PIDF" 2>/dev/null)" 2>/dev/null; then
      show "already running" "pid $(cat "$PIDF")" "" "open http://kindle-ip:$PORT"
      exit 0
    fi
    : > "$LOG"
    echo "=== $(date) start ($PY) ===" >> "$LOG"
    if command -v setsid >/dev/null 2>&1; then
      setsid "$PY" "$DIR/main.py" run >> "$LOG" 2>&1 &
    else
      nohup "$PY" "$DIR/main.py" run >> "$LOG" 2>&1 &
    fi
    sleep 3
    if [ -f "$PIDF" ] && kill -0 "$(cat "$PIDF" 2>/dev/null)" 2>/dev/null; then
      exit 0
    fi
    show "!! start failed" "see $LOG" "$(tail -3 "$LOG" 2>/dev/null | head -3)"
    exit 1
    ;;

  stop)
    need_py
    "$PY" "$DIR/main.py" stop
    ;;

  status)
    need_py
    "$PY" "$DIR/main.py" status
    ;;

  check)
    if PY=$(find_py); then
      VER=$("$PY" -c "import sys;print(sys.version.split()[0])" 2>/dev/null)
      show "python3 OK" "$PY" "version: $VER"
    else
      show "python3 MISSING" "" "put Update_python3_*.bin into" "mrpackages then run MRPI" "" "or type ;log mrpi"
    fi
    ;;

  *)
    show "usage:" "wifi.sh start|stop|status|check"
    exit 1
    ;;
esac
