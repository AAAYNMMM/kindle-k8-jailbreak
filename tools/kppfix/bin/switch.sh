#!/bin/sh
# KPP 书库程序补丁统一切换入口
#   用法: switch.sh boottest regpatch|regtrue
#         switch.sh apply    regpatch|regtrue
#         switch.sh restore
#
# 补丁来源：对齐官方 KindleModding/KPP_Patch 的 patch_registration_detection
#   regpatch = 官方版（checkDeviceRegistration->undefined, IsDeviceRegistered->true）
#   regtrue  = 保守版（只把 IsDeviceRegistered 改成 true）
#   orig     = 出厂原版
DIR=/mnt/us/extensions/KPPfix
FILES=$DIR/files
LOG=$DIR/apply.log
TARGET=/app/KPPMainApp/js/KPPMainApp.js.hbc
ORIG=$FILES/KPPMainApp.js.hbc.orig

# 磁盘上可能出现的既有状态（旧版补丁，允许被覆盖升级）
OLD1=eefe18ad19a0dc147eb1c5b27836d5aa
OLD2=39051d946260a8caf28e87f76d5e5a3b

ACTION=$1
MODE=$2

case "$MODE" in
  regpatch) PATCH=$FILES/KPPMainApp.js.hbc.regpatch; LABEL="official registration" ;;
  regtrue)  PATCH=$FILES/KPPMainApp.js.hbc.regtrue;  LABEL="conservative regtrue" ;;
  *)        PATCH=""; LABEL="original" ;;
esac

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

umount_target() {
  cnt=0
  while is_mounted && [ $cnt -lt 5 ]; do
    echo "target is a mount point, umount attempt $((cnt+1))"
    umount "$TARGET" 2>&1 || umount -l "$TARGET" 2>&1
    sleep 1
    cnt=$((cnt+1))
  done
  if is_mounted; then echo "!! still mounted"; return 1; fi
  echo "not mounted, ok"
  return 0
}

# 把 $1 写到系统分区，成功返回 0
write_file() {
  src=$1
  rm -f "$TARGET.new" 2>/dev/null
  mntroot rw || { echo "!! mntroot rw failed"; return 4; }
  cp -f "$src" "$TARGET.new" || { echo "!! cp failed"; mntroot ro; return 5; }
  echo "copied to target.new"
  mv -f "$TARGET.new" "$TARGET" || { echo "!! mv failed"; rm -f "$TARGET.new"; mntroot ro; return 6; }
  echo "renamed onto target"
  chmod 777 "$TARGET"
  sync
  mntroot ro
  sync
  return 0
}

########################################################################
if [ "$ACTION" = "boottest" ]; then
  JOB=/etc/upstart/kppbindtest.conf
  [ -n "$PATCH" ] && [ -f "$PATCH" ] || { show "!! patch file missing" "$MODE"; exit 1; }

  {
    echo "==== $(date) PREPARE BOOT TEST [$MODE] ===="
    echo "patch: $PATCH"
    echo "patch md5: $(md5of "$PATCH")"
    echo "disk  md5: $(md5of "$TARGET")"
    umount_target
  } >> "$LOG" 2>&1

  mntroot rw || { show "!! mntroot rw failed" "see apply.log"; exit 1; }

  cat > "$JOB" <<EOS
# 临时任务：开机时把补丁挂到书库程序上，执行完立刻删除自己（下次开机即还原）
start on starting kppmainapp

task

script
  LOG=$LOG
  echo "=== \$(date) BOOT: bind mount [$MODE] ===" >> \$LOG
  if mount --bind $PATCH $TARGET; then
      echo "bind mount OK" >> \$LOG
  else
      echo "bind mount FAILED" >> \$LOG
  fi
  mntroot rw
  rm -f $JOB
  sync
  mntroot ro
  echo "job self-removed, next boot is clean" >> \$LOG
end script
EOS

  chmod 644 "$JOB"
  sync
  mntroot ro
  sync

  if command -v initctl >/dev/null 2>&1; then
    initctl reload-configuration >> "$LOG" 2>&1 && echo "initctl reload ok" >> "$LOG"
  fi
  ls -l "$JOB" >> "$LOG" 2>&1

  show "Boot test ready [$MODE]" "Rebooting..." "" "Popup gone? books OK?" "Broken? just reboot again"
  sleep 4
  reboot
  exit 0
fi

########################################################################
if [ "$ACTION" = "restore" ]; then
  [ -f "$ORIG" ] || { show "!! backup missing" "cannot restore"; exit 1; }
  echo "==== $(date) RESTORE ====" >> "$LOG"
  umount_target >> "$LOG" 2>&1 || { show "!! still mounted" "umount failed" "see apply.log"; exit 2; }
  {
    echo "cur  md5: $(md5of "$TARGET")"
    echo "orig md5: $(md5of "$ORIG")"
  } >> "$LOG"
  write_file "$ORIG" >> "$LOG" 2>&1 || { show "!! restore write failed" "see apply.log"; exit 5; }
  echo "after md5: $(md5of "$TARGET")" >> "$LOG"

  NEW=$(md5of "$TARGET")
  [ "$NEW" = "$(md5of "$ORIG")" ] || { show "!! restore mismatch" "disk: $NEW" "see apply.log"; exit 1; }
  show "Original restored OK" "Rebooting in 4s..."
  sleep 4
  reboot
  exit 0
fi

########################################################################
if [ "$ACTION" = "apply" ]; then
  [ -n "$PATCH" ] && [ -f "$PATCH" ] || { show "!! patch file missing" "$MODE"; exit 1; }
  [ -f "$ORIG" ] || { show "!! backup missing" "run extract first"; exit 1; }

  echo "==== $(date) APPLY [$MODE] ====" >> "$LOG"
  umount_target >> "$LOG" 2>&1 || { show "!! still mounted" "umount failed" "see apply.log"; exit 2; }

  CUR=$(md5of "$TARGET"); ORG=$(md5of "$ORIG"); PAT=$(md5of "$PATCH")
  {
    echo "cur  md5: $CUR"
    echo "orig md5: $ORG"
    echo "pat  md5: $PAT"
  } >> "$LOG"

  if [ "$CUR" = "$PAT" ]; then
    echo "already this patch on disk, skip writing" >> "$LOG"
  else
    case "$CUR" in
      "$ORG"|"$OLD1"|"$OLD2") echo "state recognised, writing" >> "$LOG" ;;
      *) show "!! unknown on-disk file" "md5: $CUR" "refusing to touch" "see apply.log"; exit 3 ;;
    esac
    [ -f "$TARGET.new" ] && echo "stale .new found: $(ls -l "$TARGET.new" 2>/dev/null)" >> "$LOG"
    write_file "$PATCH" >> "$LOG" 2>&1 || { show "!! write failed" "see apply.log"; exit 5; }
  fi

  echo "after md5: $(md5of "$TARGET")" >> "$LOG"
  if is_mounted; then echo "after mount: yes" >> "$LOG"; else echo "after mount: no" >> "$LOG"; fi

  NEW=$(md5of "$TARGET")
  WANT=$(md5of "$PATCH")
  if is_mounted; then show "!! still mounted" "umount failed" "see apply.log"; exit 1; fi
  if [ "$NEW" != "$WANT" ]; then
    show "!! md5 mismatch on disk" "disk: $NEW" "want: $WANT" "see apply.log"
    exit 1
  fi
  show "Patch on disk [$MODE]" "Rebooting in 4s..." "" "Popup gone = done" "Undo = restore"
  sleep 4
  reboot
  exit 0
fi

echo "usage: switch.sh boottest|apply|restore <regpatch|regtrue>"
exit 1
