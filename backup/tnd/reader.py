# -*- coding: utf-8 -*-
"""番茄小说 Kindle 本地阅读服务。

KUAL 启动后在 Kindle 浏览器访问 http://127.0.0.1:8080 即可按章阅读，
后台自动预取下一章，翻页基本零等待。

只用标准库，兼容 Python 3.7+（ThreadingHTTPServer 需 3.7+）。
"""
import glob
import hashlib
import html
import json
import os
import queue
import re
import sys
import threading
import time
import traceback
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mobilib  # noqa: E402
import tndlib as T  # noqa: E402

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
CACHE_DIR = os.path.join(DATA_DIR, "cache")
TOC_DIR = os.path.join(DATA_DIR, "toc")
WARM_DIR = os.path.join(DATA_DIR, "warm")
SEARCH_DIR = os.path.join(DATA_DIR, "search")
# 连载落地目录：后台每拉完一批就把整本重写到这里，KOReader 里重开即见新章
DOC_DIR = os.environ.get("TND_DOC_DIR", "/mnt/us/documents")
DEVICE_FILE = os.path.join(DATA_DIR, "device.json")
RECENT_FILE = os.path.join(DATA_DIR, "recent.json")
BOOKS_FILE = os.path.join(DATA_DIR, "books.json")
META_FILE = os.path.join(DATA_DIR, "meta.json")
PORT = int(os.environ.get("TND_PORT", "8080"))
TOC_URL = "https://fanqienovel.com/api/reader/directory/detail?bookId=%s"
# App 搜索接口：和正文同一个签名体系，拼音也能命中（shiri -> 十日终焉）
SEARCH_URL = "https://api5-normal-sinfonlinec.fqnovel.com/reading/bookapi/search/page/v/"
SEARCH_PER_PAGE = 10
# 下载已改成「串行单包」（与官方「缓存全本」一致：一次一包最多 30 章，下完再下一包）。
# 这里保留的 workers 只影响解码队列的容量上限，不再控制下载并发；调大调小都不会改变
# 「一次一包」的节奏。服务端大约 30 条/秒会开始回空包，真被限流时下面的重试逻辑会
# 自动降速，不会像以前那样静默跳过整段章节。
FETCH_WORKERS = int(os.environ.get("TND_WORKERS", "8"))
FETCH_TRIES = 6

os.makedirs(CACHE_DIR, exist_ok=True)
os.makedirs(TOC_DIR, exist_ok=True)
os.makedirs(WARM_DIR, exist_ok=True)
os.makedirs(SEARCH_DIR, exist_ok=True)

_device_lock = threading.Lock()
_device = None
_cache = {}
_cache_lock = threading.Lock()
_toc_cache = {}
_prefetching = set()


# ---------------------------------------------------------------- 基础设施
def load_json(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path, obj):
    # 临时名带 pid+线程id，避免多线程并发写同一文件时共用同一个 .tmp 互相覆盖。
    tmp = "%s.tmp.%d.%d" % (path, os.getpid(), threading.get_ident())
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)
            f.flush()
        os.replace(tmp, path)
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


_save_locks = {}
_save_locks_guard = threading.Lock()


def _save_lock(path):
    with _save_locks_guard:
        return _save_locks.setdefault(path, threading.Lock())


def update_json(path, default, mutate):
    """锁内 load -> mutate -> save，避免多线程并发读改写丢数据（meta/recent/books）。"""
    lock = _save_lock(path)
    with lock:
        obj = load_json(path, default)
        if obj is None:
            obj = default
        if mutate(obj):
            save_json(path, obj)
        return obj


_LOG_MAX = 2 * 1024 * 1024   # tnd.log 超过 2MB 就轮转一份 .1，避免无限增长


def _log(msg):
    """追加到 tnd.log，超过上限轮转一份 .1。"""
    try:
        path = os.path.join(BASE_DIR, "tnd.log")
        try:
            if os.path.getsize(path) > _LOG_MAX:
                os.replace(path, path + ".1")
        except OSError:
            pass
        with open(path, "a", encoding="utf-8") as f:
            f.write("%s %s\n" % (time.strftime("%m-%d %H:%M:%S"), msg))
    except Exception:
        pass


def _register_batch(n):
    """注册 n 个全新设备号，返回 [{"dev":…, "cool":0, "uses":0}]。

    每注册一个新号都单独 try（一个失败不影响其它），凑不满 n 个也返回已有的。
    """
    out = []
    for _ in range(n):
        try:
            dev = T.new_device()
        except Exception as exc:
            _log("注册新设备号失败：%s" % exc)
            continue
        out.append({"dev": dev, "cool": 0, "uses": 0})
    return out


def _fresh_batch():
    """作废整池旧号、注册一批全新 3 个号填满池子，返回新号列表。

    用户怀疑旧设备号已被上游永久拉黑，所以每次「启动 / 3 个全被限」都换一整批
    全新号，绝不沿用旧号、也不把旧号放回池子冷却复用。
    """
    global _device
    with _device_lock:
        _pool[:] = _register_batch(_POOL_SIZE)
        _device = _pool[0]["dev"] if _pool else None
        _save_pool()
    if _pool:
        _log("注册新一批设备号：%d 个（%s）" % (
            len(_pool), ", ".join(str(e["dev"].get("deviceId")) for e in _pool)))
    return [e["dev"] for e in _pool]


def get_device():
    """取当前设备凭据；第一次调用时注册一批全新 3 个号（不复用旧号）。"""
    global _device
    with _device_lock:
        if _device:
            return _device
    _fresh_batch()
    with _device_lock:
        if _device:
            return _device
    # 全注册失败：退回到 device.json 旧号兜底（至少能拿到一个凭据）
    dev = load_json(DEVICE_FILE)
    if dev and dev.get("deviceId") and dev.get("secretKey"):
        with _device_lock:
            _device = dev
            _pool.append({"dev": dev, "cool": 0, "uses": 0})
        return dev
    return None


# 自动换设备号（多号池）：限额是按设备号算的——一个号连续约 100~150 次请求后返回
# 空体，换一个刚注册的号立刻满额可用，旧号冷却几十秒到几分钟后自己恢复。
# 所以不限次数、不用死等：一被限流就把这个号放回池子（暂停 TND_COOL 秒再轮到它），
# 立刻换成池子里另一个可用号继续下，下不动了再补注册新号。
DEVICE_FILE_POOL = os.path.join(DATA_DIR, "devices.json")
_ROTATE_MIN_INTERVAL = float(os.environ.get("TND_ROTATE_INTERVAL", "0"))
_POOL_SIZE = max(1, int(os.environ.get("TND_POOL_SIZE", "3")))
_COOL = float(os.environ.get("TND_COOL", "25"))
_last_rotate_ts = 0.0

# 内存里的号池：[{dev, cool, uses}]。首轮从 devices.json 恢复（本进程刚换过的号）。
_pool = []



def _load_pool():
    raw = load_json(DEVICE_FILE_POOL) or {}
    now = time.time()
    out = []
    for d in raw.get("devices") or []:
        if not (d.get("deviceId") and d.get("secretKey")):
            continue
        dev = {k: v for k, v in d.items() if k not in ("cool_until", "uses")}
        out.append({"dev": dev, "cool": float(d.get("cool_until") or 0),
                    "uses": int(d.get("uses") or 0)})
    return [e for e in out if e["cool"] <= now + 3600][:_POOL_SIZE]


def _save_pool():
    try:
        save_json(DEVICE_FILE_POOL, {"ts": time.time(), "devices": [
            dict(e["dev"], cool_until=round(e["cool"], 1), uses=e["uses"])
            for e in _pool]})
    except Exception:
        pass


def pool_size():
    with _device_lock:
        return max(1, len(_pool) or 1)


def rotate_device():
    """当前号被限流时换号：标坏当前号，切到池里下一个没坏的号；3 个全坏则整批换新。

    不把被限的号放回池子冷却复用（怀疑被永久拉黑），也不单个补注册——整批作废、
    一次注册 3 个全新号。返回新 deviceId，换不了返回 None。
    """
    global _device, _last_rotate_ts
    now = time.time()
    old_id = str((get_device() or {}).get("deviceId") or "?")
    with _device_lock:
        # 标坏当前号（不再复用）
        for e in _pool:
            if e["dev"].get("deviceId") == old_id:
                e["badkey"] = True
        pick = next((e for e in _pool
                     if e["dev"].get("deviceId") != old_id and not e.get("badkey")), None)
    if pick is not None:
        with _device_lock:
            _device = pick["dev"]
        _last_rotate_ts = now
        _log("换设备号：%s -> %s（池内 %d 个）" % (old_id, pick["dev"].get("deviceId"), len(_pool)))
        _save_pool()
        return pick["dev"].get("deviceId")
    # 3 个号都标坏了：整批作废，注册 3 个全新号
    devs = _fresh_batch()
    _last_rotate_ts = now
    if devs:
        return devs[0].get("deviceId")
    return None


# 换到新号也拿不到正文时，弄清楚到底是哪一类问题（状态页里写明）。
DIAG_CODES = ("limit", "device", "api", "network", "decrypt", "unknown")
DIAG_TEXT = {
    "limit": "被限流：自动换设备号继续",
    "device": "多个设备号都被限：自动注册新号继续",
    "api": "接口变化：已停手，需更新插件",
    "network": "网络问题：稍后自动重试",
    "decrypt": "解密失败：密钥或加密方式变了",
    "unknown": "其他错误",
}


def _set_diag(book_id, kind, msg):
    """把这次故障的结论写进状态（详情页/状态页都读它）。"""
    _save_warm(book_id, diag=kind, diag_msg=msg, diag_ts=time.time())


def _bad_key_hit(dev):
    """这个号以前拿不到过正文吗（是的话不能再把它当成「换个号就行」的证据）。"""
    with _device_lock:
        did = str((dev or {}).get("deviceId"))
        return did in _bad_keys or any(
            e["dev"].get("deviceId") == did and e.get("badkey") for e in _pool)


_bad_keys = set()   # 复核时拿不到正文的新号（不进池，只记着别再当证据用）


def _mark_bad_key(dev):
    """复核失败的新号：不进号池（会再加重全局限流），单独记下它的 deviceId。"""
    with _device_lock:
        _bad_keys.add(str(dev.get("deviceId")))


