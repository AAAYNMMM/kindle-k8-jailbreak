#!/bin/sh
# KUAL 动作：Kindle 自己连 GitHub 拉取最新代码（需要 WiFi 已连接）。
# 拉取/覆盖/重启都由 selfupdate.py 完成；进度和结果用 eips 写到屏幕上
# （eips 只能显示 ASCII，所以屏幕文字用英文），完整日志写进 $TND/selfupdate.log。
EXT=/mnt/us/extensions/tomato-reader
. "$EXT/bin/common.sh"
LOG=$TND/selfupdate.log

screen() {
  command -v eips >/dev/null 2>&1 || return 0
  eips -c 2>/dev/null
  eips 2 3 "$1" 2>/dev/null
  shift
  local r=6
  for l in "$@"; do
    eips 2 $r "$l" 2>/dev/null
    r=$((r + 2))
  done
}

if ! find_py; then
  echo "【失败】找不到 python3"
  screen "TND update: FAILED" "python3 not found"
  exit 1
fi
use_py_env

if [ ! -f "$TND/selfupdate.py" ]; then
  echo "【失败】找不到 $TND/selfupdate.py"
  screen "TND update: FAILED" "tnd/selfupdate.py not found"
  exit 1
fi

echo "正在从 GitHub 检查更新…"
screen "TND update from GitHub" "Checking... (need WiFi, ~10-30s)" "Log: tnd/selfupdate.log"
OUT=$("$PY" "$TND/selfupdate.py" 2>&1)
RC=$?
echo "$OUT"

SUM=$(printf '%s\n' "$OUT" | grep '完成：' | tail -1 | sed 's/^[0-9: -]*//')
UPD=$(printf '%s\n' "$OUT" | sed -n 's/^[0-9: -]*已更新 //p')
NUP=$(printf '%s\n' "$UPD" | grep -c .)
NETFAIL=$(printf '%s\n' "$OUT" | grep -c '网络不通')
LIST=$(printf '%s\n' "$UPD" | head -4 | tr '\n' ' ')
if [ "$NUP" -gt 4 ]; then LIST="$LIST..."; fi
RESTART=""
if printf '%s\n' "$UPD" | grep -qE '^tnd/(reader|tndlib|mobilib)\.py$|^tnd/run\.sh$'; then
  RESTART="TND service restarted"
fi

if [ "$RC" = "0" ]; then
  if [ "$NUP" = "0" ]; then
    screen "TND update: already up to date" "0 updated, 0 failed" "Nothing to do."
  else
    screen "TND update: DONE ($NUP files)" "$RESTART" "Updated: $LIST" "Log: tnd/selfupdate.log"
  fi
else
  if [ "$NETFAIL" != "0" ]; then
    screen "TND update: FAILED (no network)" "Check Kindle WiFi and retry" "Log: tnd/selfupdate.log"
  else
    screen "TND update: FAILED ($NUP updated)" "See Log: tnd/selfupdate.log"
  fi
fi
echo "========================================"
if [ "$RC" = "0" ]; then
  echo "更新完成（日志：$LOG）"
else
  echo "更新有失败项，详见 $LOG"
fi
echo "========================================"
exit $RC
