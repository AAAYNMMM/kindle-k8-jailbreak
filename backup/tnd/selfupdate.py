#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从 GitHub 仓库拉取最新代码，原地覆盖 /mnt/us/tnd 与扩展里的文件。

用法（设备上由 KUAL 的「3. 从 GitHub 更新代码」调用，或手动）：
    python3 selfupdate.py            # 拉取 + 写入 + 需要时重启番茄服务
    python3 selfupdate.py --check    # 只检查哪些文件有更新，不写入
    python3 selfupdate.py --no-restart

只拉白名单里的文件（见 FILES），不会动 data/ 里的书单、缓存、设备号。
拉取顺序见 BASES（国内优先 jsdelivr fastly/gcore 与 ghproxy.net），前一个不通自动换下一个。
结果写进 /mnt/us/tnd/selfupdate.log，并打印到 stdout。
"""
import http.client
import os
import re
import shutil
import ssl
import subprocess
import sys
import time
import urllib.parse

VERSION = 3   # selfupdate.py 自身的版本；镜像缓存滞后时避免把本地新版换回旧版
REPO = os.environ.get("TND_UPDATE_REPO", "AAAYNMMM/kindle-k8-jailbreak")
BRANCH = os.environ.get("TND_UPDATE_BRANCH", "main")
ROOT = os.environ.get("TND_UPDATE_ROOT", "/mnt/us")   # 设备根；本地测试可覆盖

# 下载源顺序：Kindle 在国内网络下 raw.githubusercontent / cdn.jsdelivr 会被重置，
# 实测可用的是 fastly/gcore.jsdelivr 和 ghproxy.net；gh-proxy.com 能通但会缓存旧文件，放最后。
_RAW = "https://raw.githubusercontent.com/%s/%s/%%s" % (REPO, BRANCH)
_JS_FASTLY = "https://fastly.jsdelivr.net/gh/%s@%s/%%s" % (REPO, BRANCH)
_JS_GCORE = "https://gcore.jsdelivr.net/gh/%s@%s/%%s" % (REPO, BRANCH)
_JS_CDN = "https://cdn.jsdelivr.net/gh/%s@%s/%%s" % (REPO, BRANCH)
_GHPROXY_NET = "https://ghproxy.net/" + _RAW
_GHPROXY = "https://gh-proxy.com/" + _RAW
BASES = [b for b in (os.environ.get("TND_UPDATE_BASE", "").strip(),
                     _JS_FASTLY, _JS_GCORE, _GHPROXY_NET,
                     _RAW, _JS_CDN, _GHPROXY) if b]

# (仓库内路径, 设备相对 ROOT 的路径, 是否可执行)
FILES = [
    ("backup/tnd/reader.py", "tnd/reader.py", False),
    ("backup/tnd/tndlib.py", "tnd/tndlib.py", False),
    ("backup/tnd/mobilib.py", "tnd/mobilib.py", False),
    ("backup/tnd/selfupdate.py", "tnd/selfupdate.py", False),
    ("backup/tnd/run.sh", "tnd/run.sh", True),
    ("backup/extensions/tomato-reader/menu.json", "extensions/tomato-reader/menu.json", False),
    ("backup/extensions/tomato-reader/config.xml", "extensions/tomato-reader/config.xml", False),
    ("backup/extensions/tomato-reader/bin/common.sh", "extensions/tomato-reader/bin/common.sh", True),
    ("backup/extensions/tomato-reader/bin/start.sh", "extensions/tomato-reader/bin/start.sh", True),
    ("backup/extensions/tomato-reader/bin/stop.sh", "extensions/tomato-reader/bin/stop.sh", True),
    ("backup/extensions/tomato-reader/bin/update.sh", "extensions/tomato-reader/bin/update.sh", True),
    ("backup/extensions/wifi-transfer/main.py", "extensions/wifi-transfer/main.py", False),
    ("backup/extensions/wifi-transfer/menu.json", "extensions/wifi-transfer/menu.json", False),
    ("backup/extensions/wifi-transfer/config.xml", "extensions/wifi-transfer/config.xml", False),
    ("backup/extensions/wifi-transfer/bin/wifi.sh", "extensions/wifi-transfer/bin/wifi.sh", True),
]

# 这些文件变了才需要重启番茄阅读服务；只改扩展脚本不用重启
CORE_FILES = ("tnd/reader.py", "tnd/tndlib.py", "tnd/mobilib.py", "tnd/run.sh")


class HttpError(IOError):
    """服务器有回应但状态码不是 200（比如文件不存在 404）。"""

    def __init__(self, status):
        IOError.__init__(self, "HTTP %d" % status)
        self.status = status


class Fetcher(object):
    """同一主机的 HTTPS 连接复用，免得每拉一个文件都重做一次 TLS 握手（Kindle 上很慢）。"""

    def __init__(self):
        self._ctx = None
        self._conn = {}

    def get(self, url, timeout=10):
        for _ in range(3):
            parts = urllib.parse.urlsplit(url)
            host = parts.hostname
            path = parts.path or "/"
            if parts.query:
                path += "?" + parts.query
            conn = self._conn.get(host)
            try:
                if conn is None:
                    if parts.scheme != "https":
                        conn = http.client.HTTPConnection(host, parts.port or 80, timeout=timeout)
                    else:
                        if self._ctx is None:
                            ctx = ssl.create_default_context()
                            ctx.check_hostname = False
                            ctx.verify_mode = ssl.CERT_NONE
                            self._ctx = ctx
                        conn = http.client.HTTPSConnection(host, parts.port or 443,
                                                           timeout=timeout, context=self._ctx)
                    self._conn[host] = conn
                conn.request("GET", path, headers={"User-Agent": "tnd-selfupdate/1.0",
                                                   "Connection": "keep-alive"})
                resp = conn.getresponse()
                body = resp.read()
            except Exception:
                self._conn.pop(host, None)
                try:
                    if conn is not None:
                        conn.close()
                except Exception:
                    pass
                raise
            if resp.status in (301, 302, 303, 307, 308):
                loc = resp.getheader("Location")
                if not loc:
                    raise IOError("重定向缺少 Location")
                url = urllib.parse.urljoin(url, loc)
                continue
            if resp.will_close:
                self._conn.pop(host, None)
            if resp.status != 200:
                raise HttpError(resp.status)
            return body
        raise IOError("重定向次数过多")


def _selfupdate_ver(blob):
    """从 selfupdate.py 源码里取 VERSION = N；老版本没有这行就当 0。"""
    if not blob:
        return 0
    m = re.search(rb"^VERSION\s*=\s*(\d+)", blob, re.M)
    return int(m.group(1)) if m else 0


def main():
    args = set(sys.argv[1:])
    check_only = "--check" in args
    no_restart = "--no-restart" in args
    log_path = os.path.join(ROOT, "tnd", "selfupdate.log")

    def log(msg):
        line = "%s %s" % (time.strftime("%m-%d %H:%M:%S"), msg)
        print(line)
        sys.stdout.flush()
        try:
            os.makedirs(os.path.dirname(log_path), exist_ok=True)
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass

    fetcher = Fetcher()
    base_i = [0]

    def fetch(repo_path):
        last = None
        http_err = None
        for k in range(len(BASES)):
            i = (base_i[0] + k) % len(BASES)
            try:
                data = fetcher.get(BASES[i] % repo_path)
                base_i[0] = i
                # 白名单里都是文本文件：统一成 LF，免得仓库里混进 CRLF 把 .sh 弄坏/反复判不同
                return data.replace(b"\r\n", b"\n")
            except HttpError as exc:
                last = exc
                http_err = exc
            except Exception as exc:
                last = exc
        # 有下载源明确回了 HTTP 错误码（比如 404）：按单个文件失败处理；
        # 所有源都是连不上/超时：抛原始网络异常，交给上层判断是不是断网
        if http_err is not None:
            raise http_err
        raise last

    log("=== 从 %s@%s 检查更新%s ===" % (REPO, BRANCH, "（只看不写）" if check_only else ""))
    changed, failed, same = [], [], 0
    net_fail = 0
    aborted = False
    for repo_path, rel, is_exec in FILES:
        dst = os.path.join(ROOT, rel)
        try:
            data = fetch(repo_path)
        except HttpError as exc:
            failed.append(rel)
            log("失败  %s：%s" % (rel, exc))
            continue
        except Exception as exc:
            failed.append(rel)
            net_fail += 1
            log("失败  %s：%s" % (rel, exc))
            if net_fail >= 2:
                aborted = True
                log("网络不通：所有下载源都连不上，跳过剩余文件")
                break
            continue
        net_fail = 0
        try:
            with open(dst, "rb") as f:
                old = f.read()
        except Exception:
            old = None
        if old == data:
            same += 1
            continue
        if rel == "tnd/selfupdate.py" and _selfupdate_ver(data) < _selfupdate_ver(old):
            log("跳过 tnd/selfupdate.py：镜像上还是旧版（v%d < 本地 v%d），等镜像刷新后再试"
                % (_selfupdate_ver(data), _selfupdate_ver(old)))
            continue
        if check_only:
            changed.append(rel)
            log("可更新 %s（%d 字节）" % (rel, len(data)))
            continue
        tmp = dst + ".new"
        try:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            with open(tmp, "wb") as f:
                f.write(data)
            if is_exec:
                try:
                    os.chmod(tmp, 0o755)
                except OSError:
                    pass
            os.replace(tmp, dst)
        except Exception as exc:
            failed.append(rel)
            log("写入失败 %s：%s" % (rel, exc))
            try:
                os.remove(tmp)
            except Exception:
                pass
            continue
        changed.append(rel)
        log("已更新 %s" % rel)

    if changed and not check_only:
        shutil.rmtree(os.path.join(ROOT, "tnd", "__pycache__"), ignore_errors=True)
        if any(c in CORE_FILES for c in changed) and not no_restart and ROOT == "/mnt/us":
            start_sh = os.path.join(ROOT, "extensions", "tomato-reader", "bin", "start.sh")
            log("重启番茄阅读服务…")
            try:
                p = subprocess.run(["/bin/sh", start_sh], stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, timeout=90)
                out = (p.stdout or b"").decode("utf-8", "replace")
                for ln in out.strip().splitlines()[-8:]:
                    log("  " + ln)
                if p.returncode != 0:
                    failed.append("restart")
            except Exception as exc:
                failed.append("restart")
                log("重启失败：%s" % exc)
        elif any(c in CORE_FILES for c in changed):
            log("核心代码有更新：因为带 --no-restart（或不在设备上），没有重启服务")
    log("完成：更新 %d 个，无变化 %d 个，失败 %d 个%s"
        % (len(changed), same, len(failed), "（网络不通已中止）" if aborted else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
