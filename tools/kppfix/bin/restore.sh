#!/bin/sh
# 还原原版书库程序，然后重启整机
DIR=/mnt/us/extensions/KPPfix
FILES=$DIR/files
LOG=$DIR/apply.log
TARGET=/app/KPPMainApp/js/KPPMainApp.js.hbc
ORIG=$FILES/KPPMainApp.js.hbc.orig

show() {
  command -v eips >/dev/null 2>&1 || return 0
  eips -c
  eips 2 3 "$1"
  shift
  r=6
  for l in "$@"; do eips 2 $r "$l"; r=$((r+2)); done
}

[ -f "$ORIG" ] || { show "!! backup missing" "cannot restore"; exit 1; }

{
  echo "==== $(date) RESTORE ===="
  mntroot rw || { echo "!! mntroot rw failed"; exit 1; }
  cp -f "$ORIG" "$TARGET.new" && mv -f "$TARGET.new" "$TARGET" && chmod 777 "$TARGET"
  sync
  mntroot ro
  sync
  echo "restored md5: $(md5sum "$TARGET" | awk '{print $1}')"
} >> "$LOG" 2>&1

NEW=$(md5sum "$TARGET" 2>/dev/null | awk '{print $1}')
WANT=$(md5sum "$ORIG" 2>/dev/null | awk '{print $1}')
[ "$NEW" = "$WANT" ] || { show "!! restore mismatch" "see apply.log"; exit 1; }

show "Original restored OK" "Rebooting in 4s..."
sleep 4
reboot
