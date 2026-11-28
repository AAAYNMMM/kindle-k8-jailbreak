#!/bin/sh
# 状态检查：磁盘上是原版、官方补丁还是保守版补丁；是否处于临时挂载状态。
DIR=/mnt/us/extensions/KPPfix
FILES=$DIR/files
LOG=$DIR/status.log
TARGET=/app/KPPMainApp/js/KPPMainApp.js.hbc

ORIG=$FILES/KPPMainApp.js.hbc.orig
REG=$FILES/KPPMainApp.js.hbc.regpatch
RT=$FILES/KPPMainApp.js.hbc.regtrue

md5of() { md5sum "$1" 2>/dev/null | awk '{print $1}'; }
is_mounted() { grep -q " $TARGET " /proc/mounts 2>/dev/null; }

CUR=$(md5of "$TARGET")
ORG=$(md5of "$ORIG")
C_REG=$(md5of "$REG")
C_RT=$(md5of "$RT")

if is_mounted; then MNT="YES (temporary)"; else MNT="no"; fi

case "$CUR" in
  "$ORG")   STATE="ORIGINAL" ;;
  "$C_REG") STATE="PATCHED (official)" ;;
  "$C_RT")  STATE="PATCHED (regtrue)" ;;
  eefe18ad19a0dc147eb1c5b27836d5aa) STATE="OLD dialog-patch (bad)" ;;
  *) STATE="UNKNOWN" ;;
esac

{
  echo "==== $(date) STATUS ===="
  echo "state  : $STATE"
  echo "mounted: $MNT"
  echo "disk   : $CUR"
  echo "orig   : $ORG"
  echo "official: $C_REG"
  echo "regtrue : $C_RT"
  echo "-- mount table --"
  grep " $TARGET " /proc/mounts 2>/dev/null
  echo "-- version --"
  cat /etc/version.txt 2>/dev/null
  echo "-- ota binaries (20 bytes = blocked stub) --"
  ls -l /usr/bin/otav3 /usr/bin/otaupd /usr/bin/otav3.bck /usr/bin/otaupd.bck 2>/dev/null
  echo "-- js dir --"
  ls -l /app/KPPMainApp/js/ 2>/dev/null
  echo "-- time --"
  date
  date -u
} > "$LOG" 2>&1

OTASZ=$(stat -c%s /usr/bin/otav3 2>/dev/null)
if [ -n "$OTASZ" ] && [ "$OTASZ" -lt 100 ]; then OTA="ota: blocked"; else OTA="ota: NOT blocked"; fi

if command -v eips >/dev/null 2>&1; then
    eips -c
    eips 2 2  "==== KPP status ===="
    eips 2 4  "state  : $STATE"
    eips 2 6  "mounted: $MNT"
    eips 2 8  "disk   : $CUR"
    eips 2 10 "$OTA"
    eips 2 13 "official patch:"
    eips 2 14 "$C_REG"
    eips 2 16 "detail: extensions\\KPPfix"
    eips 2 17 "        \\status.log"
fi
exit 0
