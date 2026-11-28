#!/bin/sh
# 状态检查：显示磁盘上到底是原版还是补丁版、是否处于临时挂载状态。
# 顺便查 OTA 封堵的两个二进制（能反映系统分区写入是否真的持久）。
DIR=/mnt/us/extensions/KPPfix
FILES=$DIR/files
LOG=$DIR/status.log
TARGET=/app/KPPMainApp/js/KPPMainApp.js.hbc
PATCH=$FILES/KPPMainApp.js.hbc.patched
ORIG=$FILES/KPPMainApp.js.hbc.orig

md5of() { md5sum "$1" 2>/dev/null | awk '{print $1}'; }
is_mounted() { grep -q " $TARGET " /proc/mounts 2>/dev/null; }

CUR=$(md5of "$TARGET"); ORG=$(md5of "$ORIG"); PAT=$(md5of "$PATCH")

if is_mounted; then MNT="YES (temporary)"; else MNT="no"; fi

if [ "$CUR" = "$PAT" ]; then STATE="PATCHED on disk"
elif [ "$CUR" = "$ORG" ]; then STATE="ORIGINAL on disk"
else STATE="UNKNOWN"; fi

{
  echo "==== $(date) STATUS ===="
  echo "state : $STATE"
  echo "mounted: $MNT"
  echo "disk  : $CUR"
  echo "orig  : $ORG"
  echo "pat   : $PAT"
  echo "-- mount table --"
  grep " $TARGET " /proc/mounts 2>/dev/null
  echo "-- ota binaries (20 bytes = blocked stub) --"
  ls -l /usr/bin/otav3 /usr/bin/otaupd /usr/bin/otav3.bck /usr/bin/otaupd.bck 2>/dev/null
  echo "-- js dir --"
  ls -l /app/KPPMainApp/js/ 2>/dev/null
} > "$LOG" 2>&1

OTASZ=$(stat -c%s /usr/bin/otav3 2>/dev/null)
if [ -n "$OTASZ" ] && [ "$OTASZ" -lt 100 ]; then OTA="ota: $OTASZ B (blocked)"; else OTA="ota: $OTASZ B (not blocked?)"; fi

if command -v eips >/dev/null 2>&1; then
    eips -c
    eips 2 3  "==== KPP status ===="
    eips 2 6  "state  : $STATE"
    eips 2 8  "mounted: $MNT"
    eips 2 10 "disk   : $CUR"
    eips 2 12 "patch  : $PAT"
    eips 2 14 "$OTA"
    eips 2 17 "detail: extensions\\KPPfix"
    eips 2 18 "        \\status.log"
fi
exit 0