def _classify(book_id, item_id, exc, rotated=False):
    """根据这次请求的异常判定根因，返回 (kind, 一句话说明, 是否还能继续下)。

    规则：
      Throttled 且已换到池里别的号 -> 设备号额度问题：换号即可，继续下；
      Throttled 且 3 个号都坏、整批换了新号 -> 同样继续下；
      Throttled 且连注册新批都失败 -> 当网络问题，歇一会儿重试。
      ApiError(kind=api)      -> 接口变化（换号救不了），记下来并在状态里写明；
      ApiError(kind=net)      -> 网络问题，歇一会儿再试；
      DecodeError             -> 解密失败（密钥/加密方式变了）；
      其他                     -> 其他错误。
    """
    if isinstance(exc, T.Throttled):
        # 被限流：rotate_device 已标坏当前号、切到池里下一个可用号；3 个全坏时
        # 整批注册 3 个全新号。rotated=True 表示已经切到可用号（或新批），继续下。
        if rotated:
            _set_diag(book_id, "device",
                      "设备号额度已满，已换号继续（%d 个号在用）" % pool_size())
            return "device", "设备号额度已满，已换号继续", True
        # 换不了号（连注册新批都失败）：当网络/注册失败处理，歇一会儿再试
        _set_diag(book_id, "network", "换设备号失败，稍后重试")
        return "network", "换设备号失败，稍后重试", False
    if isinstance(exc, DecodeError):
        _set_diag(book_id, "decrypt", str(exc))
        return "decrypt", str(exc), False
    if isinstance(exc, T.ApiError) and exc.kind == "api":
        _set_diag(book_id, "api", "正文接口变化（%s）" % exc)
        return "api", "正文接口变化（%s）" % exc, False
    if isinstance(exc, (T.ApiError, OSError)):
        _set_diag(book_id, "network", "网络问题（%s）" % str(exc)[:60])
        return "network", "网络问题（%s）" % str(exc)[:60], False
    _set_diag(book_id, "unknown", "其他错误（%s）" % str(exc)[:60])
    return "unknown", "其他错误（%s）" % str(exc)[:60], False


_diag_streak = {"kind": "", "n": 0}      # 连续同类故障次数（达到阈值才停手）


def _pool_ok():
    """记一次成功（只做统计，要不要换号只看有没有被限流）。"""
    with _device_lock:
        e = next((e for e in _pool if e["dev"].get("deviceId")
                  == (_device or {}).get("deviceId")), None)
        if e is not None:
            e["uses"] += 1
            if e.get("badkey"):
                e["badkey"] = False      # 正常下到正文：密钥没问题，解除标记


def _toc_fetch(book_id):
    """目录接口：走 tndlib 的连接池（复用 TLS 连接）；tndlib 已不校验证书，
    Kindle 时钟可能偏差也不至于 TLS 失败。"""
    code, resp = T.http_request(TOC_URL % book_id,
                                headers={"User-Agent": "Mozilla/5.0"}, timeout=8)
    if code != 200:
        raise IOError("目录接口 HTTP %s" % code)
    return json.loads(resp.decode("utf-8", "replace"))


def get_toc(book_id, allow_net=True, refresh=False):
    """目录：内存 -> data/toc/<id>.json -> 联网（3 次重试）。成功后落盘，弱网也能复用。

    refresh=True 时强制联网重拉（追更后要看新章），但网络失败仍回退旧缓存，不让整页崩掉。
    """
    if not refresh:
        hit = _toc_cache.get(book_id)
        if hit:
            return hit
    path = os.path.join(TOC_DIR, "%s.json" % book_id)
    disk = load_json(path) or {}
    disk_ch = disk.get("chapters") or []
    if not refresh and disk_ch:
        _toc_put(book_id, disk_ch)
        return disk_ch
    if not allow_net:
        return disk_ch
    last = None
    for attempt in range(3):
        try:
            payload = _toc_fetch(book_id)
            data = payload.get("data") or {}
            chapters = []
            for vol in data.get("chapterListWithVolume") or []:
                for c in vol:
                    chapters.append({"id": str(c.get("itemId") or ""),
                                     "title": c.get("title") or ""})
            if chapters:
                _toc_put(book_id, chapters)
                save_json(path, {"ts": time.time(), "chapters": chapters})
                if refresh and disk_ch:
                    _log("toc refresh %s %d -> %d 章" % (book_id, len(disk_ch), len(chapters)))
                else:
                    _log("toc ok %s %d 章" % (book_id, len(chapters)))
                return chapters
            _log("toc empty %s keys=%s" % (book_id, list(data.keys())[:8]))
        except Exception as exc:
            last = exc
            _log("toc fail %s #%d %s" % (book_id, attempt + 1, exc))
        time.sleep(0.6 * (attempt + 1))
    if disk_ch:
        _log("toc fallback disk %s %d 章（网络失败）" % (book_id, len(disk_ch)))
        _toc_put(book_id, disk_ch)
        return disk_ch
    if last is not None:
        raise last
    raise ValueError("目录接口返回空数据（书号或接口风控）")


def chapter_key(book_id, idx):
    return "%s_%d" % (book_id, idx)


def read_chapter(book_id, idx):
    """读第 idx 章（0 起），带内存缓存 + 磁盘缓存。"""
    key = chapter_key(book_id, idx)
    with _cache_lock:
        if key in _cache:
            return _cache[key]
    disk = os.path.join(CACHE_DIR, key + ".json")
    cached = load_json(disk)
    if cached:
        with _cache_lock:
            _cache[key] = cached
        return cached

    chapters = get_toc(book_id)
    if idx < 0 or idx >= len(chapters):
        raise IndexError("章节越界")
    got = T.fetch_mget_raw([chapters[idx]["id"]], get_device())
    rec = got.get(str(chapters[idx]["id"]))
    if not rec:
        raise IOError("mget 没返回本章正文")
    raw = {
        "title": rec.get("title") or chapters[idx]["title"],
        "bookName": rec.get("bookName") or "",
        "author": rec.get("author") or "",
        "text": rec.get("text") or "",
    }
    return store_chapter(book_id, idx, raw, chapters)


class DecodeError(IOError):
    """正文拿到了但解不开：密钥不对、密文不是合法的 AES 块、解出来不是文本。

    这既不是限额也不是网络，换号重下同一章也没用（同一份密文），要当成
    「解密出问题」单独报出来。
    """


def _decode_text(raw):
    # 新 mget 接口已经在 tndlib 里解好（raw["text"] 是纯文本），直接用；
    # 否则走旧的 decrypt_content（兼容历史缓存/降级路径）。
    if raw.get("text") is not None:
        return raw["text"]
    key = raw.get("decrypt_key") or raw.get("secretKey") or get_device()["secretKey"]
    try:
        return T.clean_content(T.decrypt_content(raw["content"], key))
    except Exception as exc:
        raise DecodeError("解密失败：%s（密钥来源=%s）"
                          % (exc, "接口返回" if raw.get("encryptKey")
                             else "设备号 secretKey"))


def store_chapter(book_id, idx, raw, chapters=None):
    """把一条「已下未解」的章节解出来并落缓存。返回结果字典。

    和下载分开是有意的：下载线程只负责把请求尽快发完，解密/清洗这类 CPU 活
    由解码线程做，两段之间用队列连起来，网络就不会因为解密而空转。
    """
    chapters = chapters if chapters is not None else get_toc(book_id)
    item = chapters[idx]
    text = _decode_text(raw)
    key = chapter_key(book_id, idx)
    result = {
        "idx": idx, "itemId": item["id"], "title": raw["title"] or item["title"],
        "text": text, "total": len(chapters),
        "bookName": raw["bookName"], "author": raw["author"],
    }
    with _cache_lock:
        _cache[key] = result
        # 只留最近 400 章：整本下载时 1496 章的体积没必要一直压在内存里，
        # 真正要省的那趟磁盘读由 _body_cache 负责
        while len(_cache) > 400:
            _cache.pop(next(iter(_cache)), None)
    try:
        # 直接写目标文件，省掉「写 .tmp 再 rename」的两次 FAT32 元数据操作；
        # 断电写坏也只是这一章缓存失效，下次会重下，不影响正确性
        with open(os.path.join(CACHE_DIR, key + ".json"), "w",
                  encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False)
    except Exception:
        pass
    return result


def prefetch(book_id, idx):
    """后台预取，不阻塞请求。"""
    key = chapter_key(book_id, idx)
    with _cache_lock:
        if key in _cache or key in _prefetching:
            return
        _prefetching.add(key)

    def work():
        try:
            read_chapter(book_id, idx)
        except Exception:
            pass
        finally:
            with _cache_lock:
                _prefetching.discard(key)

    threading.Thread(target=work, daemon=True).start()


# ---------------------------------------------------------------- 页面
CSS = """
body{background:#fbfbf8;color:#111;font-family:serif;margin:0;padding:0 14px 90px 14px;}
h1{font-size:20px;line-height:1.5;margin:16px 0 6px 0;}
.meta{font-size:13px;color:#777;margin-bottom:14px;}
p{font-size:19px;line-height:1.85;margin:0 0 0.85em 0;text-indent:2em;}
.nav{position:fixed;left:0;right:0;bottom:0;background:#f2f2ec;border-top:1px solid #ccc;
     padding:8px 10px;font-size:16px;}
.nav a{display:inline-block;padding:10px 16px;margin-right:8px;background:#fff;
       border:1px solid #bbb;color:#111;text-decoration:none;}
.nav .r{float:right;margin-right:0;}
a{color:#1a4f8a;}
li{font-size:16px;line-height:2.0;}
input[type=text]{font-size:17px;padding:8px;width:70%;}
input[type=submit]{font-size:17px;padding:8px 14px;}
.tip{font-size:13px;color:#888;margin-top:8px;}
"""


def page(title, body, nav=""):
    return ("<!DOCTYPE html><html><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            "<title>%s</title><style>%s</style></head><body>%s%s</body></html>"
            % (html.escape(title), CSS, body, nav))


def nav_bar(book_id, idx, total):
    prev_link = ('<a href="/read?book=%s&i=%d">上一章</a>' % (book_id, idx - 1)) if idx > 0 else ""
    next_link = ('<a class="r" href="/read?book=%s&i=%d">下一章</a>' % (book_id, idx + 1)) if idx + 1 < total else ""
    toc = '<a href="/toc?book=%s&i=%d">目录</a>' % (book_id, idx)
    progress = '<span class="r" style="font-size:13px;color:#777;padding-top:12px;">%d/%d</span>' % (idx + 1, total)
    return '<div class="nav">%s%s%s%s</div>' % (prev_link, next_link, toc, progress)


def render_chapter(book_id, idx):
    ch = read_chapter(book_id, idx)
    paras = "".join("<p>%s</p>" % html.escape(line) for line in ch["text"].split("\n") if line.strip())
    body = ("<h1>%s</h1><div class=\"meta\">%s · %s</div>%s"
            % (html.escape(ch["title"]), html.escape(ch["bookName"] or ""),
               html.escape(ch["author"] or ""), paras))
    # 预取后两章，翻页时零等待
    prefetch(book_id, idx + 1)
    prefetch(book_id, idx + 2)
    remember(book_id, idx, ch["bookName"])
    return page(ch["title"], body, nav_bar(book_id, idx, ch["total"]))


def remember(book_id, idx, name):
    def _mut(recent):
        recent[book_id] = {"name": name or "", "idx": idx, "ts": int(time.time())}
        return True
    try:
        update_json(RECENT_FILE, {}, _mut)
    except Exception:
        pass


