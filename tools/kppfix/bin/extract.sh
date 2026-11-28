#!/bin/sh
# 取出书库界面程序 KPPMainApp.js.hbc 原始文件，供电脑端打补丁。全程只读，不改系统。
DIR=/mnt/us/extensions/KPPfix
FILES=$DIR/files
LOG=$DIR/extract.log
TARGET=/app/KPPMainApp/js/KPPMainApp.js.hbc
mkdir -p "$FILES"

{
  echo "==== $(date) EXTRACT ===="
  echo "-- prettyversion --"; cat /etc/prettyversion.txt 2>/dev/null
  echo "-- version --";       cat /etc/version.txt 2>/dev/null
  echo "-- app js dir --";    ls -l /app/KPPMainApp/js/ 2>/dev/null
  echo "-- target size --";   stat -c%s "$TARGET" 2>/dev/null
  echo "-- target md5 --";    md5sum "$TARGET" 2>/dev/null
  echo "-- upstart jobs --";  ls /etc/upstart/ 2>/dev/null | grep -i kpp
  echo "-- reginfo keys --";  grep -o 'deviceName\|userName\|registrationKey\|countryCode' /var/local/java/prefs/reginfo 2>/dev/null | sort -u
  echo "-- copy --"
  cp -f "$TARGET" "$FILES/KPPMainApp.js.hbc.orig" && echo "copied ok"
  sync
  echo "-- files --"; ls -l "$FILES" 2>/dev/null
  echo "==== DONE ===="
} > "$LOG" 2>&1

SZ=$(stat -c%s "$TARGET" 2>/dev/null)
MD5=$(md5sum "$TARGET" 2>/dev/null | awk '{print $1}')
if command -v eips >/dev/null 2>&1; then
    eips -c
    eips 2 3  "==== KPP extract ===="
    if [ -f "$FILES/KPPMainApp.js.hbc.orig" ]; then
        eips 2 6  "OK  size: $SZ"
        eips 2 8  "md5:"
        eips 2 10 "$MD5"
        eips 2 14 "Now plug USB and read"
        eips 2 16 "extensions\\KPPfix\\extract.log"
    else
        eips 2 6  "FAILED - file not found"
        eips 2 9  "see extract.log"
    fi
fi
exit 0
