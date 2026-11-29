#!/bin/sh
# 番茄阅读服务启动器：负责找 python3、配好环境、前台运行 reader.py
# 由 bin/start.sh 在后台拉起。

TND=/mnt/us/tnd
cd "$TND" || exit 1

# kindle-python 把解释器装在 /mnt/us/python3，共享库也在它的 lib 下，
# 必须显式给 LD_LIBRARY_PATH，否则 libpython3.9.so 找不到。
PYDIR=""
for d in /mnt/us/python3 /mnt/us/python; do
  if [ -x "$d/bin/python3.9" ]; then PYDIR="$d"; PY="$d/bin/python3.9"; break; fi
  if [ -x "$d/bin/python3" ]; then PYDIR="$d"; PY="$d/bin/python3"; break; fi
done

if [ -n "$PYDIR" ]; then
  export LD_LIBRARY_PATH="$PYDIR/lib:$LD_LIBRARY_PATH"
else
  PY=$(command -v python3 2>/dev/null)
  [ -z "$PY" ] && { echo "!! python3 not found"; exit 1; }
fi

echo "=== $(date) start ==="
echo "python : $PY"
echo "libpath: ${LD_LIBRARY_PATH:-<none>}"
"$PY" -V 2>&1

exec "$PY" reader.py
