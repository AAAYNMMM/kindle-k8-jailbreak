#!/bin/sh
# 恢复 OTA 升级能力（回官方、降级、恢复出厂前需要恢复）
LOG=/mnt/us/ota_block.log
exec >>"$LOG" 2>&1
echo "======== $(date) RESTORE START ========"

mntroot rw || { echo "!! mntroot rw 失败，放弃"; exit 1; }

for p in /usr/bin/otav3 /usr/bin/otaupd /usr/sbin/otav3 /usr/sbin/otaupd; do
    if [ -f "$p.bck" ]; then
        mv -f "$p.bck" "$p" && echo "已恢复: $p"
    fi
done

rm -rf /mnt/us/update.bin.tmp.partial 2>/dev/null
echo "已移除下载阻断目录"

sync
mntroot ro
echo "======== $(date) RESTORE DONE, 即将重启 ========"
sync
reboot