def render_toc(book_id, cur_idx, page_no):
    chapters = get_toc(book_id)
    per = 100
    start = page_no * per
    items = chapters[start:start + per]
    lis = []
    for n, c in enumerate(items):
        i = start + n
        mark = " ←" if i == cur_idx else ""
        lis.append('<li><a href="/read?book=%s&i=%d">%s</a>%s</li>'
                   % (book_id, i, html.escape(c["title"]), mark))
    nav = ""
    if start > 0:
        nav += '<a href="/toc?book=%s&i=%d&p=%d">上一页</a> ' % (book_id, cur_idx, page_no - 1)
    if start + per < len(chapters):
        nav += '<a href="/toc?book=%s&i=%d&p=%d">下一页</a>' % (book_id, cur_idx, page_no + 1)
    body = '<h1>目录</h1><div class="meta">共 %d 章</div><ul>%s</ul><div style="margin:20px 0">%s</div>' % (
        len(chapters), "".join(lis), nav)
    return page("目录", body)


def render_home():
    recent = load_json(RECENT_FILE, {}) or {}
    rows = []
    for bid, info in sorted(recent.items(), key=lambda kv: -kv[1].get("ts", 0))[:10]:
        rows.append('<li><a href="/read?book=%s&i=%d">%s</a> <span style="font-size:13px;color:#777;">第 %d 章</span></li>'
                    % (bid, info.get("idx", 0), html.escape(info.get("name") or bid), info.get("idx", 0) + 1))
    recent_html = "".join(rows) or '<li style="color:#888">暂无</li>'
    body = ('<h1>番茄阅读</h1>'
            '<form action="/open" method="get">'
            '<input type="text" name="q" placeholder="书号或 fanqienovel.com/page/xxx" value="">'
            '<input type="submit" value="打开"></form>'
            '<div class="tip">在书详情页地址里找 /page/ 后面那串数字</div>'
            '<div class="tip">KOReader 里的目录地址：<b>http://127.0.0.1:%d/opds</b></div>'
            '<h1 style="font-size:17px;margin-top:24px;">最近阅读</h1><ul>%s</ul>'
            % (PORT, recent_html))
    return page("番茄阅读", body)


# ---------------------------------------------------------------- OPDS
_meta_cache = {}
# 内存缓存上限：Kindle 只有 512MB（空闲常不到 50MB），meta/目录缓存不能无界增长。
# 目录一份上千章要几十~几百 KB，所以 toc 上限比 meta 低。
# 逐出策略是 FIFO（逐出最早插入的 key，next(iter()) 取插入序最老）；不是真 LRU，
# 因为对已存在 key 赋值不会改变插入顺序。够用即可，命中率略低于 LRU 但省内存。
META_CACHE_MAX = 256
TOC_CACHE_MAX = 64


def _meta_put(book_id, rec):
    _meta_cache[book_id] = rec
    while len(_meta_cache) > META_CACHE_MAX:
        _meta_cache.pop(next(iter(_meta_cache)), None)


def _toc_put(book_id, chapters):
    _toc_cache[book_id] = chapters
    while len(_toc_cache) > TOC_CACHE_MAX:
        _toc_cache.pop(next(iter(_toc_cache)), None)


def book_meta(book_id, allow_net=True):
    """书名/作者/总章数。内存 -> data/meta.json -> 联网取第 1 章，逐级回退。

    allow_net=False 时只用缓存，保证书架页秒开，绝不在网络差时转圈。
    """
    hit = _meta_cache.get(book_id)
    if hit:
        return hit
    all_meta = load_json(META_FILE, {}) or {}
    hit = all_meta.get(book_id) or {}
    if hit.get("total"):
        _meta_put(book_id, hit)
        return hit
    if not allow_net:
        return {"id": book_id, "name": hit.get("name") or "",
                "author": hit.get("author") or "", "total": hit.get("total") or 0}
    try:
        ch = read_chapter(book_id, 0)
        meta = {"id": book_id, "name": ch["bookName"] or book_id,
                "author": ch["author"] or "", "total": ch["total"]}
    except Exception:
        meta = {"id": book_id, "name": hit.get("name") or book_id,
                "author": hit.get("author") or "", "total": 0}
    _meta_put(book_id, meta)
    if meta["total"]:
        def _merge(all_meta):
            all_meta[book_id] = meta
            return True
        try:
            update_json(META_FILE, {}, _merge)
        except Exception:
            pass
    return meta


def book_list():
    ids = []
    cfg = load_json(BOOKS_FILE, {}) or {}
    for b in (cfg.get("books") or []):
        b = str(b)
        if b.isdigit() and b not in ids:
            ids.append(b)
    recent = load_json(RECENT_FILE, {}) or {}
    for b in sorted(recent, key=lambda k: -recent[k].get("ts", 0)):
        if b not in ids:
            ids.append(b)
    return ids


def add_book(book_id):
    """把书号写进书架（books.json）。已存在就当成功，可反复调用。"""
    book_id = str(book_id)
    if not book_id.isdigit():
        return False

    def _mut(cfg):
        books = [str(b) for b in (cfg.get("books") or []) if str(b).isdigit()]
        if book_id in books:
            return False   # 已存在，无需写盘
        books.append(book_id)
        cfg["books"] = books
        return True
    try:
        update_json(BOOKS_FILE, {}, _mut)
        _log("add book %s" % book_id)
    except Exception as exc:
        _log("add book fail %s %s" % (book_id, exc))
        return False
    return True


def remove_book(book_id):
    """彻底删除：书架登记、data 缓存、documents 里的 mobi、meta/recent 记录。"""
    book_id = str(book_id)
    m = book_meta(book_id, allow_net=False) or {}
    title = m.get("name") or ""

    changed = False
    def _mut_books(cfg):
        books = [str(b) for b in (cfg.get("books") or []) if str(b) != book_id]
        cfg["books"] = books
        return True
    try:
        update_json(BOOKS_FILE, {}, _mut_books)
        changed = True
    except Exception as exc:
        _log("remove book fail %s %s" % (book_id, exc))

    # recent 也会被书单读出来，一并清掉，否则删了又冒出来
    def _mut_recent(recent):
        if book_id in recent:
            recent.pop(book_id, None)
            return True
        return False
    try:
        update_json(RECENT_FILE, {}, _mut_recent)
    except Exception:
        pass

    # 先记下这本书的卷文件（warm 状态里），等下把 warm 文件删了就看不到了
    ws = warm_state(book_id)
    vol_files = [v.get("file") for v in (ws.get("snap_azw_vols") or []) if v.get("file")]
    old_title = ws.get("snap_azw_title") or ""

    # data 缓存：章节 / 目录 / 追更状态
    n = 0
    for d, pat in (
        (CACHE_DIR, "%s_*.json" % book_id),
        (TOC_DIR, "%s.json" % book_id),
        (WARM_DIR, "%s.json" % book_id),
    ):
        for p in glob.glob(os.path.join(d, pat)):
            try:
                os.remove(p)
                n += 1
            except OSError:
                pass

    # meta.json 里去掉这条
    def _mut_meta(all_meta):
        if book_id in all_meta:
            all_meta.pop(book_id, None)
            return True
        return False
    try:
        update_json(META_FILE, {}, _mut_meta)
    except Exception:
        pass

    # documents 里的分卷 MOBI（彻底删，释放书库空间）+ 旧版单本 MOBI
    for fn in vol_files:
        try:
            os.remove(os.path.join(DOC_DIR, fn))
            n += 1
        except OSError:
            pass
    if title or old_title:
        for t in {title, old_title}:
            if not t:
                continue
            for lp in legacy_mobi_paths(t):
                try:
                    os.remove(lp)
                    n += 1
                except OSError:
                    pass

    # 清内存里该书的痕迹，避免残留进程还拿着旧数据
    _meta_cache.pop(book_id, None)
    with _cache_lock:
        for k in [k for k in _cache if k.startswith(book_id + "_")]:
            _cache.pop(k, None)
    with _body_cache_lock:
        for k in [k for k in _body_cache if k[0] == book_id]:
            _body_cache.pop(k, None)
    with _warm_lock:
        _warming.discard(book_id)

    if changed:
        _log("remove book %s（书架剩 %d 本，清 %d 个文件）" % (book_id, len(books), n))
    return changed


# ---------------------------------------------------------------- 搜书
SEARCH_TTL = 1800  # 半小时内的同一关键词直接用缓存，翻来翻去不重复打接口

def _search_path(keyword, page):
    h = hashlib.md5(("%s|%d" % (keyword, page)).encode("utf-8")).hexdigest()[:16]
    return os.path.join(SEARCH_DIR, "%s.json" % h)


def search_books(keyword, page=0):
    """返回 (books, has_more)。books 每项：id/name/author/total/words/score/status/category/abstract。

    只用签名头（与正文同一套 argus/ladon），不需要登录，也不需要中文输入法——拼音照样命中。
    """
    keyword = (keyword or "").strip()
    if not keyword:
        return [], False
    path = _search_path(keyword, page)
    disk = load_json(path) or {}
    if isinstance(disk.get("books"), list) and time.time() - (disk.get("ts") or 0) < SEARCH_TTL:
        return disk["books"], bool(disk.get("more"))

    dev = get_device()
    query = "&".join(T.base_query(dev) + [
        "query=" + urllib.parse.quote(keyword),
        "query_type=0", "page_count=%d" % SEARCH_PER_PAGE,
        "page_index=%d" % page, "passback=%d" % (page * SEARCH_PER_PAGE),
        "filter=127",
    ])
    payload = T.request_json(SEARCH_URL, query, dev)

    books, seen = [], set()

    def _cells():
        """搜索结果的两种返回形态都兼容：
        旧版把书塞在 [{"book_data": [...]}] 里；2026-12 实测已经改成
        每本一条平铺在 data 里（book_id / book_name / author 直接在条目上）。"""
        for cell in (payload.get("data") or []):
            if not isinstance(cell, dict):
                continue
            inner = cell.get("book_data")
            if isinstance(inner, list):
                for bd in inner:
                    if isinstance(bd, dict):
                        yield bd
            elif cell.get("book_id") or cell.get("book_name"):
                yield cell

    for bd in _cells():
        bid = str(bd.get("book_id") or "")
        if not bid.isdigit() or bid in seen:
            continue
        seen.add(bid)
        names = re.sub(r"\s+", " ", bd.get("book_name") or "").strip()
        if not names:
            continue
        books.append({
            "id": bid,
            "name": names,
            "author": re.sub(r"\s+", " ", bd.get("author") or "").strip(),
            "total": int(bd.get("serial_count") or bd.get("chapter_count") or 0),
            "words": int(bd.get("word_number") or 0),
            "score": str(bd.get("score") or "").strip(),
            # creation_status（番茄 API 语义，官方逆向文档）："0"=完结、"1"=连载、"4"=断更，
            # 其余/缺失=未知。之前写成 == "1" 判完结正好反了（完结显示连载、连载显示完结）。
            # done 存三态字符串：done=完结 / serial=连载 / paused=断更；未知保守当连载。
            "done": {"0": "done", "4": "paused"}.get(
                str(bd.get("creation_status") or ""), "serial"),
            "category": re.sub(r"\s+", " ", bd.get("category") or "").strip(),
            "abstract": re.sub(r"\s+", " ", bd.get("abstract") or "").strip()[:150],
        })
    more = bool(payload.get("has_more"))
    _log("search %r page=%d -> %d 条 more=%s" % (keyword, page, len(books), more))

    # 顺手把搜索到的完整信息记进 meta.json：详情页点开时断网也能看到简介，
    # 不再只留书名作者章数三个字段（旧版详情页因此只剩「下载」按钮，像没内容）。
    if books:
        def _merge(all_meta):
            for b in books:
                if b["total"]:
                    old = all_meta.get(b["id"]) or {}
                    rec = {"id": b["id"], "name": b["name"],
                           "author": b["author"], "total": b["total"]}
                    for k in ("words", "score", "done", "category", "abstract"):
                        if b.get(k):
                            rec[k] = b[k]
                    # 已经下过的书，目录章数以本地为准，别被搜索页的旧数字盖掉
                    if old.get("total") and old.get("name") == b["name"]:
                        rec["total"] = old["total"]
                    all_meta[b["id"]] = rec
                    _meta_put(b["id"], rec)
            return True
        try:
            update_json(META_FILE, {}, _merge)
        except Exception:
            pass
    try:
        save_json(path, {"ts": time.time(), "q": keyword, "more": more, "books": books})
    except Exception:
        pass
    return books, more


