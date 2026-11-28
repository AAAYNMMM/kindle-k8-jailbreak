#!/bin/sh
# 把 OTA 封堵状态直接打印到墨水屏上（eips 只支持英文，故输出 ASCII）
OUT=/mnt/us/ota_status.txt
{
  echo "OTA status $(date)"
  for p in /usr/bin/otav3 /usr/bin/otaupd /usr/sbin/otav3 /usr/sbin/otaupd; do
      if [ -f "$p" ] && [ -f "$p.bck" ]; then
          sz=$(stat -c%s "$p" 2>/dev/null || echo 0)
          if [ "$sz" -lt 100 ]; then
              echo "$p : BLOCKED (${sz}B stub)"
          else
              echo "$p : NOT blocked (${sz}B)"
          fi
      elif [ -f "$p" ]; then
          echo "$p : present, NOT blocked"
      elif [ -f "$p.bck" ]; then
          echo "$p : backup only, main missing"
      else
          echo "$p : absent"
      fi
  done
  if [ -d /mnt/us/update.bin.tmp.partial ]; then
      echo "download blocker dir : OK"
  else
      echo "download blocker dir : MISSING"
  fi
  n=$(ls /mnt/us/update*.bin 2>/dev/null | wc -l)
  echo "update packages in root : $n"
} > "$OUT" 2>&1

if command -v eips >/dev/null 2>&1; then
    eips -c
    eips 2 2 "==== OTA status ===="
    i=5
    while read -r line; do
        eips 2 $i "$line"
        i=$((i+2))
        [ $i -gt 27 ] && break
    done < "$OUT"
fi
