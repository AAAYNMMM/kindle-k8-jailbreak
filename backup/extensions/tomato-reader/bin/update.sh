#!/bin/sh
# KUAL 动作：kindle 自己连 GitHub 拉取最新代码（需要 WiFi 已连接）。
# 拉取/覆盖/重启都由 selfupdate.py 完成，结果写进 $TND/selfupdate.log。
EXT=/mnt/us/extensions/tomato-reader
. "$EXT/bin/common.sh"

if ! find_py; then
  echo "【失败】找不到 python3"
  exit 1
fi
use_py_env

if [ ! -f "$TND/selfupdate.py" ]; then
  echo "【失败】找不到 $TND/selfupdate.py"
  exit 1
fi

echo "正在从 GitHub 检查更新…"
"$PY" "$TND/selfupdate.py"
RC=$?
echo "========================================"
if [ "$RC" = "0" ]; then
  echo "更新完成（日志：$TND/selfupdate.log）"
else
  echo "更新有失败项，详见 $TND/selfupdate.log"
fi
echo "========================================"
exit $RC