# ---------------------------------------------------------------- 整本预热 + 整本 MOBI
_warm_lock = threading.Lock()
_warming = set()
# 全局下载队列：单本「下载/更新」和「一键更新全部」都进同一个队列，由一个后台线程
# 串行执行。同一时刻只有一本书在下载，避免多书并发把番茄服务端的全局令牌桶挤爆
# （服务端按设备/账号维度限流，多书并发会被整段拒绝、惩罚加倍延长）。
_update_queue = queue.Queue()
_update_loop_started = False
_update_loop_lock = threading.Lock()
# 本次刚下到的章节 xhtml，直接留在内存里交给打包步骤。
# 以前是「先写 xhtml 文件 -> 打包时再逐个读回来」，1496 章在 Kindle 的 FAT32 上
# 光这一来一回就够几十秒；现在省掉写盘，也省掉读回。
_body_cache = {}
_body_cache_lock = threading.Lock()

_BAD_CHARS = {ord(c): "_" for c in '/\\:*?"<>|\r\n\t：？！＊＜＞｜／＼'}


def safe_name(name):
    s = (name or "book").translate(_BAD_CHARS).strip()
    return (s[:60] or "book")


def _short_author(author):
    """作者字段偶会带一长串主播名单，列表里截断到 12 字，避免把行挤爆。"""
    s = (author or "").strip()
    return s if len(s) <= 12 else s[:12] + "…"


# ---- 分卷（MOBI，Kindle 原生阅读器直接读）----------------------------------
# 主卷：每卷 500 章（第 1 卷 1~500，第 2 卷 501~1000 …，最后一卷可为不足 500 的尾卷）。
# 更新卷：主卷发布之后新出的章，单独进「更新卷」，每卷最多 50 章，放满就开新卷。
VOL_SIZE = 500
UPD_VOL_SIZE = 50
VOL_EXT = ".mobi"


_CN_DIGITS = "零一二三四五六七八九"


def cn_num(n):
    """卷号转中文数字：1 -> 一，10 -> 十，12 -> 十二，21 -> 二十一；>=100 用阿拉伯数字。"""
    if n < 10:
        return _CN_DIGITS[n]
    if n < 100:
        t, o = divmod(n, 10)
        return ("" if t == 1 else _CN_DIGITS[t]) + "十" + (_CN_DIGITS[o] if o else "")
    return str(n)


def vol_display_name(book_title, kind, idx):
    """一卷的显示名（也是 mobi 里的书名）：十日终焉(卷一) / 十日终焉(更新卷一)。"""
    if kind == "update":
        return "%s(更新卷%s)" % (book_title, cn_num(idx))
    return "%s(卷%s)" % (book_title, cn_num(idx))


def vol_file_name(book_title, kind, idx):
    """一卷的文件名（在 documents 下）：十日终焉(卷一).mobi / 十日终焉(更新卷一).mobi。"""
    return safe_name(vol_display_name(book_title, kind, idx)) + VOL_EXT


def legacy_mobi_paths(book_title):
    """旧版写过的单本 MOBI（迁移时清理）。"""
    base = safe_name(book_title)
    return [os.path.join(DOC_DIR, "%s（连载）.mobi" % base)]


def _rm_stale(path):
    """删除书名变更后残留的旧文件（书名变 -> 新文件名 -> 旧文件留在 documents）。"""
    try:
        if path and os.path.exists(path):
            os.remove(path)
            _log("清理旧书名残留：%s" % os.path.basename(path))
    except OSError:
        pass


def warm_state(book_id):
    return load_json(os.path.join(WARM_DIR, "%s.json" % book_id), {}) or {}


# 这几类诊断「粘」在状态上，等下一次下载顺利才清掉：别的写状态调用
# （进度、打包、排队…）都不会把它们冲掉，状态页始终能看到问题是什么。
_DIAG_STICKY = ("diag", "diag_msg", "diag_ts")
_PROGRESS_STATES = ("queued", "checking", "running", "packing", "done")


def _save_warm(book_id, **kw):
    with _warm_lock:
        st = load_json(os.path.join(WARM_DIR, "%s.json" % book_id), {}) or {}
        if kw.get("state") in _PROGRESS_STATES and not any(k in kw for k in _DIAG_STICKY):
            for k in _DIAG_STICKY:
                st.pop(k, None)
        st.update(kw)
        st["ts"] = time.time()
        try:
            save_json(os.path.join(WARM_DIR, "%s.json" % book_id), st)
        except Exception:
            pass
        return st


_cached_seen = set()   # 已确认落盘的 (book_id, i)，只放命中项，跳过重复的 stat
_CACHED_SEEN_MAX = 40000


def _cached(book_id, i):
    if (book_id, i) in _cached_seen:
        return True
    hit = os.path.exists(os.path.join(CACHE_DIR, chapter_key(book_id, i) + ".json"))
    if hit:
        if len(_cached_seen) > _CACHED_SEEN_MAX:
            _cached_seen.clear()
        _cached_seen.add((book_id, i))
    return hit


def update_book(book_id, workers=None):
    """把书加入全局下载队列，按入队顺序串行更新。幂等（已在队列/下载中则跳过）。

    只拉本地缺的章（幂等），同一时刻全局只有一本书在下载，避免挤爆服务端。
    """
    book_id = str(book_id)
    with _warm_lock:
        if book_id in _warming:
            return False
        _warming.add(book_id)
    # 先落「排队中」状态，进度页能看到它还没开始、在等前面的书（放锁外，_save_warm 内部会加锁）
    _save_warm(book_id, state="queued",
               msg="已加入下载队列，等前面的书下完自动开始")
    _start_update_loop()
    _update_queue.put((book_id, int(workers or FETCH_WORKERS)))
    return True


def _start_update_loop():
    """确保全局下载调度线程已启动（只启动一次）。"""
    global _update_loop_started
    with _update_loop_lock:
        if _update_loop_started:
            return
        _update_loop_started = True
    threading.Thread(target=_update_loop, daemon=True).start()


def _update_loop():
    """全局唯一的下载调度线程：按入队顺序串行执行每本书的更新。"""
    while True:
        book_id, workers = _update_queue.get()
        try:
            _update_worker(book_id, workers)
        except Exception as exc:
            # _update_worker 内部已有完整 try/except/finally，正常不会冒泡到这里；
            # 万一未来结构变化导致异常冒出，记一条日志别静默吞掉。
            _log("update loop error %s %s" % (book_id, exc))
        finally:
            _update_queue.task_done()


