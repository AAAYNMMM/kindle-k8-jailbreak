#!/bin/sh
# 永久应用补丁：备份原文件后写入系统分区，然后重启整机（走正常开机流程）。
DIR=/mnt/us/extensions/KPPfix
FILES=$DIR/files
LOG=$DIR/apply.log
TARGET=/app/KPPMainApp/js/KPPMainApp.js.hbc
PATCH=$FILES/KPPMainApp.js.hbc.patched
ORIG=$FILES/KPPMainApp.js.hbc.orig

show() {
  command -v eips >/dev/null 2>&1 || return 0
  eips -c
  eips 2 3 "$1"
  shift
  r=6
  for l in "$@"; do eips 2 $r "$l"; r=$((r+2)); done
}

[ -f "$PATCH" ] || { show "!! patched file missing" "see apply.log"; exit 1; }
[ -f "$ORIG" ]  || { show "!! backup missing" "run step 1 first"; exit 1; }

{
  echo "==== $(date) APPLY ===="
  echo "cur  md5: $(md5sum "$TARGET" | awk '{print $1}')"
  echo "orig md5: $(md5sum "$ORIG" | awk '{print $1}')"
  echo "pat  md5: $(md5sum "$PATCH" | awk '{print $1}')"

  mntroot rw || { echo "!! mntroot rw failed"; exit 1; }
  cp -f "$PATCH" "$TARGET.new" && mv -f "$TARGET.new" "$TARGET" && chmod 777 "$TARGET"
  sync
  mntroot ro
  sync
  echo "after md5: $(md5sum "$TARGET" | awk '{print $1}')"
} >> "$LOG" 2>&1

NEW=$(md5sum "$TARGET" 2>/dev/null | awk '{print $1}')
WANT=$(md5sum "$PATCH" 2>/dev/null | awk '{print $1}')
if [ "$NEW" != "$WANT" ]; then
  show "!! md5 mismatch" "system: $NEW" "want:   $WANT" "see apply.log"
  exit 1
fi

show "Patch applied OK" "Rebooting in 4s..." "Check Library: no popup" "Undo = run step 4"
sleep 4
reboot
