#!/bin/sh
# 只读诊断：把设备侧日志汇总到 /mnt/us/kppdiag.txt，不做任何修改、不重启。
DIR=/mnt/us/extensions/KPPfix
OUT=/mnt/us/kppdiag.txt
TARGET=/app/KPPMainApp/js/KPPMainApp.js.hbc

{
  echo "==== $(date) DIAG ===="
  echo "-- time --"
  date
  date -u
  echo "localtime: $(readlink /etc/localtime 2>/dev/null)"
  echo "tz file size: $(stat -c%s /var/local/system/tz 2>/dev/null)"
  echo
  echo "-- uptime --"
  uptime
  echo
  echo "-- kpp js dir --"
  ls -l /app/KPPMainApp/js/ 2>/dev/null
  echo "target md5: $(md5sum "$TARGET" 2>/dev/null | awk '{print $1}')"
  echo "is mount point: $(grep -c " $TARGET " /proc/mounts 2>/dev/null)"
  echo
  echo "-- mounts --"
  cat /proc/mounts
  echo
  echo "-- /var/log listing --"
  ls -l /var/log 2>/dev/null
  echo
  echo "-- /var/local/log listing --"
  ls -l /var/local/log 2>/dev/null
  echo
  echo "-- cc.db --"
  find /var/local -maxdepth 4 -name "cc.db" -exec ls -l {} \; 2>/dev/null
  echo
  echo "-- loaded hbc in kpp process --"
  PID=$(pidof KPPMainApp 2>/dev/null)
  echo "pid: $PID"
  [ -n "$PID" ] && grep hbc "/proc/$PID/maps" 2>/dev/null | head -3
  echo
  echo "-- /var/log/messages tail 600 --"
  tail -600 /var/log/messages 2>/dev/null
  echo
  echo "-- error grep --"
  grep -iE "cc\.db|contentmanager|unable to open|cannot open|no such file|exception|fatal|corrupt|crash" /var/log/messages 2>/dev/null | tail -80
} > "$OUT" 2>&1

SZ=$(stat -c%s "$OUT" 2>/dev/null)
if command -v eips >/dev/null 2>&1; then
  eips -c
  eips 2 3  "==== diag saved ===="
  eips 2 6  "file: kppdiag.txt"
  eips 2 8  "size: $SZ bytes"
  eips 2 12 "Now plug USB and tell me."
fi
exit 0
