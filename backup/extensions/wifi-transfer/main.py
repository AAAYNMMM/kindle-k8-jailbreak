#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Kindle WiFi 传书 —— 基于 mzlogin/kual-wifi-transfer (MIT) 改造
原项目: https://github.com/mzlogin/kual-wifi-transfer

相对原版的改动（都是为了让它在 5.16.x 固件上稳定跑）：
  1. 进程管理改用 pidfile，不再依赖设备上不一定存在的 lsof
  2. 目录固定 /mnt/us/documents，文件名只取 basename，防目录穿越
  3. 上传主体改成「按 Content-Length 精确截断」，不再逐行 readline，大文件快很多
  4. 只接受电子书扩展名，避免随手传进来一个 .bin 被系统当成更新包
  5. 首页显示设备 IP、剩余空间、已上传数量
  6. 额外接受白名单里的代码文件名（reader.py / tndlib.py …），直接落到
     /mnt/us/tnd 或扩展目录；核心文件更新后自动重启番茄服务

用法: python3 main.py run|stop|status
"""

import os
import re
import sys
import shutil
import socket
import mimetypes
import posixpath
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from http import HTTPStatus

try:
    from http.server import ThreadingHTTPServer as _Server
except ImportError:  # python < 3.7
    from socketserver import ThreadingMixIn

    class _Server(ThreadingMixIn, HTTPServer):
        daemon_threads = True

BIND_PORT = int(os.environ.get("WIFI_PORT", "8000"))
DOCS_DIR = os.environ.get("WIFI_DOCS", "/mnt/us/documents")
TND_DIR = os.environ.get("WIFI_TND", "/mnt/us/tnd")
EXT_DIR = os.environ.get("WIFI_EXT", "/mnt/us/extensions")
PIDFILE = os.environ.get("WIFI_PID", "/var/tmp/wifi-transfer.pid")
VERSION = "1.3.0-k8"

ALLOWED_EXT = (
    ".azw3", ".azw", ".mobi", ".epub", ".pdf", ".txt",
    ".prc", ".pdb", ".doc", ".docx", ".rtf", ".fb2",
    ".cbz", ".cbr", ".zip", ".kfx", ".azw3.tmp",
)

# 代码上传白名单：只认这些文件名，内容写到固定位置（不能传别的名字，也不能指定路径）
# 值：(目标路径, 是否可执行, 写入后是否重启番茄服务)
CODE_TARGETS = {
    "reader.py": (os.path.join(TND_DIR, "reader.py"), False, True),
    "tndlib.py": (os.path.join(TND_DIR, "tndlib.py"), False, True),
    "mobilib.py": (os.path.join(TND_DIR, "mobilib.py"), False, True),
    "azwlib.py": (os.path.join(TND_DIR, "azwlib.py"), False, True),
    "selfupdate.py": (os.path.join(TND_DIR, "selfupdate.py"), False, False),
    "run.sh": (os.path.join(TND_DIR, "run.sh"), True, True),
    "update.sh": (os.path.join(EXT_DIR, "tomato-reader", "bin", "update.sh"), True, False),
    "start.sh": (os.path.join(EXT_DIR, "tomato-reader", "bin", "start.sh"), True, False),
    "stop.sh": (os.path.join(EXT_DIR, "tomato-reader", "bin", "stop.sh"), True, False),
    "common.sh": (os.path.join(EXT_DIR, "tomato-reader", "bin", "common.sh"), True, False),
    "wifi.sh": (os.path.join(EXT_DIR, "wifi-transfer", "bin", "wifi.sh"), True, False),
    "main.py": (os.path.join(EXT_DIR, "wifi-transfer", "main.py"), False, False),
}

PAGE_HEAD = """<!DOCTYPE html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Kindle 传书</title>
<style>
 body{font-family:-apple-system,"Segoe UI",Roboto,sans-serif;margin:0;padding:24px;
      background:#f5f5f5;color:#111;text-align:center}
 h1{font-size:20px;margin:8px 0 4px}
 .sub{color:#666;font-size:13px;margin-bottom:18px}
 .card{background:#fff;border-radius:12px;padding:20px;max-width:520px;margin:0 auto 14px;
       box-shadow:0 1px 4px rgba(0,0,0,.08)}
 input[type=file]{width:100%;margin:10px 0 16px;font-size:14px}
 input[type=submit]{width:100%;padding:14px;font-size:17px;border:0;border-radius:10px;
       background:#1a73e8;color:#fff;font-weight:600}
 .ok{color:#0b8043;font-weight:600}.bad{color:#c5221f;font-weight:600}
 .meta{font-size:12px;color:#888;line-height:1.7}
 code{background:#eee;padding:1px 4px;border-radius:4px}
</style></head><body>
<h1>Kindle 传书</h1>
<div class="sub">文件直接落到 """ + DOCS_DIR + """</div>
"""

PAGE_TAIL = """<div class="meta">WiFi Transfer %s · 传完回到 Kindle 书架即可看到</div>
</body></html>""" % VERSION


def disk_free():
    try:
        st = os.statvfs(DOCS_DIR)
        return st.f_bavail * st.f_frsize / 1024.0 / 1024.0
    except Exception:
        return -1


def list_books():
    try:
        names = [n for n in os.listdir(DOCS_DIR) if os.path.splitext(n)[1].lower() in ALLOWED_EXT]
    except Exception:
        return []
    return sorted(names, key=lambda n: -os.path.getmtime(os.path.join(DOCS_DIR, n)))[:8]


class Handler(BaseHTTPRequestHandler):
    server_version = "KindleWiFiTransfer/" + VERSION
    protocol_version = "HTTP/1.0"

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    # ---------------- 页面 ----------------
    def page(self, body):
        html = (PAGE_HEAD + body + PAGE_TAIL).encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(html)))
        self.end_headers()
        self.wfile.write(html)

    def do_GET(self):
        if urllib.parse.urlsplit(self.path).path not in ("/", "/index.html"):
            self.send_error(HTTPStatus.NOT_FOUND, "Only upload page here")
            return

        free = disk_free()
        books = list_books()
        rows = "".join('<div>%s</div>' % n for n in books) or "<div>（还没有书）</div>"
        body = """
<div class="card">
  <form enctype="multipart/form-data" method="post" action="/upload">
    <input name="file" type="file" accept=".azw3,.azw,.mobi,.epub,.pdf,.txt,.cbz,.fb2">
    <input type="submit" value="上传到 Kindle">
  </form>
  <div class="meta">一次传一个文件 · 支持 azw3 / azw / mobi / epub / pdf / txt</div>
</div>
<div class="card">
  <form enctype="multipart/form-data" method="post" action="/upload">
    <input name="file" type="file" accept=".py,.sh">
    <input type="submit" value="上传代码（番茄模块）">
  </form>
  <div class="meta">只认白名单文件名：reader.py / tndlib.py / mobilib.py / azwlib.py / selfupdate.py / run.sh / update.sh / main.py 等<br>
  核心文件更新后会自动重启番茄服务</div>
</div>
<div class="card">
  <div class="meta" style="text-align:left">
    可用空间：<b>%s</b><br>
    最近的文件：%s
  </div>
</div>
""" % (("%.0f MB" % free) if free >= 0 else "未知", rows)
        self.page(body)

    # ---------------- 上传 ----------------
    def do_POST(self):
        if urllib.parse.urlsplit(self.path).path != "/upload":
            self.send_error(HTTPStatus.NOT_FOUND, "Unknown endpoint")
            return
        ok, msg = self.receive()
        cls = "ok" if ok else "bad"
        self.page('<div class="card"><p class="%s">%s</p>'
                  '<p><a href="/">继续上传</a></p></div>' % (cls, msg))

    def receive(self):
        ctype = self.headers.get("Content-Type", "")
        if "multipart/form-data" not in ctype or "boundary=" not in ctype:
            return False, "请求不是文件上传"
        boundary = ctype.split("boundary=", 1)[1].strip().strip('"')
        if not boundary:
            return False, "缺少 boundary"
        try:
            remain = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return False, "Content-Length 无效"
        marker = ("--" + boundary).encode()

        # 逐行读到 part 头部结束
        line = self.rfile.readline()
        remain -= len(line)
        if marker not in line:
            return False, "数据格式不正确"

        filename = None
        while True:
            line = self.rfile.readline()
            remain -= len(line)
            if not line or line in (b"\r\n", b"\n"):
                break
            m = re.search(rb'filename="([^"]*)"', line)
            if m:
                filename = m.group(1).decode("utf-8", "replace")

        if not filename:
            return False, "没有选择文件"

        # 只取文件名部分，去掉任何路径
        filename = os.path.basename(filename.replace("\\", "/")).strip()
        filename = filename.replace("\x00", "")
        if not filename or filename in (".", ".."):
            return False, "文件名不合法"

        ext = os.path.splitext(filename)[1].lower()
        code = CODE_TARGETS.get(filename)
        if code is not None:
            dest, is_exec, need_restart = code
            as_code = True
        elif ext in ALLOWED_EXT:
            dest, is_exec, need_restart, as_code = os.path.join(DOCS_DIR, filename), False, False, False
        elif ext in (".py", ".sh"):
            return False, "不在代码白名单里的文件：%s" % filename
        else:
            return False, "不支持的格式：%s（只允许电子书或白名单代码文件）" % (ext or "无扩展名")

        # 尾部 = \r\n + --boundary-- + \r\n
        tail_len = 2 + len(marker) + 2 + 2
        data_len = remain - tail_len
        if data_len <= 0:
            return False, "文件内容为空"
        if data_len > 8 * 1024 * 1024:
            return False, "文件太大（上限 8 MB）"

        tmp = dest + ".part"
        try:
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with open(tmp, "wb") as out:
                left = data_len
                carry = b""
                while left > 0:
                    chunk = self.rfile.read(min(65536, left))
                    if not chunk:
                        break
                    got = len(chunk)
                    left -= got
                    if as_code:
                        chunk = carry + chunk
                        if chunk.endswith(b"\r"):
                            carry, chunk = b"\r", chunk[:-1]
                        else:
                            carry = b""
                        chunk = chunk.replace(b"\r\n", b"\n")
                    out.write(chunk)
                if carry:
                    out.write(carry)
            # 校验尾部标记，确认截断位置算对了
            tail = self.rfile.read(tail_len)
            if marker not in tail:
                os.remove(tmp)
                return False, "数据结尾校验失败，请重试"
            if is_exec:
                try:
                    os.chmod(tmp, 0o755)
                except OSError:
                    pass
            os.replace(tmp, dest)
            os.system("sync")
        except Exception as e:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except Exception:
                    pass
            return False, "写入失败：%s" % e

        if as_code:
            shutil.rmtree(os.path.join(TND_DIR, "__pycache__"), ignore_errors=True)
            sys.stderr.write("code upload: %s -> %s\n" % (filename, dest))
            note = ""
            if need_restart:
                r = os.system("/bin/sh %s >/dev/null 2>&1"
                              % os.path.join(EXT_DIR, "tomato-reader", "bin", "start.sh"))
                note = "，番茄服务已重启" if r == 0 else "，但重启番茄服务失败（看 tnd/tnd.log）"
            elif filename == "main.py":
                note = "（WiFi 传书本身要从 KUAL 重启后生效）"
            return True, "已更新代码：%s -> %s%s" % (filename, dest, note)

        size = os.path.getsize(dest) / 1024.0 / 1024.0
        return True, "已保存：%s（%.1f MB）" % (filename, size)


# ---------------- 进程控制 ----------------
def read_pid():
    try:
        return int(open(PIDFILE).read().strip())
    except Exception:
        return 0


def alive(pid):
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "unknown"


def eips(line, text):
    os.system('eips 2 %d "%s"' % (line, text))


def cmd_run():
    srv = _Server(("0.0.0.0", BIND_PORT), Handler)
    open(PIDFILE, "w").write(str(os.getpid()))
    ip = local_ip()
    msg = "http://%s:%d" % (ip, BIND_PORT)
    sys.stderr.write("serving on %s\n" % msg)
    eips(3, "WiFi Transfer ready")
    eips(6, msg)
    eips(9, "open it on PC / phone")
    try:
        srv.serve_forever()
    finally:
        try:
            os.remove(PIDFILE)
        except Exception:
            pass


def cmd_stop():
    pid = read_pid()
    if alive(pid):
        os.kill(pid, 15)
        eips(3, "WiFi Transfer stopped")
    else:
        eips(3, "not running")
    try:
        os.remove(PIDFILE)
    except Exception:
        pass


def cmd_status():
    pid = read_pid()
    if alive(pid):
        eips(3, "running, pid %d" % pid)
        eips(6, "http://%s:%d" % (local_ip(), BIND_PORT))
    else:
        eips(3, "not running")


if __name__ == "__main__":
    action = sys.argv[1] if len(sys.argv) > 1 else "status"
    if action == "run":
        cmd_run()
    elif action == "stop":
        cmd_stop()
    elif action == "status":
        cmd_status()
    else:
        print("usage: main.py run|stop|status")
        sys.exit(1)
