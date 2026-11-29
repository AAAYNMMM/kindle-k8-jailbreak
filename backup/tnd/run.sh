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

# 只用 Kindle 原生阅读器（MOBI）看书，跳过 EPUB 打包（省一份 ~2MB 文件 + 完本那次打包）。
# 想保留 EPUB（供 KOReader 整本下载）就把这行删掉，或改成 export TND_SKIP_EPUB=0。
export TND_SKIP_EPUB=1

exec "$PY" reader.py