def _update_worker(book_id, workers):
    try:
        _save_warm(book_id, state="checking")
        t0 = time.time()
        chapters = get_toc(book_id, refresh=True)
        total = len(chapters)
        if not total:
            _save_warm(book_id, state="error", msg="目录为空，检查 Wi-Fi 或书号")
            return
        # 断点续下前先把已缓存章节的 secretKey 认领到对应的设备号上：换号后旧章节
        # 只能靠旧号解，重下最好也回到那个号（它多半已经冷却完了）。
        try:
            ck_path = os.path.join(DATA_DIR, "chapkeys.json")
            ck = load_json(ck_path) or {}
            claimed = 0
            leg = (get_device() or {}).get("deviceId")   # 原来缓存都是这个号下的
            with _device_lock:
                for p in glob.glob(os.path.join(CACHE_DIR, "%s_*.json" % book_id)):
                    base = os.path.basename(p)
                    if base.startswith(book_id + "_") and base not in ck:
                        ck[base] = leg
                        claimed += 1
            if claimed:
                # 只缺这本的章：把可能是旧进程写的号认领一遍即可，不必每本都扫
                save_json(ck_path, ck)
                _log("认领旧缓存密钥归属 %d 章（%s）" % (claimed, book_id))
        except Exception:
            pass
        todo = [i for i in range(total) if not _cached(book_id, i)]
        have = total - len(todo)
        # 新 mget 接口一次请求可带多个 item_ids（实测 20~50 章/请求、33~51 章/s 零限流）。
        # 一次请求带 BATCH 章，减少请求数（风控按请求计）。旧 batch_full 接口已下线。
        BATCH = max(1, min(int(os.environ.get("TND_BATCH", "30")), 100))
        UNIT = "章" if BATCH == 1 else "包"
        _save_warm(book_id, state="running", total=total, done=have,
                   newly=len(todo), started=t0, rate=0)
        _log("update %s total=%d 本地已有=%d 需拉=%d 每请求=%d 章（mget 批量）"
             % (book_id, total, have, len(todo), BATCH))
        okc = [have]
        lock = threading.Lock()
        stop_ev = threading.Event()
        # 匀速起步、顺利则慢慢加速、一被限流就换号并歇一会儿（见 _reject）。
        st = warm_state(book_id)
        # 速率口径统一用「章/秒」：一次请求带 BATCH 章时，请求间隔 = BATCH / rate 秒。
        # 实测新 mget 接口：单号 20 章/请求 拉到 1496 章 33 章/s 零限流；50 章/请求
        # 51 章/s 零限流；3 设备并发 82 章/s 也零限流。这里上限取 30 章/s 留裕量。
        SINGLE = BATCH <= 1
        PER_REQ = 1 if SINGLE else BATCH
        RATE_MIN = float(os.environ.get("TND_RATE_MIN", "1.0"))
        RATE_MAX = float(os.environ.get("TND_RATE_MAX", "30"))
        rate0 = max(RATE_MIN, min(float(os.environ.get("TND_RATE", "0")) or float(
            st.get("rate_hint") or 8.0), RATE_MAX))
        pace = {"next": 0.0, "rate": max(RATE_MIN, min(rate0, RATE_MAX)),
                "ok_run": 0, "pause": 0.0, "pauses": 0,
                "mark": 0, "dead": 0, "rotated": 0,
                "ok_since_diag": 0, "last_acc": time.time()}
        reqs = [0]

        def _slot():
            """匀速发牌：相邻两个请求至少间隔 PER_REQ/rate 秒（rate 是 章/秒）。"""
            with lock:
                reqs[0] += 1
                now = time.time()
                if now < pace["pause"]:
                    wait = pace["pause"] - now
                else:
                    t = max(now, pace["next"])
                    pace["next"] = t + float(PER_REQ) / pace["rate"]
                    wait = t - now
            if wait > 0:
                time.sleep(min(wait, 60.0))
            return not stop_ev.is_set()

        def _ok(nch=1):
            with lock:
                pace["ok_run"] += nch
                pace["ok_since_diag"] += nch
                if pace["ok_since_diag"] >= 20 and warm_state(book_id).get("diag"):
                    # 顺利下了 20 章：之前的故障已经过去，清掉诊断
                    _save_warm(book_id, state="running", diag="", diag_msg="")
                    _diag_streak.update({"kind": "", "n": 0})
                    _log("连续顺利，清除故障诊断（%s）" % book_id)
                # 连续顺利 5 秒就试探性加速 25%
                now = time.time()
                if now - pace["last_acc"] >= 5.0 and pace["ok_run"] >= 1:
                    pace["rate"] = min(pace["rate"] * 1.25, RATE_MAX)
                    pace["ok_run"] = 0
                    pace["pauses"] = 0
                    pace["last_acc"] = now

        def _reject(exc, item_id=None):
            """掉了正文：先弄清是哪一类问题，再决定怎么处理（结论也写进状态页）。

            限流       -> 立刻换设备号接着下（不等）；3 个号全被限则整批注册新号；
            设备号     -> 换号后能下：就是设备号额度问题，继续；
            接口变化   -> 换号救不了，不瞎撞：停下并在状态里写「需更新插件」，不再自动重试；
            网络问题   -> 歇几秒，回到当前号接着试；
            解密失败   -> 不动网络，记到状态里（密钥/加密方式变了）；
            其他       -> 原样记录，歇一会儿再试。
            """
            with lock:
                pace["ok_run"] = 0
                n = okc[0]
                pace["pause"] = 0.0          # 默认不等待
            # 被限流：先换号。池里有别的可用号就切过去；3 个全坏则整批注册新号。
            new_id = None
            if isinstance(exc, T.Throttled):
                try:
                    new_id = rotate_device()
                except Exception as re:
                    _log("换设备号失败：%s" % re)
            kind, detail, _ = _classify(book_id, item_id, exc, rotated=bool(new_id))
            with lock:
                rate = pace["rate"]
                if kind in ("api", "decrypt", "unknown"):
                    _diag_streak["n"] = _diag_streak["n"] + 1 if _diag_streak["kind"] == kind else 1
                    _diag_streak["kind"] = kind
                    pace["pause"] = time.time() + 30.0   # 先停下，别对着坏接口狂发
                    over = _diag_streak["n"] >= 3
                elif kind == "network":
                    pace["dead"] += 1
                    pace["pause"] = time.time() + min(3.0 * (2 ** (pace["dead"] - 1)), 60.0)
                    over = pace["dead"] > 6
                else:                                    # limit / device：继续下，只是歇一下
                    _diag_streak.update({"kind": "", "n": 0})
                    pace["dead"] = 0
                    pace["pause"] = time.time() + 2.0
                    over = False
            if kind in ("api", "decrypt", "unknown"):
                _save_warm(book_id, state="error", diag=kind,
                           msg=DIAG_TEXT[kind] + "：" + detail)
                _log("故障判定[%s] %s" % (kind, detail))
                if over or kind in ("api", "decrypt"):
                    # 接口变化/解密失败：换号、重试都救不了，直接停手，等更新插件
                    stop_ev.set()
                    _save_warm(book_id, state="error", diag=kind,
                               block_until=time.time() + 3600,
                               msg=DIAG_TEXT[kind] + "，已停手，不会自动重试")
                    _log("判定为 %s，本轮收工，不再自动重试" % kind)
            elif kind == "network":
                _save_warm(book_id, state="cooling", diag=kind, rate_hint=rate, done=n,
                           msg="网络问题，%s 秒后自动重试" % int(pace["pause"] - time.time()))
                _log("故障判定[network] %s" % detail)
                if over:
                    stop_ev.set()
                    _save_warm(book_id, state="limited", diag=kind, done=n,
                               block_until=time.time() + 600,
                               msg="网络一直连不上，先停一会儿；稍后会自动接着下")
            else:
                _save_warm(book_id, state="running", diag=kind, rate_hint=rate, pause=0,
                           done=n, msg=detail)
                _log("故障判定[%s] %s（已就绪 %d/%d）" % (kind, detail, n, total))

        from queue import Queue
        # 队列不要太大：解码跟不上时让下载线程自然阻塞，别把密文堆满内存
        # 队列按「一次只看得到下载线程塞进去的这一条」来算：下载是串行的，
        # 解码也只跟在这一个下载线程后面跑，不会有另一路请求并发进来。
        _queue = Queue(maxsize=8)

        def decoder():
            """解码线程：解密 -> 清洗 -> 落盘 -> 备好 xhtml。"""
            while True:
                item = _queue.get()
                if item is None:
                    return
                i, raw = item
                try:
                    ch = store_chapter(book_id, i, raw, chapters)
                    body = mobilib.chapter_html(ch["title"] or chapters[i]["title"],
                                                ch["text"])
                    with _body_cache_lock:
                        if len(_body_cache) < 6000:
                            _body_cache[(book_id, i)] = body
                except DecodeError as exc:
                    # 正文拿到了但解不开：不是网络也不是限额，写进状态让人能看见
                    _log("decode fail %s #%d %s" % (book_id, i + 1, exc))
                    _set_diag(book_id, "decrypt",
                              "解密失败（第 %d 章）：密钥或加密方式变了" % (i + 1))
                    with lock:
                        pace["pause"] = max(pace["pause"], time.time() + 3.0)
                    continue
                except Exception as exc:
                    _log("decode fail %s #%d %s" % (book_id, i + 1, exc))
                    _set_diag(book_id, "unknown", "其他错误（第 %d 章）" % (i + 1))
                    continue
                with lock:
                    okc[0] += 1
                    n = okc[0]
                if n % 25 == 0:
                    spent = max(time.time() - t0, 0.001)
                    rate = max(n - have, 0) / spent      # 只算本次新下的，ETA 才准
                    _save_warm(book_id, state="running", done=n, rate=rate)
                    _log("update %s %d/%d %.1f 章/s" % (book_id, n, total, rate))

        def one_group(group):
            """下载线程：一次 mget 请求拉一批（最多 BATCH 章），拿到的塞进队列，缺的下轮补。

            新接口一次请求可带多个 item_ids（服务端按章处理，时间近似线性），
            缺章（部分没解出）不算故障：挑出来下一包接着要。
            """
            left = list(group)
            tries = 0
            while left and not stop_ev.is_set():
                tries += 1
                if tries > 6:                       # 同一包补太多次，交给下一轮
                    return 0
                if not _slot():
                    return 0
                try:
                    got = T.fetch_mget_raw([chapters[i]["id"] for i in left],
                                           get_device())
                except T.Throttled as exc:
                    _reject(exc)
                    continue
                except Exception as exc:
                    if tries >= 4:
                        _log("update fail %s #%d %s" % (book_id, left[0] + 1, exc))
                        return 0
                    time.sleep(0.4 * tries)
                    continue
                if not got:
                    _reject(T.Throttled("整包没有正文（额度用完或被风控）"))
                    continue
                _ok(len(got))
                for i in left[:]:
                    rec = got.get(str(chapters[i]["id"]))
                    if rec:
                        raw = {
                            "title": rec.get("title") or chapters[i]["title"],
                            "bookName": rec.get("bookName") or "",
                            "author": rec.get("author") or "",
                            "text": rec.get("text") or "",
                        }
                        _queue.put((i, raw))
                        left.remove(i)
                if left:
                    time.sleep(0.2)
            return 1

        def one(i):
            """单章模式（TND_BATCH=1 或批量接口下线时的主路）：
            一次请求一章，由 _slot() 匀速发牌，解码线程把 CPU 活接走。"""
            dev = get_device()
            try:
                got = T.fetch_mget_raw([chapters[i]["id"]], dev)
                rec = got.get(str(chapters[i]["id"]))
                if not rec:
                    raise T.Throttled("mget 没返回本章")
                raw = {
                    "title": rec.get("title") or chapters[i]["title"],
                    "bookName": rec.get("bookName") or "",
                    "author": rec.get("author") or "",
                    "text": rec.get("text") or "",
                }
            except Exception as exc:
                # 分类 + 处理都在 _reject 里：限流当场换号续下，其余按类型歇/停/写状态
                _reject(exc, (book_id, i))
                return 0
            _pool_ok()
            if i % 20 == 0:
                _save_warm(book_id, state="running")
            _ok()
            _queue.put((i, raw))
            return 1

        if todo:
            dec = threading.Thread(target=decoder, daemon=True)
            dec.start()
            # ---- 下载主循环：批量接口在线时「串行单包」，下线后「串行单章」----
            # 单章模式下 _slot() 按「请求/秒」发牌；批量模式下按「包/秒」。
            state = {"mode": "single" if SINGLE else "batch",
                     "gi": 0}          # 批量包的游标；切单章后不再使用
            inflight = {}              # 已交给解码队列、还没落盘的章（下轮不重复要）
            while not stop_ev.is_set():
                if state["mode"] == "single":
                    hit = 0
                    for i in todo:
                        if stop_ev.is_set() or not _slot():
                            break
                        # 已落盘 / 正在解码的章不再请求
                        if _cached(book_id, i) or inflight.get(i):
                            continue
                        if one(i):
                            inflight[i] = True
                            hit += 1
                    if hit == 0:
                        # 一整轮颗粒无收（限额/网络错误）：收工，交给外层走
                        # 「pending -> 自动续下」，不在这里死转
                        break
                    continue
                groups = [todo[i:i + BATCH] for i in range(0, len(todo), BATCH)]
                if state["gi"] >= len(groups):
                    break
                one_group(groups[state["gi"]])
                state["gi"] += 1
            _queue.put(None)
            # 最多等解码线程 180s；超时说明解码极慢（FAT32 写盘），正文其实已逐章落盘，
            # build_snapshot 会从磁盘缓存兜底，不丢数据，这里只记一条告警。
            dec.join(180)
            if dec.is_alive():
                _log("update %s 解码线程 180s 未结束，改用磁盘缓存打包" % book_id)
            spent = max(time.time() - t0, 0.001)
            _log("update fetch %s %d/%d 章 %.1fs（%.1f 章/s，请求 %d 次）"
                 % (book_id, okc[0], total, spent, okc[0] / spent, reqs[0]))
        _save_warm(book_id, state="packing", done=okc[0])
        tp = time.time()
        build_snapshot(book_id, upto=total)
        _log("update pack %s %d/%d 章 %.1fs" % (book_id, okc[0], total,
                                                time.time() - tp))
        if okc[0] < total:
            # 还没齐：已下的先装成书，剩下的等一会儿自动接着下，不用人守着
            st2 = warm_state(book_id)
            kind = st2.get("diag") or ""
            if kind in ("api", "decrypt"):
                # 接口变化 / 解密失败：再自动续下也只会撞同一面墙，写明并等插件更新
                _save_warm(book_id, state="error", done=okc[0], diag=kind,
                           msg="%s：已停手，不会自动重试" % DIAG_TEXT[kind])
                _log("update blocked %s kind=%s" % (book_id, kind))
                return
            left = total - okc[0]
            wait = max(20.0, float(st2.get("block_until") or 0) - time.time(),
                       float(pace.get("pause") or 0) - time.time())
            rounds = int(st2.get("auto_rounds") or 0)
            # 关键：这里必须把 state 从「packing」切走。之前漏了，导致书没下完时
            # state 一直卡在 packing，详情页按钮永远「更新中...」、进度页永远显示
            # 「章节齐了，正在写入书库」，而实际上书早已打包完、只剩自动续下。
            _save_warm(book_id, state="pending", done=okc[0],
                       msg="已下 %d/%d 章，剩 %d 章，%d 分 %d 秒后自动接着下"
                                   % (okc[0], total, left,
                                      int(wait) // 60, int(wait) % 60))
            _log("update pending %s 本地=%d/%d 剩 %d 章，%.0fs 后自动续（第 %d 轮）"
                 % (book_id, okc[0], total, left, wait, rounds + 1))
            cap = int(os.environ.get("TND_AUTO_ROUNDS", "24"))
            if rounds < cap and os.environ.get("TND_AUTO", "1") != "0":
                _save_warm(book_id, auto_rounds=rounds + 1)
                threading.Timer(wait, lambda: update_book(book_id, workers)).start()
            else:
                # 自动续下次数用尽：状态切回 idle，详情页按钮变「更新」，等用户手动继续
                _save_warm(book_id, state="idle", done=okc[0],
                           msg="自动续下次数用尽，点「更新」继续下剩下的")
                _log("自动续下次数用尽（%d 轮），需要手动点一次「更新」" % rounds)
        else:
            # 全部齐了：把限速相关的状态清干净，下次追更重新从满额开始试
            _save_warm(book_id, state="done", done=okc[0], auto_rounds=0,
                       backoff=0, block_until=0,
                       rate_hint=pace["rate"], pause=0)
            _log("update done %s 本地=%d/%d 共 %.1fs"
                 % (book_id, okc[0], total, time.time() - t0))
    except Exception as exc:
        _save_warm(book_id, state="error", msg=str(exc))
        _log("update error %s %s" % (book_id, exc))
    finally:
        with _body_cache_lock:
            for k in [k for k in _body_cache if k[0] == book_id]:
                _body_cache.pop(k, None)
        with _warm_lock:
            _warming.discard(book_id)


def _titles_sig(titles):
    """章节标题序列的指纹。作者改卷名、插卷、重排时指纹变，追加就失效。"""
    return hashlib.md5("\n".join(titles).encode("utf-8")).hexdigest()[:16]


def _cached_chapter(book_id, i):
    """只读缓存，绝不联网。打包阶段用这个。"""
    key = chapter_key(book_id, i)
    with _cache_lock:
        if key in _cache:
            return _cache[key]
    return load_json(os.path.join(CACHE_DIR, key + ".json"))


def _vol_chapter(book_id, i, title):
    """第 i 章的正文 HTML + 是否缺章。

    只读缓存，绝不联网。下载时已在内存预生成（_body_cache）就直接复用；否则从
    章节缓存现生成。章节缓存没有（服务端限额留下的占位）时返回占位文字并标缺章，
    由 _publish_volumes 记进 warm 状态，下一轮补到后重写该卷换回正文。
    """
    with _body_cache_lock:
        body = _body_cache.get((book_id, i))
    if body:
        return body, False
    ch = _cached_chapter(book_id, i)
    if ch is None:
        return mobilib.chapter_html(
            title, "（本章暂时没取到，稍后点书页上的「检查更新」会重试）"), True
    return mobilib.chapter_html(ch.get("title") or title, ch.get("text") or ""), False


def _plan_volumes(titles, upto, st, name):
    """算分卷方案，返回 (vols, main_hi)。

    vols: [{"kind": "main"|"update", "idx": N, "lo": a, "hi": b, "file": 文件名}]（lo 含、hi 不含）
    规则：
      · 主卷：第一次落盘时把当时的全部章按 500 一章切卷（最后一卷可不满 500）；
        之后主卷范围不再变化（main_hi 记在 warm 状态里）。
      · 更新卷：主卷之后就出的新章，每卷最多 50 章，放满开新卷。
    """
    old_vols = st.get("snap_azw_vols") or []
    if st.get("snap_azw_title") and st.get("snap_azw_title") != name:
        old_vols = []          # 书名变了：旧卷作废，重新按主卷切
    main_hi = int(st.get("snap_azw_main_hi") or 0)
    if not old_vols:
        # 第一次：全按主卷 500 章切
        main_hi = upto
    elif main_hi <= 0:
        # 老状态里没有 main_hi：从现有主卷末章推
        mains = [v for v in old_vols if v.get("kind") == "main"]
        main_hi = max([int(v.get("hi") or 0) for v in mains] or [0])
    if main_hi <= 0:
        main_hi = upto
    vols = []
    # 主卷
    n_main = (main_hi + VOL_SIZE - 1) // VOL_SIZE
    for k in range(n_main):
        lo = k * VOL_SIZE
        hi = min(lo + VOL_SIZE, main_hi)
        vols.append({"kind": "main", "idx": k + 1, "lo": lo, "hi": hi,
                     "file": vol_file_name(name, "main", k + 1)})
    # 更新卷（只覆盖 main_hi 之后的新章）
    if upto > main_hi:
        n_upd = (upto - main_hi + UPD_VOL_SIZE - 1) // UPD_VOL_SIZE
        for k in range(n_upd):
            lo = main_hi + k * UPD_VOL_SIZE
            hi = min(lo + UPD_VOL_SIZE, upto)
            vols.append({"kind": "update", "idx": k + 1, "lo": lo, "hi": hi,
                         "file": vol_file_name(name, "update", k + 1)})
    return vols, main_hi


def _publish_volumes(book_id, titles, upto, meta):
    """按分卷方案把 0..upto 章写成 documents 里的 MOBI（每卷一个文件）。

    正文取章节缓存（下载时已解密落盘），这一步不联网。
    只重写「变了」的卷：卷范围/章标题变了、或上一轮留过缺章占位。
    每卷的指纹（卷范围 + 标题指纹 + 缺章列表）记在 warm 状态的 snap_azw_vols 里。
    """
    if not os.path.isdir(DOC_DIR):
        return
    st = warm_state(book_id)
    name = meta["name"]
    old_title = st.get("snap_azw_title")
    old_vols = st.get("snap_azw_vols") or []
    # 书名变了：旧书名的卷文件都清掉，重新来
    if old_title and old_title != name and old_vols:
        for v in old_vols:
            _rm_stale(os.path.join(DOC_DIR, v.get("file") or ""))
    # 旧的单本 MOBI（迁移前留下的）：清掉，避免书库里有重复书
    for lp in legacy_mobi_paths(name):
        _rm_stale(lp)

    vols, main_hi = _plan_volumes(titles, upto, st, name)
    prev_by_file = {}
    for v in old_vols:
        prev_by_file[v.get("file")] = v

    new_state = []
    changed = False
    for v in vols:
        lo, hi = v["lo"], v["hi"]
        vsig = _titles_sig(titles[lo:hi])
        old = prev_by_file.get(v["file"])
        path = os.path.join(DOC_DIR, v["file"])
        old_sig = (old or {}).get("sig")
        old_missing = (old or {}).get("missing") or []
        # 现在缺哪些章（缓存里没有的）：跟上一轮记的缺章不同就要重写这一卷
        # （上一轮补上了 / 这轮又缺了 / 缺的章变了 都算）
        cur_missing = [i for i in range(lo, hi) if not _cached(book_id, i)]
        need = (old is None or old_sig != vsig or old.get("lo") != lo or old.get("hi") != hi
                or old_missing != cur_missing or not os.path.exists(path)
                or os.path.getsize(path) <= 1024)
        if not need:
            new_state.append(dict(v, sig=vsig, missing=old_missing))
            continue
        changed = True
        started = time.time()
        missing = []

        def gen(lo=lo, hi=hi, missing=missing):
            for i in range(lo, hi):
                body, miss = _vol_chapter(book_id, i, titles[i])
                if miss:
                    missing.append(i)
                yield {"title": titles[i], "html": body}

        try:
            n, size = mobilib.build_mobi_file(
                path, book_id, vol_display_name(name, v["kind"], v["idx"]),
                meta.get("author") or "", gen())
        except Exception as exc:
            _log("mobi fail %s %s (%s)" % (book_id, v["file"], exc))
            # 保留旧状态条目，下次再试
            if old is not None:
                new_state.append(old)
            continue
        new_state.append(dict(v, sig=vsig, missing=missing))
        _log("mobi %s %s [%d-%d] %d 章 %.1f MB %.2fs%s"
             % (book_id, v["file"], lo + 1, hi, n, size / 1048576.0,
                time.time() - started,
                (" 缺章 %d" % len(missing)) if missing else ""))

    # 清理已不在新方案里的旧卷文件（比如书名变化、卷数减少）
    for fn, v in prev_by_file.items():
        if v.get("file") not in {x["file"] for x in vols} and fn:
            _rm_stale(os.path.join(DOC_DIR, fn))

    all_missing = []
    for v in new_state:
        all_missing.extend(v.get("missing") or [])
    _save_warm(book_id, snap_azw=upto, snap_azw_title=name,
               snap_azw_vols=new_state, snap_azw_main_hi=main_hi,
               snap_azw_gaps=len(all_missing), snap_missing=sorted(all_missing),
               snap_mobi=upto)   # 兼容旧字段（状态页/详情页按钮读它判断是否已下载）
    if changed:
        _log("mobi done %s %d 章 共 %d 卷" % (book_id, upto, len(new_state)))


def build_snapshot(book_id, upto=None):
    """落地：documents 里的分卷 MOBI（Kindle 原生阅读器直接读）。"""
    chapters = get_toc(book_id)
    total = len(chapters)
    if not total:
        raise ValueError("目录为空")
    upto = total if not upto else max(1, min(int(upto), total))
    try:
        meta = book_meta(book_id)
        titles = [(c["title"] or ("第 %d 章" % (i + 1)))
                  for i, c in enumerate(chapters[:upto])]
        _publish_volumes(book_id, titles, upto, meta)
    except Exception as exc:
        _log("mobi step fail %s %s" % (book_id, exc))
    return upto, total


def _atom(title, self_href, entries, subtitle="", search_href=""):
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    # 声明了 search 链接，KOReader 的目录菜单里才会出现「搜索」，点它弹软键盘
    search_link = ('<link rel="search" href="%s" type="application/atom+xml"/>'
                   % html.escape(search_href, quote=False)) if search_href else ""
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<feed xmlns="http://www.w3.org/2005/Atom" '
            'xmlns:opds="http://opds-spec.org/2010/catalog">'
            '<id>urn:tnd:%s</id><title>%s</title>'
            '<updated>%s</updated>%s%s'
            '<link rel="self" href="%s" '
            'type="application/atom+xml;profile=opds-catalog;kind=navigation"/>'
            '<link rel="start" href="%s/opds" '
            'type="application/atom+xml;profile=opds-catalog;kind=navigation"/>'
            '%s</feed>'
            % (title, html.escape(title), now,
               ('<subtitle>%s</subtitle>' % html.escape(subtitle)) if subtitle else "",
               search_link, self_href, self_href.rsplit("/opds", 1)[0], "".join(entries)))


def opds_root_error(base, err):
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    return _atom("番茄阅读 · 出错", base + "/opds",
                 ['<entry><title>目录生成失败</title><id>urn:tnd:err</id>'
                  '<updated>%s</updated><content type="text">%s</content>'
                  '<link rel="subsection" href="%s/opds" '
                  'type="application/atom+xml;profile=opds-catalog;kind=navigation"/></entry>'
                  % (now, html.escape(str(err)), base)])


def opds_search(base, keyword, page=0):
    """搜索结果。每条点一下 = 打开书页，书页里点「收藏」才进书架。"""
    keyword = (keyword or "").strip()
    tpl = base + "/opds/search?q={searchTerms}"
    self_href = "%s/opds/search?q=%s%s" % (base, urllib.parse.quote(keyword),
                                          ("&p=%d" % page) if page else "")
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    if not keyword:
        return _atom("搜索书架", self_href,
                     ['<entry><title>输入书名或作者</title><id>urn:tnd:noq</id>'
                      '<updated>%s</updated><content type="text">'
                      '拼音也认：shiri 就能搜到「十日终焉」</content>'
                      '<link rel="subsection" href="%s/opds" '
                      'type="application/atom+xml;profile=opds-catalog;kind=navigation"/></entry>'
                      % (now, base)],
                     "点目录菜单里的搜索，输入关键词", tpl)
    try:
        books, more = search_books(keyword, page)
    except Exception as exc:
        _log("opds/search 失败 %r: %s" % (keyword, exc))
        return _atom("搜索：%s" % keyword, self_href,
                     ['<entry><title>搜索失败</title><id>urn:tnd:serr</id>'
                      '<updated>%s</updated><content type="text">%s'
                      '（先确认 Wi-Fi 已连接，再点菜单里的搜索重试）</content>'
                      '<link rel="subsection" href="%s/opds" '
                      'type="application/atom+xml;profile=opds-catalog;kind=navigation"/></entry>'
                      % (now, html.escape(str(exc)), base)],
                     "搜索没成功", tpl)
    entries = []
    for b in books:
        # 搜索列表只显示书名（作者/章节数/连载状态点进去在二级页看）。
        entries.append(
            '<entry><title>%s</title><id>urn:tnd:s:%s</id><updated>%s</updated>'
            '<link rel="subsection" href="%s/opds/book?book=%s" '
            'type="application/atom+xml;profile=opds-catalog;kind=navigation"/></entry>'
            % (html.escape(b["name"]), b["id"], now, base, b["id"]))
    if not entries:
        entries.append('<entry><title>无结果</title><id>urn:tnd:none</id>'
                       '<updated>%s</updated><content type="text">换个关键词试试：'
                       '少打几个字、只打书名前半段，或直接打拼音</content>'
                       '<link rel="subsection" href="%s/opds" '
                       'type="application/atom+xml;profile=opds-catalog;kind=navigation"/></entry>'
                       % (now, base))
    if more:
        entries.append(
            '<entry><title>下一页（第 %d 页）</title><id>urn:tnd:sp:%d</id>'
            '<updated>%s</updated><content type="text">还有更多结果</content>'
            '<link rel="subsection" href="%s/opds/search?q=%s&amp;p=%d" '
            'type="application/atom+xml;profile=opds-catalog;kind=navigation"/></entry>'
            % (page + 2, page + 1, now, base, urllib.parse.quote(keyword), page + 1))
    return _atom("搜索：%s" % keyword, self_href, entries,
                 "点书名加入书架并打开；✓ 表示已在书架", tpl)


def opds_root(base):
    entries = []
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    shelf = book_list()
    if shelf:
        # 顶部放一个「一键更新」，点一下就后台逐本核对并补齐所有书。
        entries.append(
            '<entry><title>⟳ 一键更新</title>'
            '<id>urn:tnd:updateall</id><updated>%s</updated>'
            '<content type="text">逐本核对目录、只补新章，可退回继续看书，不影响后台</content>'
            '<link rel="subsection" href="%s/update_all" '
            'type="application/atom+xml;profile=opds-catalog;kind=navigation"/></entry>'
            % (now, base))
    for bid in shelf:
        # 书架页只读缓存，没缓存就显示占位名，绝不联网阻塞；列表只显示书名。
        m = book_meta(bid, allow_net=False)
        name = m["name"] or ("书 %s（点进去加载书名）" % bid)
        entries.append(
            '<entry><title>%s</title><id>urn:tnd:book:%s</id><updated>%s</updated>'
            '<link rel="subsection" href="%s/opds/book?book=%s" '
            'type="application/atom+xml;profile=opds-catalog;kind=navigation"/>'
            '</entry>'
            % (html.escape(name), bid, now, base, bid))
    if not entries:
        entries.append('<entry><title>（书架空着）</title><id>urn:tnd:empty</id>'
                       '<updated>%s</updated>'
                       '<content type="text">点左上角菜单里的「搜索」，输入书名或拼音找书'
                       '</content>'
                       '<link rel="subsection" href="%s/opds/search?q={searchTerms}" '
                       'type="application/atom+xml;profile=opds-catalog;kind=navigation"/></entry>'
                       % (now, base))
    return _atom("番茄阅读 · 书架", base + "/opds", entries,
                 "点书名下载/更新；左上角菜单可搜书添加",
                 base + "/opds/search?q={searchTerms}")


_backfill_done = set()   # 已扫描过搜索缓存的 book_id，避免每次打开详情页都全量扫一遍


def _fill_meta_from_search(book_id, meta):
    """老版本搜索时 meta 只存了书名作者章数，简介等还在 search 缓存里。

    每个书号只全量扫一次搜索缓存回填；之后的新搜索信息由 search_books 直接写 meta.json，
    这里不必再扫。
    """
    if all(meta.get(k) for k in ("abstract", "words", "score", "category")):
        return meta
    if book_id in _backfill_done:
        return meta
    _backfill_done.add(book_id)
    for fn in os.listdir(SEARCH_DIR):
        if not fn.endswith(".json"):
            continue
        try:
            d = load_json(os.path.join(SEARCH_DIR, fn)) or {}
        except Exception:
            continue
        for b in (d.get("books") or []):
            if str(b.get("id")) != str(book_id):
                continue
            for k in ("words", "score", "done", "category", "abstract"):
                if b.get(k) and not meta.get(k):
                    meta[k] = b[k]
            if meta.get("abstract"):
                final = meta
                def _merge(all_meta):
                    all_meta[str(book_id)] = final
                    return True
                try:
                    update_json(META_FILE, {}, _merge)
                    _meta_put(str(book_id), final)
                except Exception:
                    pass
                return meta
    return meta


def opds_book(base, book_id):
    try:
        m = book_meta(book_id)
        chapters = get_toc(book_id)
    except Exception as exc:
        _log("opds/book 失败 %s: %s" % (book_id, exc))
        return opds_root_error(base, "拉目录失败：%s（先确认 Wi-Fi 已连接）" % exc)
    m = _fill_meta_from_search(book_id, m)
    total = len(chapters) or m["total"]
    if not total:
        return opds_root_error(base, "目录为空，检查 Wi-Fi 或书号是否正确")
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    entries = []

    # 书的基本信息行：只显示、不可点（不加 link）。书名已由本页顶部标题体现，这里不再
    # 重复；只把 作者+章节数+连载状态 拼成一条（KOReader 不渲染 content，只能放 title）。
    abits = []
    if m.get("author"):
        abits.append(_short_author(m["author"]))
    if total:
        # done 三态：done=完结 / serial=连载 / paused=断更；未知值保守显示「连载」
        st = {"done": "完结", "paused": "断更"}.get(m.get("done"), "连载")
        abits.append("%s · 共 %d 章" % (st, total))
    aline = " · ".join(abits)
    entries.append(
        '<entry><title>%s</title><id>urn:tnd:info:%s</id><updated>%s</updated>'
        '</entry>'
        % (html.escape(aline), book_id, now))

    if book_id not in set(book_list()):
        # 未收藏：只给「收藏」按钮，点一下才进书架，随后才出现下载/更新/删除
        entries.append(
            '<entry><title>收藏</title><id>urn:tnd:add:%s</id><updated>%s</updated>'
            '<content type="text">加入收藏后即可下载、更新</content>'
            '<link rel="subsection" href="%s/add?book=%s" '
            'type="application/atom+xml;profile=opds-catalog;kind=navigation"/></entry>'
            % (book_id, now, base, book_id))
    else:
        # 已收藏：查看状态 + 下载/更新（固定文案，按是否下过切换）+ 删除
        ws = warm_state(book_id)
        snap = int(ws.get("snap_mobi") or 0)
        # 「查看状态」始终在最上，点进 /warm 看下载进度、是否下载完成
        note = _status_note(ws)
        entries.append(
            '<entry><title>查看状态%s</title><id>urn:tnd:warm:%s</id><updated>%s</updated>'
            '<content type="text">查看本书下载进度、是否下载完成</content>'
            '<link rel="subsection" href="%s/warm?book=%s" '
            'type="application/atom+xml;profile=opds-catalog;kind=navigation"/></entry>'
            % (note, book_id, now, base, book_id))
        # 下载/更新：固定文案，点一下直接触发下载并回书架，不再显示「更新中/下载中」
        head = "更新" if snap else "下载"
        entries.append(
            '<entry><title>%s</title><id>urn:tnd:upd:%s</id><updated>%s</updated>'
            '<content type="text">只拉本地没有的章节；书库 documents 里生成分卷 .mobi'
            '（每卷 500 章，更新另开更新卷，Kindle 自带阅读器直接读），已下过的章节不会重下</content>'
            '<link rel="subsection" href="%s/update?book=%s" '
            'type="application/atom+xml;profile=opds-catalog;kind=navigation"/></entry>'
            % (head, book_id, now, base, book_id))
        entries.append(
            '<entry><title>删除</title><id>urn:tnd:del:%s</id><updated>%s</updated>'
            '<content type="text">删书架登记、分章缓存、documents 里的分卷 mobi，不可恢复</content>'
            '<link rel="subsection" href="%s/del?book=%s" '
            'type="application/atom+xml;profile=opds-catalog;kind=navigation"/></entry>'
            % (book_id, now, base, book_id))
    return _atom(m["name"], "%s/opds/book?book=%s" % (base, book_id),
                 entries, "共 %d 章" % total,
                 base + "/opds/search?q={searchTerms}")


def _status_note(ws):
    """详情页显示在「查看状态」后面的一小句：只写需要人知道的那几种。"""
    state = ws.get("state") or "idle"
    dk = ws.get("diag") or ""
    if state in ("running", "done", "queued", "checking", "packing", "idle"):
        return ""
    if dk in ("api", "decrypt"):
        return {"api": "（接口变化，需更新插件）",
                "decrypt": "（解密失败）"}[dk]
    if state == "error" or dk == "unknown":
        return "（出错，看状态）"
    if dk in ("limit", "device"):
        return "（限流，自动换号）"
    if dk == "network":
        return "（网络问题，自动重试）"
    return ""


def opds_warm(base, book_id):
    st = warm_state(book_id)
    done = int(st.get("done") or 0)
    total = int(st.get("total") or 0)
    state = st.get("state") or "idle"
    snap = int(st.get("snap_mobi") or 0)
    title = st.get("snap_azw_title") or st.get("snap_mobi_title") or ""
    pct = (done * 100 // total) if total else 0
    newly = int(st.get("newly") or 0)
    rate = float(st.get("rate") or 0)
    eta = ""
    if rate > 0.05 and total > done:
        left = (total - done) / rate
        eta = "，预计还需 %d 分 %d 秒" % (int(left) // 60, int(left) % 60) if left >= 60 \
            else "，预计还需 %d 秒" % int(left)
    # 进度页是点「查看状态」进来的快照。KOReader 只渲染 entry 的 <title>（不渲染
    # content，也不显示 feed 的 subtitle），所以状态信息拆成多条「不可点」条目：
    # 每条都是无 link、无 content 的纯 title 行，点它无效，返回靠 KOReader 自带返回键。
    lines = []
    if state == "done":
        lines.append("完成 %d 章" % done)
        lines.append("书库里的书已更新，重开即见新章")
    elif state == "queued":
        lines.append("排队中")
        lines.append("等前面的书下完，自动开始")
    elif state == "checking":
        lines.append("正在核对目录")
        lines.append("看看有没有新章")
    elif state == "packing":
        lines.append("正在写入书库")
        lines.append("写进 documents 里的分卷 .mobi")
    elif state == "pending":
        lines.append("已下 %d/%d 章" % (done, total))
        lines.append("剩 %d 章，稍后自动接着下（已装进书库）" % (total - done))
    elif state == "error":
        lines.append("出错了")
        lines.append("%s" % (st.get("msg") or "未知"))
        lines.append("回书详情页重试")
    elif state == "running":
        lines.append("%d%%（%d/%d 章）" % (pct, done, total))
        lines.append("本次需拉 %d 章%s" % (newly, eta))
        lines.append("可以退回继续看书，不影响后台")
    elif state == "cooling":
        lines.append("%d%%（%d/%d 章）" % (pct, done, total))
        lines.append("暂停中，会自动继续%s" % eta)
    else:  # limited / idle / 未知
        lines.append("%d%%（%d/%d 章）" % (pct, done, total))
        lines.append(st.get("msg") or "稍后自动接着下")
    # 故障诊断：设备号、接口变化、解密、网络还是其他，单独一条写清楚
    dk = st.get("diag") or ""
    if dk:
        lines.append("问题：[%s] %s" % (
            {"limit": "限流", "device": "设备号", "api": "接口变化",
             "network": "网络", "decrypt": "解密", "unknown": "其他"}.get(dk, dk),
            DIAG_TEXT.get(dk, "")))
        if st.get("diag_msg"):
            lines.append(str(st["diag_msg"])[:120])
    if snap:
        vols = st.get("snap_azw_vols") or []
        if vols:
            first = vol_display_name(title or "本书", vols[0].get("kind", "main"),
                                     vols[0].get("idx", 1))
            lines.append("书库里「%s」等共 %d 卷，当前 %d 章" % (first, len(vols), snap))
            mains = [v for v in vols if v.get("kind") == "main"]
            upds = [v for v in vols if v.get("kind") == "update"]
            if upds:
                lines.append("主卷 %d 卷 + 更新卷 %d 卷" % (len(mains), len(upds)))
        else:
            lines.append("书库里「%s」当前 %d 章" % (title or "本书", snap))
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    entries = [
        '<entry><title>%s</title><id>urn:tnd:updstate:%s:%d</id>'
        '<updated>%s</updated></entry>'
        % (html.escape(ln), book_id, i, now)
        for i, ln in enumerate(lines)
    ]
    return _atom("下载 / 更新", "%s/warm?book=%s" % (base, book_id), entries)


def opds_update_all(base):
    """一键更新：给书架上每本还没在跑的书触发一次 update_book，然后列状态。"""
    shelf = book_list()
    started = []
    skipped = []
    for bid in shelf:
        if bid in _warming:
            skipped.append(bid)
            continue
        if update_book(bid):
            started.append(bid)
        else:
            skipped.append(bid)
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    entries = []
    if started or skipped:
        detail = "已排队 %d 本" % len(started)
        if skipped:
            detail += "，%d 本本来就在下载" % len(skipped)
        detail += "；后台逐本更新，可退回继续看书"
        entries.append(
            '<entry><title>一键更新中...</title><id>urn:tnd:ua:started</id>'
            '<updated>%s</updated><content type="text">%s</content>'
            '<link rel="subsection" href="%s/opds" '
            'type="application/atom+xml;profile=opds-catalog;kind=navigation"/></entry>'
            % (now, html.escape(detail), base))
    if not shelf:
        entries.append(
            '<entry><title>书架空着</title><id>urn:tnd:ua:empty</id>'
            '<updated>%s</updated><content type="text">先去搜索并添加几本书，才能一键更新</content>'
            '<link rel="subsection" href="%s/opds/search?q={searchTerms}" '
            'type="application/atom+xml;profile=opds-catalog;kind=navigation"/></entry>'
            % (now, base))
    msg = "一键更新中...（%d 本排队，后台逐本更新）" % len(started)
    return _atom("一键更新", base + "/update_all", entries, msg)


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "TND/1.0"

    def log_message(self, fmt, *args):
        pass

    def send_html(self, text, code=200):
        data = text.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def send_atom(self, text, code=200):
        data = text.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type",
                         "application/atom+xml;profile=opds-catalog; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def base_url(self):
        host = self.headers.get("Host") or ("127.0.0.1:%d" % PORT)
        return "http://" + host

    def send_err(self, msg, code=500):
        self.send_html(page("出错了",
                            '<h1>出错了</h1><p style="text-indent:0">%s</p>'
                            '<p style="text-indent:0"><a href="/">返回首页</a></p>'
                            % html.escape(str(msg))), code)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        path = parsed.path
        try:
            if path == "/":
                return self.send_html(render_home())
            if path == "/open":
                raw = (qs.get("q") or [""])[0].strip()
                m = re.search(r"(\d{6,})", raw)
                if not m:
                    return self.send_err("没识别出书号，请输入数字书号")
                return self.send_html("<html><head><meta http-equiv=\"refresh\" content=\"0;url=/read?book=%s&i=0\"></head></html>" % m.group(1))
            if path == "/read":
                book = (qs.get("book") or [""])[0]
                idx = int((qs.get("i") or ["0"])[0])
                if not book.isdigit():
                    return self.send_err("书号不合法")
                return self.send_html(render_chapter(book, idx))
            if path == "/toc":
                book = (qs.get("book") or [""])[0]
                # book 会原样拼进 TOC_URL（bookId=%s），必须是无空格的纯数字，
                # 否则会和 device_type 一样触发 urlsplit 的 InvalidURL
                if not book.isdigit():
                    return self.send_err("书号不合法")
                _i = (qs.get("i") or ["0"])[0]
                _p = (qs.get("p") or ["0"])[0]
                idx = int(_i) if _i.isdigit() else 0
                pno = int(_p) if _p.isdigit() else 0
                return self.send_html(render_toc(book, idx, pno))
            if path == "/opds":
                base = self.base_url()
                try:
                    return self.send_atom(opds_root(base))
                except Exception as exc:
                    traceback.print_exc()
                    return self.send_atom(opds_root_error(base, exc), 500)
            if path == "/opds/book":
                base = self.base_url()
                book = (qs.get("book") or [""])[0]
                if not book.isdigit():
                    return self.send_atom(opds_root_error(base, "书号不合法"), 400)
                # 兼容旧链接的 add=1：带它则先进书架再开书页（新版搜索已不自动收藏）
                if (qs.get("add") or [""])[0] == "1":
                    add_book(book)
                return self.send_atom(opds_book(base, book))
            if path == "/opds/search":
                base = self.base_url()
                kw = (qs.get("q") or [""])[0]
                p = (qs.get("p") or ["0"])[0]
                return self.send_atom(opds_search(base, kw, int(p) if p.isdigit() else 0))
            if path == "/add":
                base = self.base_url()
                book = (qs.get("book") or [""])[0]
                if not book.isdigit():
                    return self.send_atom(opds_root_error(base, "书号不合法"), 400)
                add_book(book)
                return self.send_atom(opds_book(base, book))
            if path == "/del":
                # 删除后直接回书架，书已从列表消失。不再弹「删除成功」提示页——
                # 那条提示页在 KOReader 里会触发「找不到」弹窗，删都删了没必要再多一步。
                base = self.base_url()
                book = (qs.get("book") or [""])[0]
                if not book.isdigit():
                    return self.send_atom(opds_root_error(base, "书号不合法"), 400)
                remove_book(book)
                return self.send_atom(opds_root(base))
            if path == "/update":
                # 下载 / 更新：直接入队后台下载，然后回书架首页（不进次级目录）。
                # 想看进度，点书的详情页里的「查看状态」。按钮文案固定为「更新/下载」，
                # 不再动态变成「更新中...」——那个状态只会让用户困惑（见 /warm 的说明）。
                book = (qs.get("book") or [""])[0]
                if not book.isdigit():
                    return self.send_atom(opds_root_error(self.base_url(), "书号不合法"), 400)
                update_book(book)
                return self.send_atom(opds_root(self.base_url()))
            if path == "/warm":
                # 只读进度快照（不触发下载）：由书详情页「查看状态」点进来手动看一次。
                book = (qs.get("book") or [""])[0]
                if not book.isdigit():
                    return self.send_atom(opds_root_error(self.base_url(), "书号不合法"), 400)
                return self.send_atom(opds_warm(self.base_url(), book))
            if path == "/update_all":
                return self.send_atom(opds_update_all(self.base_url()))
            return self.send_err("页面不存在", 404)
        except Exception as exc:
            traceback.print_exc()
            try:
                self.send_err("%s: %s" % (type(exc).__name__, exc))
            except Exception:
                # 客户端可能已断开（关掉 KOReader），此时再写响应会抛 BrokenPipe；
                # 静默吞掉，别让二次异常污染日志。
                pass


def main():
    # 只监听本机回环地址：番茄服务只给 Kindle 自己（KOReader 连 127.0.0.1）用，
    # 不暴露到局域网，避免同网段其他设备能远程删书、触发下载或读取缓存内容。
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    sys.stderr.write("TND listening on 127.0.0.1:%d\n" % PORT)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
