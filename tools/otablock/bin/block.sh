#!/bin/sh
# 封堵 Kindle OTA 升级：把升级程序替换成空壳，并在根目录阻断下载
LOG=/mnt/us/ota_block.log
exec >>"$LOG" 2>&1
echo "======== $(date) BLOCK START ========"

mntroot rw || { echo "!! mntroot rw 失败，放弃"; exit 1; }

FOUND=0
for p in /usr/bin/otav3 /usr/bin/otaupd /usr/sbin/otav3 /usr/sbin/otaupd; do
    [ -f "$p" ] || continue
    FOUND=1
    if [ -f "$p.bck" ]; then
        echo "已备份过: $p.bck"
    else
        mv "$p" "$p.bck" && echo "已备份: $p -> $p.bck"
    fi
    printf '#!/bin/sh\n/bin/true\n' > "$p"
    chmod 755 "$p"
    echo "已替换为惰性空壳: $p  ($(ls -l "$p" | awk '{print $5}') 字节)"
done
[ "$FOUND" = 0 ] && echo "!! 没找到任何 OTA 二进制，固件结构可能不同，请把此日志发回"

# 删除已下载的升级包，并阻断后续下载
rm -f /mnt/us/update*.bin 2>/dev/null && echo "已清理根目录 update*.bin"
rm -rf /mnt/us/update.bin.tmp.partial 2>/dev/null
mkdir -p /mnt/us/update.bin.tmp.partial
echo "已建立下载阻断目录: /mnt/us/update.bin.tmp.partial"

sync
mntroot ro
echo "======== $(date) BLOCK DONE, 即将重启 ========"
sync
reboot
