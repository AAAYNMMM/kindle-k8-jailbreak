#!/bin/sh
# 永久应用补丁：写入系统分区后重启整机。
#
# 必须先卸掉可能残留的 bind mount。目标是挂载点时：
#   - mv 会返回 EBUSY，系统分区一个字节都写不进去
#   - md5 会读穿挂载，校验结果失真（假成功）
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

md5of() { md5sum "$1" 2>/dev/null | awk '{print $1}'; }
is_mounted() { grep -q " $TARGET " /proc/mounts 2>/dev/null; }

[ -f "$PATCH" ] || { show "!! patched file missing" "see apply.log"; exit 1; }
[ -f "$ORIG" ]  || { show "!! backup missing" "run step 1 first"; exit 1; }

{
  echo "==== $(date) APPLY ===="

  cnt=0
  while is_mounted && [ $cnt -lt 5 ]; do
    echo "target is a mount point, umount attempt $((cnt+1))"
    umount "$TARGET" 2>&1 || umount -l "$TARGET" 2>&1
    sleep 1
    cnt=$((cnt+1))
  done
  if is_mounted; then echo "!! still mounted"; else echo "not mounted, ok"; fi

  rm -f "$TARGET.new" 2>/dev/null

  CUR=$(md5of "$TARGET"); ORG=$(md5of "$ORIG"); PAT=$(md5of "$PATCH")
  echo "cur  md5: $CUR"
  echo "orig md5: $ORG"
  echo "pat  md5: $PAT"

  if is_mounted; then
    echo "!! abort: target is still a mount point"
    exit 2
  fi

  if [ "$CUR" = "$PAT" ]; then
    echo "already patched on disk, skip writing"
  else
    if [ "$CUR" != "$ORG" ]; then
      echo "!! abort: on-disk file matches neither orig nor patched"
      exit 3
    fi
    mntroot rw || { echo "!! mntroot rw failed"; exit 4; }
    if cp -f "$PATCH" "$TARGET.new"; then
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
  fi

  echo "after md5: $(md5of "$TARGET")"
  if is_mounted; then echo "after mount: yes"; else echo "after mount: no"; fi
} >> "$LOG" 2>&1

NEW=$(md5of "$TARGET")
WANT=$(md5of "$PATCH")
if is_mounted; then
  show "!! still mounted" "umount failed" "see apply.log"
  exit 1
fi
if [ "$NEW" != "$WANT" ]; then
  show "!! md5 mismatch on disk" "disk: $NEW" "want: $WANT" "see apply.log"
  exit 1
fi

show "Patch written to disk OK" "Rebooting in 4s..." "" "Popup gone = done" "Undo = run step 4"
sleep 4
reboot
