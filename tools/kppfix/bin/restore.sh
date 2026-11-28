#!/bin/sh
# 还原原版书库程序，然后重启整机。
# 同样先卸掉残留挂载，否则 mv 会 EBUSY、md5 会读穿挂载。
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

md5of() { md5sum "$1" 2>/dev/null | awk '{print $1}'; }
is_mounted() { grep -q " $TARGET " /proc/mounts 2>/dev/null; }

[ -f "$ORIG" ] || { show "!! backup missing" "cannot restore"; exit 1; }

{
  echo "==== $(date) RESTORE ===="

  cnt=0
  while is_mounted && [ $cnt -lt 5 ]; do
    echo "target is a mount point, umount attempt $((cnt+1))"
    umount "$TARGET" 2>&1 || umount -l "$TARGET" 2>&1
    sleep 1
    cnt=$((cnt+1))
  done
  if is_mounted; then echo "!! still mounted"; else echo "not mounted, ok"; fi

  rm -f "$TARGET.new" 2>/dev/null
  echo "cur  md5: $(md5of "$TARGET")"
  echo "orig md5: $(md5of "$ORIG")"

  if is_mounted; then
    echo "!! abort: target is still a mount point"
    exit 2
  fi

  mntroot rw || { echo "!! mntroot rw failed"; exit 4; }
  if cp -f "$ORIG" "$TARGET.new"; then
    echo "copied to target.new"
  else
    echo "!! cp failed"; mntroot ro; exit 5
  fi
  if mv -f "$TARGET.new" "$TARGET"; then
    echo "renamed onto target"
  else
    echo "!! mv failed"; rm -f "$TARGET.new"; mntroot ro; exit 6
  fi
  chmod 777 "$TARGET"
  sync
  mntroot ro
  sync
  echo "after md5: $(md5of "$TARGET")"
} >> "$LOG" 2>&1

NEW=$(md5of "$TARGET")
WANT=$(md5of "$ORIG")
if is_mounted; then
  show "!! still mounted" "umount failed" "see apply.log"
  exit 1
fi
[ "$NEW" = "$WANT" ] || { show "!! restore mismatch" "disk: $NEW" "want: $WANT" "see apply.log"; exit 1; }

show "Original restored OK" "Rebooting in 4s..."
sleep 4
reboot
