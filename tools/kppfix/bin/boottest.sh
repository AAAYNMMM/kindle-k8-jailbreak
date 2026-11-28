#!/bin/sh
# 开机测试：在书库进程启动前，把补丁文件 bind mount 到系统文件上，然后重启整机。
# 该挂载任务会在执行后自我删除，所以【再开一次机就自动回到原版】，系统分区零改动。
DIR=/mnt/us/extensions/KPPfix
FILES=$DIR/files
LOG=$DIR/bindtest.log
PATCH=$FILES/KPPMainApp.js.hbc.patched
JOB=/etc/upstart/kppbindtest.conf
TARGET=/app/KPPMainApp/js/KPPMainApp.js.hbc

show() {
  command -v eips >/dev/null 2>&1 || return 0
  eips -c
  eips 2 3 "$1"
  shift
  r=6
  for l in "$@"; do eips 2 $r "$l"; r=$((r+2)); done
}

if [ ! -f "$PATCH" ]; then
  show "!! patched file missing" "see bindtest.log"
  exit 1
fi

{
  echo "==== $(date) PREPARE BOOT TEST ===="
  echo "-- kppmainapp.conf --"
  cat /etc/upstart/kppmainapp.conf 2>/dev/null
  echo "-- upstart jobs --"
  ls /etc/upstart/ 2>/dev/null | tr '\n' ' '
  echo
} >> "$LOG" 2>&1

mntroot rw || { show "!! mntroot rw failed" "see bindtest.log"; exit 1; }

cat > "$JOB" <<'EOS'
# 临时任务：开机时把补丁挂到书库程序上，执行完立刻删除自己（下次开机即还原）
start on starting kppmainapp

task

script
  LOG=/mnt/us/extensions/KPPfix/bindtest.log
  echo "=== $(date) BOOT: mount patch ===" >> $LOG
  if mount --bind /mnt/us/extensions/KPPfix/files/KPPMainApp.js.hbc.patched /app/KPPMainApp/js/KPPMainApp.js.hbc; then
      echo "bind mount OK" >> $LOG
  else
      echo "bind mount FAILED" >> $LOG
  fi
  mntroot rw
  rm -f /etc/upstart/kppbindtest.conf
  sync
  mntroot ro
  echo "job self-removed, next boot is clean" >> $LOG
end script
EOS

chmod 644 "$JOB"
sync
mntroot ro
sync

if command -v initctl >/dev/null 2>&1; then
  initctl reload-configuration >> "$LOG" 2>&1 && echo "initctl reload ok" >> "$LOG"
fi

{
  echo "-- job file --"
  ls -l "$JOB" 2>/dev/null
} >> "$LOG" 2>&1

show "Boot test prepared" "Rebooting..." "" "Popup gone = works" "Broken? just reboot again"
sleep 4
reboot
