#!/bin/sh
# 状态：既写到 /mnt/us/tnd/report-status.txt，也打印到屏幕（KUAL 输出页直接可见）。
EXT=/mnt/us/extensions/tomato-reader
. "$EXT/bin/common.sh"

PID=/var/tmp/tnd.pid
OUT=/mnt/us/tnd/report-status.txt

{
  echo "=== 番茄阅读服务状态 ==="
  date
  echo
  if [ -f "$PID" ] && kill -0 "$(cat "$PID")" 2>/dev/null; then
    echo "服务   : 运行中 (pid $(cat "$PID"))"
    echo "地址   : http://127.0.0.1:8080"
    echo
    echo "--- 本机 IP（同一 WiFi 下其他设备也能访问）---"
    ifconfig 2>/dev/null | grep "inet addr" | grep -v "127.0.0.1" | head -3
  else
    echo "服务   : 未运行"
  fi
  echo
  echo "--- 缓存 ---"
  if [ -d "$TND/data/cache" ]; then
    echo "已缓存章节: $(ls "$TND/data/cache" 2>/dev/null | wc -l)"
    du -sh "$TND/data" 2>/dev/null
  else
    echo "无缓存"
  fi
  echo
  echo "--- 设备凭据 ---"
  if [ -f "$TND/data/device.json" ]; then
    echo "已注册（匿名设备）"
  else
    echo "未注册（首次阅读时自动注册）"
  fi
  echo
  echo "--- 日志尾部 ---"
  tail -20 "$TND/tnd.log" 2>/dev/null || echo "(无日志)"
} > "$OUT" 2>&1

# 同样内容也打到 stdout，KUAL 会直接显示在输出页，不用去翻文件。
cat "$OUT"
echo
echo "以上状态已存到 tnd/report-status.txt"
