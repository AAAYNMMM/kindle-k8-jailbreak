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
import shutil
import sys
import threading
import time
import traceback
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import epublib  # noqa: E402
import mobilib  # noqa: E402
import tndlib as T  # noqa: E402

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
CACHE_DIR = os.path.join(DATA_DIR, "cache")
EPUB_DIR = os.path.join(DATA_DIR, "epub")
TOC_DIR = os.path.join(DATA_DIR, "toc")
WARM_DIR = os.path.join(DATA_DIR, "warm")
XHTML_DIR = os.path.join(DATA_DIR, "xhtml")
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
# 取正文的并发数。Kindle 上单条请求要 1~4 秒（Wi-Fi + TLS + 解密），瓶颈全在等网络，
# 所以并发是最直接的提速手段；服务端大约 30 条/秒会开始回空包，真被限流时下面的
# 重试逻辑会自动降速，不会像以前那样静默跳过整段章节。
FETCH_WORKERS = int(os.environ.get("TND_WORKERS", "8"))
FETCH_TRIES = 6
# 只用 Kindle 原生阅读器（MOBI）时，跳过 EPUB 打包：EPUB 是给 KOReader 整本下载
# 用的，追更本身不打包（整本齐了才打一次），关掉能省 documents 里一份 ~2MB 的 .epub。
# kual/run.sh 已默认导出 TND_SKIP_EPUB=1；想保留 EPUB 就设 TND_SKIP_EPUB=0。
SKIP_EPUB = os.environ.get("TND_SKIP_EPUB", "0").lower() in ("1", "true", "yes")

os.makedirs(CACHE_DIR, exist_ok=True)
os.makedirs(EPUB_DIR, exist_ok=True)
os.makedirs(TOC_DIR, exist_ok=True)
os.makedirs(WARM_DIR, exist_ok=True)
os.makedirs(XHTML_DIR, exist_ok=True)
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


def get_device():
    """取设备凭据，没有就现场注册（约 1 秒，只发生一次）。"""
    global _device
    with _device_lock:
        if _device:
            return _device
        dev = load_json(DEVICE_FILE)
        if not (dev and dev.get("deviceId") and dev.get("secretKey")):
            dev = T.new_device()
            save_json(DEVICE_FILE, dev)
        _device = dev
        return _device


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
    raw = T.fetch_raw(chapters[idx]["id"], get_device())
    return store_chapter(book_id, idx, raw, chapters)


def store_chapter(book_id, idx, raw, chapters=None):
    """把一条「已下未解」的章节解出来并落缓存。返回结果字典。

    和下载分开是有意的：下载线程只负责把请求尽快发完，解密/清洗这类 CPU 活
    由解码线程做，两段之间用队列连起来，网络就不会因为解密而空转。
    """
    chapters = chapters if chapters is not None else get_toc(book_id)
    item = chapters[idx]
    text = T.clean_content(T.decrypt_content(raw["content"], get_device()["secretKey"]))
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


# ---------------------------------------------------------------- OPDS / EPUB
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
    """彻底删除：书架登记、data 缓存、documents 里的 mobi/epub、meta/recent 记录。"""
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

    # data 缓存：章节 / 目录 / 追更状态 / 整本 epub / 分章 xhtml
    n = 0
    for d, pat in (
        (CACHE_DIR, "%s_*.json" % book_id),
        (TOC_DIR, "%s.json" % book_id),
        (WARM_DIR, "%s.json" % book_id),
        (EPUB_DIR, "%s_full.epub" % book_id),
        (XHTML_DIR, "%s_*.xhtml" % book_id),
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

    # documents 里的 mobi / epub（彻底删，释放书库空间）
    if title:
        for p in (mobi_path(title), doc_path(title)):
            try:
                os.remove(p)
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
    for cell in (payload.get("data") or []):
        for bd in (cell.get("book_data") or []):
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
                "total": int(bd.get("serial_count") or 0),
                "words": int(bd.get("word_number") or 0),
                "score": str(bd.get("score") or "").strip(),
                "done": str(bd.get("creation_status") or "0") == "1",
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


# ---------------------------------------------------------------- 整本预热 + 整本 EPUB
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


def doc_path(book_title):
    """documents 里的 EPUB 路径（KOReader 用）。"""
    return os.path.join(DOC_DIR, "%s（连载）.epub" % safe_name(book_title))


def mobi_path(book_title):
    """给 Kindle 原生阅读器的那份：MOBI6。"""
    return os.path.join(DOC_DIR, "%s（连载）.mobi" % safe_name(book_title))


def _rm_stale(path):
    """删除书名变更后残留的旧文件（书名变 -> 新文件名 -> 旧文件留在 documents）。"""
    try:
        if path and os.path.exists(path):
            os.remove(path)
            _log("清理旧书名残留：%s" % os.path.basename(path))
    except OSError:
        pass


def _inner_body(data):
    """从缓存的分章 xhtml 里取 <body> 内容，MOBI 直接复用，不必再排版一遍。"""
    if not data:
        return None
    i = data.find(b"<body>")
    j = data.rfind(b"</body>")
    if i < 0 or j < 0:
        return data
    return data[i + 6:j]


def full_path(book_id):
    return os.path.join(EPUB_DIR, "%s_full.epub" % book_id)


def full_ready(book_id):
    try:
        return os.path.getsize(full_path(book_id)) > 1024
    except OSError:
        return False


def warm_state(book_id):
    return load_json(os.path.join(WARM_DIR, "%s.json" % book_id), {}) or {}


def _save_warm(book_id, **kw):
    with _warm_lock:
        st = load_json(os.path.join(WARM_DIR, "%s.json" % book_id), {}) or {}
        st.update(kw)
        st["ts"] = time.time()
        try:
            save_json(os.path.join(WARM_DIR, "%s.json" % book_id), st)
        except Exception:
            pass
        return st


def _cached(book_id, i):
    return os.path.exists(os.path.join(CACHE_DIR, chapter_key(book_id, i) + ".json"))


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
        todo = [i for i in range(total) if not _cached(book_id, i)]
        have = total - len(todo)
        # 一次请求能带几章：服务端 batch_full 上限 30。手机的「缓存全本」就是
        # 这么下的——30 章一个包，0.2~0.6 秒回来，桶满时整包给，桶快空时只给一两章。
        BATCH = max(1, min(int(os.environ.get("TND_BATCH", str(T.BATCH_MAX))),
                           T.BATCH_MAX))
        UNIT = "章" if BATCH == 1 else "包"
        _save_warm(book_id, state="running", total=total, done=have,
                   newly=len(todo), started=t0, rate=0)
        _log("update %s total=%d 本地已有=%d 需拉=%d 并发=%d 每包=%d 章"
             % (book_id, total, have, len(todo), workers, BATCH))
        okc = [have]
        lock = threading.Lock()
        stop_ev = threading.Event()
        # 服务端是令牌桶 + 速率限制：一口气放行约 100~110 章后开始全空响应，被拒后
        # 继续撞会让惩罚成倍延长（实测连撞 300 次后静默 90 秒只放出 1 章）。所以策略是
        # 匀速起步、顺利则慢慢加速、一被拒立刻减速一半并暂停，让自己停到服务端能持续
        # 供应的那个速度上一直下，绝不灌满惹毛它。
        st = warm_state(book_id)
        # 速率单位跟着变：一章一请求时是「章/秒」，批量时是「包/秒」。
        RATE_MIN = float(os.environ.get("TND_RATE_MIN", "1.0"))
        RATE_MAX = float(os.environ.get("TND_RATE_MAX", "6" if BATCH > 1 else "12"))
        rate0 = float(os.environ.get("TND_RATE", "0")) or float(
            st.get("rate_hint") or (2.0 if BATCH > 1 else 3.0))
        pace = {"next": 0.0, "rate": max(RATE_MIN, min(rate0, RATE_MAX)),
                "ok_run": 0, "pause": 0.0, "pauses": 0,
                "mark": 0, "dead": 0}
        reqs = [0]

        def _slot():
            """匀速发牌：第 n 个请求至少在上一个之后 1/rate 秒才能发出。"""
            with lock:
                reqs[0] += 1
                now = time.time()
                if now < pace["pause"]:
                    wait = pace["pause"] - now
                else:
                    t = max(now, pace["next"])
                    pace["next"] = t + 1.0 / pace["rate"]
                    wait = t - now
            if wait > 0:
                time.sleep(min(wait, 5.0))
            return not stop_ev.is_set()

        def _ok():
            with lock:
                pace["ok_run"] += 1
                # 连续顺利约 6 秒就试探性加速 15%
                if pace["ok_run"] >= max(6, int(pace["rate"] * 6)):
                    pace["rate"] = min(pace["rate"] * 1.15, RATE_MAX)
                    pace["ok_run"] = 0
                    pace["pauses"] = 0

        def _reject(exc):
            """被拒：立刻减速一半 + 暂停，绝不连撞。

            上一轮有进展说明只是速度太快（正常限流），歇一下按新速度继续；
            上一轮颗粒无收说明是硬封禁，指数退避，连续几轮无进展才收工。
            """
            with lock:
                pace["rate"] = max(RATE_MIN, pace["rate"] * 0.5)
                pace["ok_run"] = 0
                n = okc[0]
                base = float(os.environ.get("TND_PAUSE_BASE", "60"))
                if n > pace["mark"]:
                    pace["dead"] = 0                 # 有进展 -> 只是节奏问题
                    pace["mark"] = n
                    pause = base
                else:
                    pace["dead"] += 1                # 没进展 -> 硬封禁，退更远
                    pause = min(base * (2 ** pace["dead"]), 900.0)
                pace["pauses"] += 1
                pace["pause"] = time.time() + pause
                rate = pace["rate"]
                over = pace["dead"] > 4
            _save_warm(book_id, state="cooling", rate_hint=rate, pause=pause,
                       done=n, msg="被限流，降到 %.1f %s/秒，停 %.0f 秒再试"
                                   % (rate, UNIT, pause))
            _log("被拒 %s：降到 %.2f %s/秒，暂停 %.0fs（已就绪 %d/%d）"
                 % (exc, rate, UNIT, pause, n, total))
            if over:
                stop_ev.set()
                _save_warm(book_id, state="limited", done=n,
                           block_until=time.time() + 600,
                           msg="服务端连着拒绝，先停一会儿；稍后会自动接着下")
                _log("连续 %d 轮颗粒无收，本轮收工" % pace["dead"])

        from queue import Queue
        # 队列不要太大：解码跟不上时让下载线程自然阻塞，别把密文堆满内存
        _queue = Queue(maxsize=max(12, min(240, workers * max(3, BATCH * 2))))

        def decoder():
            """解码线程：解密 -> 清洗 -> 落盘 -> 备好 xhtml。"""
            while True:
                item = _queue.get()
                if item is None:
                    return
                i, raw = item
                try:
                    ch = store_chapter(book_id, i, raw, chapters)
                    body = epublib.chapter_bytes(ch["title"] or chapters[i]["title"],
                                                 ch["text"])
                    with _body_cache_lock:
                        if len(_body_cache) < 6000:
                            _body_cache[(book_id, i)] = body
                except Exception as exc:
                    _log("decode fail %s #%d %s" % (book_id, i + 1, exc))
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
            """下载线程：发一批（最多 30 章）、把拿到的塞进队列，缺的下轮补。

            服务端是令牌桶：桶满时整包 30 章全给，桶快空时一包里只给一两章。
            所以「返回不满」不算故障，也不该停——把没给的挑出来下一包接着要，
            这样它给多少我们吃多少，一秒钟都不浪费。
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
                    raws = T.fetch_batch_raw([chapters[i]["id"] for i in left],
                                             get_device())
                except T.Throttled as exc:
                    # 整包空 = 桶真的空了，减速 + 歇一会儿，这一包稍后再补
                    _reject(exc)
                    continue
                except Exception as exc:
                    # 网络抖动才重试
                    if tries >= 4:
                        _log("update fail %s #%d %s" % (book_id, left[0] + 1, exc))
                        return 0
                    time.sleep(0.4 * tries)
                    continue
                if not raws:
                    _reject(T.Throttled("整包没有正文（额度用完或被风控）"))
                    continue
                _ok()
                for i in left[:]:
                    raw = raws.get(str(chapters[i]["id"]))
                    if raw:
                        _queue.put((i, raw))
                        left.remove(i)
                if left:
                    # 桶半空：给它 0.15 秒回一点儿，立刻补要剩下的
                    time.sleep(0.15)
            return 1

        def one(i):
            """单章模式（TND_BATCH=1 时的退路）。"""
            return one_group([i])

        if todo:
            from concurrent.futures import ThreadPoolExecutor
            dec = threading.Thread(target=decoder, daemon=True)
            dec.start()
            if BATCH > 1:
                groups = [todo[i:i + BATCH] for i in range(0, len(todo), BATCH)]
                nw = max(1, min(workers, 6))
                with ThreadPoolExecutor(max_workers=nw) as ex:
                    list(ex.map(one_group, groups))
            else:
                with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
                    list(ex.map(one, todo))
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
            left = total - okc[0]
            wait = max(20.0, float(st2.get("block_until") or 0) - time.time(),
                       float(pace.get("pause") or 0) - time.time())
            rounds = int(st2.get("auto_rounds") or 0)
            _save_warm(book_id, msg="已下 %d/%d 章，剩 %d 章，%d 分 %d 秒后自动接着下"
                                   % (okc[0], total, left,
                                      int(wait) // 60, int(wait) % 60))
            _log("update pending %s 本地=%d/%d 剩 %d 章，%.0fs 后自动续（第 %d 轮）"
                 % (book_id, okc[0], total, left, wait, rounds + 1))
            cap = int(os.environ.get("TND_AUTO_ROUNDS", "24"))
            if rounds < cap and os.environ.get("TND_AUTO", "1") != "0":
                _save_warm(book_id, auto_rounds=rounds + 1)
                threading.Timer(wait, lambda: update_book(book_id, workers)).start()
            else:
                _log("自动续下次数用尽（%d 轮），需要手动点一次「检查更新」" % rounds)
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


def _chapter_xhtml(book_id, i, title):
    """第 i 章（0 基）的 xhtml 字节：内存 -> 旧 xhtml 缓存 -> 章节缓存。

    注意：这里只读缓存，不发请求。以前缺章会顺手去网上补，结果一次打包能发出
    上千个请求，把服务端额度瞬间打光、惩罚越拉越长——那才是「下载卡住」的真凶。
    缺的章留占位文字，下一轮下载补上后重新打包即可。
    """
    with _body_cache_lock:
        body = _body_cache.get((book_id, i))
    if body:
        return body
    xp = os.path.join(XHTML_DIR, "%s_%d.xhtml" % (book_id, i))
    try:
        with open(xp, "rb") as f:
            body = f.read()
        if body:
            return body
    except OSError:
        pass
    ch = _cached_chapter(book_id, i)
    if not ch:
        return None
    try:
        return epublib.chapter_bytes(ch.get("title") or title, ch.get("text") or "")
    except Exception as exc:
        _log("xhtml fail %s #%d %s" % (book_id, i + 1, exc))
        return None


def _collect_chapters(book_id, titles, start, upto):
    """准备 start..upto-1 的正文。返回 ([(下标0, xhtml)], [缺章下标])。"""
    added, missing = [], []
    for i in range(start, upto):
        body = _chapter_xhtml(book_id, i, titles[i])
        if body is None:
            missing.append(i)
            body = epublib.chapter_bytes(
                titles[i], "（本章暂时没取到，稍后点书页上的「检查更新」会重试）")
        added.append((i, body))
    return added, missing


def _usable(path):
    """文件存在且不是空壳。真正的 ZIP 校验交给 append，失败会自动回退全量。"""
    try:
        return os.path.getsize(path) > 1024
    except OSError:
        return False


def _maybe_compact(book_id, first_target, state):
    """填充字节攒太多就标记下次全量整理，避免文件一直膨胀。"""
    try:
        size = os.path.getsize(first_target)
    except OSError:
        return
    clean = int(state.get("snap_clean") or 0)
    if not clean or size <= clean * 1.35:
        return
    payload = epublib.payload_bytes(first_target)
    if payload and size > payload * 1.15 + 128 * 1024:
        _save_warm(book_id, need_compact=1)
        _log("snapshot %s 已 %d KB / 有效 %d KB，下次全量整理"
             % (book_id, size // 1024, payload // 1024))


def _snapshot_epub(book_id, upto=None):
    """把前 upto 章打成 EPUB，落到 data/epub/<id>_full.epub（OPDS「整本」下载用）。

    documents 里同时放 EPUB 和 MOBI：Kindle 原生只认 MOBI，KOReader 只认 EPUB，
    两边各看各的一份，书库里不会重复。以前只放 MOBI，KOReader 的书库和文件
    管理器里就看不到这些书、点开还报「不支持的格式」。
    整本齐了（upto == total）才打，所以日常追更这一步直接跳过。

    有新增章节且旧文件完好时走「原地追加」：旧章节字节一个不动，只把新章接在
    ZIP 索引位置上并重写目录（opf/ncx）。追更 2 章从「重写 4MB」降到「写几百 KB」。
    首次打包、书名变了、章节顺序变了、文件被删、上次有缺章，才退回全量重建。
    """
    chapters = get_toc(book_id)
    total = len(chapters)
    if not total:
        raise ValueError("目录为空")
    upto = total if not upto else max(1, min(int(upto), total))
    meta = book_meta(book_id)
    titles = [(c["title"] or ("第 %d 章" % (i + 1)))
              for i, c in enumerate(chapters[:upto])]

    # 只用官方系统（MOBI）时不生成 EPUB；MOBI 走自己的 _publish_mobi，不受影响。
    if SKIP_EPUB:
        return upto, total

    targets = []
    # 整本齐了才打 EPUB：日常追更多写一份 2MB+ 的包没意义。
    # documents 里那份和 data/epub 内容相同，靠复制而不是重新排版。
    if upto >= total:
        targets.append(full_path(book_id))
        targets.append(doc_path(meta["name"]))
    if not targets:
        return upto, total

    st = warm_state(book_id)
    old_title = st.get("snap_title")
    if old_title and old_title != meta["name"]:
        _rm_stale(doc_path(old_title))
    prev = min(int(st.get("snap_upto") or 0), upto)
    ok_sig = bool(prev) and st.get("snap_sig") == _titles_sig(titles[:prev])
    ok_old = not [i for i in (st.get("snap_missing") or []) if i < prev]
    if prev and not st.get("snap_sig"):
        # 旧版本（还没记指纹）留下的书：章数对得上就直接认下来，省一次全量重建
        ok_sig = any(_usable(p) and epublib.chapter_count(p) == prev for p in targets)

    src = next((p for p in targets if _usable(p)), None)
    if src and prev and ok_sig and ok_old and not int(st.get("need_compact") or 0):
        # documents 与 epub 缓存两份内容相同，缺的那份直接复制，别为此重打包
        for p in targets:
            if not _usable(p):
                try:
                    shutil.copyfile(src, p)
                    _log("snapshot %s 复制已有包 -> %s" % (book_id, os.path.basename(p)))
                except Exception as exc:
                    _log("snapshot copy fail %s %s" % (p, exc))

    can_append = (bool(src) and ok_sig and ok_old
                  and not int(st.get("need_compact") or 0)
                  and all(_usable(p) for p in targets))

    if prev and prev == upto and can_append:
        _save_warm(book_id, snap_title=meta["name"])
        _log("snapshot %s 已是最新 %d/%d 章，跳过重打包" % (book_id, upto, total))
        return upto, total

    started = time.time()
    if can_append and prev < upto:
        try:
            added, missing = _collect_chapters(book_id, titles, prev, upto)
            for p in targets:
                epublib.append_epub(p, book_id, meta["name"], meta["author"],
                                    titles, added)
            st = _save_warm(book_id, snap_upto=upto, snap_title=meta["name"],
                            snap_sig=_titles_sig(titles), snap_missing=missing,
                            need_compact=1 if missing else 0)
            _maybe_compact(book_id, targets[0], st)
            _log("snapshot append %s +%d 章 %.2fs（旧章未重写）"
                 % (book_id, upto - prev, time.time() - started))
            return upto, total
        except Exception as exc:
            _log("snapshot append fail %s %s，退回全量重建" % (book_id, exc))

    missing = []

    def gen():
        for i in range(upto):
            body = _chapter_xhtml(book_id, i, titles[i])
            if body is None:
                missing.append(i)
                body = epublib.chapter_bytes(
                    titles[i], "（本章暂时没取到，稍后点书页上的「检查更新」会重试）")
            yield {"title": titles[i], "xhtml": body}

    built = None
    for path in targets:
        tmp = path + ".tmp"
        try:
            if built is None:
                epublib.build_epub_file(tmp, book_id, meta["name"],
                                        meta["author"], gen())
            else:
                # 两份内容完全一样，第二份直接复制，不再打一遍包
                shutil.copyfile(built, tmp)
            os.replace(tmp, path)
            if built is None:
                built = path
        except Exception as exc:
            # 文件被占用/权限问题：记日志继续，别让整个更新标成失败
            _log("snapshot write fail %s %s" % (path, exc))
            try:
                os.remove(tmp)
            except OSError:
                pass
    size = epublib.size_of(built) if built else 0
    _save_warm(book_id, snap_upto=upto, snap_title=meta["name"],
               snap_sig=_titles_sig(titles), snap_missing=missing,
               need_compact=0, snap_clean=size)
    _log("snapshot full %s %d/%d 章 %.1f MB %.2fs -> %s"
         % (book_id, upto, total, size / 1048576.0, time.time() - started,
            ", ".join(os.path.basename(t) for t in targets) or "(无)"))
    return upto, total


def _mobi_body(book_id, i, title):
    """第 i 章的正文 HTML：优先用磁盘上的分章 xhtml（EPUB 阶段已落盘）。"""
    body = _inner_body(_chapter_xhtml(book_id, i, title))
    if body is None:
        body = mobilib.chapter_html(
            title, "（本章暂时没取到，稍后点书页上的「检查更新」会重试）")
    return body


def _publish_mobi(book_id, titles, upto, meta):
    """把前 upto 章写成 documents 里的 MOBI6，Kindle 系统阅读器可直接打开。

    正文取分章 xhtml 缓存（已在 EPUB 阶段落盘），所以这一步不联网。
    MOBI 的记录表在文件头，格式上做不到 ZIP 那种原地追加；但旧正文可以从旧文件
    里直接读出来接在新目录后面——追更只处理新增的几章，不再重读 1496 个缓存文件。
    """
    if not os.path.isdir(DOC_DIR):
        return
    path = mobi_path(meta["name"])
    st = warm_state(book_id)
    old_title = st.get("snap_mobi_title")
    if old_title and old_title != meta["name"]:
        _rm_stale(mobi_path(old_title))
    prev = int(st.get("snap_mobi") or 0)
    # 上一轮因为服务端限额留下过缺章（占位文字）：这次必须整本重写，
    # 否则「章数没变」会直接跳过，占位永远换不成正文
    gaps = [i for i in (st.get("snap_missing") or []) if i < upto]
    if (prev == upto and not gaps and st.get("snap_mobi_title") == meta["name"]):
        try:
            if os.path.getsize(path) > 1024:
                return
        except OSError:
            pass

    started = time.time()
    sig = _titles_sig(titles)
    title_ok = st.get("snap_mobi_title") == meta["name"]

    # ---- 增量：章数对得上、前缀标题没变，就只补新章
    sig_ok = st.get("snap_mobi_sig") == _titles_sig(titles[:prev])
    if not sig_ok and prev and not st.get("snap_mobi_sig"):
        # 老版本没在前一次记下指纹：让文件自己证明章数，别为此整本重写一遍
        sig_ok = mobilib.mobile_chapters(path) == prev
    if 0 < prev < upto and not gaps and title_ok and sig_ok and os.path.exists(path):
        try:
            got = mobilib.append_mobi_file(
                path, book_id, meta["name"], meta["author"], titles, prev,
                (_mobi_body(book_id, i, titles[i]) for i in range(prev, upto)))
        except Exception as exc:
            _log("mobi append fail %s %s，退回全量" % (book_id, exc))
            got = None
        if got:
            n, size = got
            _save_warm(book_id, snap_mobi=n, snap_mobi_title=meta["name"],
                       snap_mobi_sig=sig)
            _log("mobi append %s %d 章（+%d 章）%.1f MB %.2fs -> %s"
                 % (book_id, n, n - prev, size / 1048576.0,
                    time.time() - started, os.path.basename(path)))
            return
        _log("mobi append %s 旧文件不可续写，全量重建" % book_id)

    def gen():
        for i in range(upto):
            yield {"title": titles[i], "html": _mobi_body(book_id, i, titles[i])}

    try:
        n, size = mobilib.build_mobi_file(path, book_id, meta["name"],
                                          meta["author"], gen())
    except Exception as exc:
        _log("mobi fail %s %s" % (book_id, exc))
        return
    _save_warm(book_id, snap_mobi=n, snap_mobi_title=meta["name"],
               snap_mobi_sig=sig, snap_mobi_gaps=len(gaps))
    _log("mobi full %s %d 章 %.1f MB %.2fs -> %s"
         % (book_id, n, size / 1048576.0, time.time() - started,
            os.path.basename(path)))


def build_snapshot(book_id, upto=None):
    """落地：documents 里的 MOBI6（Kindle 原生阅读器）+ data/epub 里的整本 EPUB。"""
    upto, total = _snapshot_epub(book_id, upto)
    try:
        chapters = get_toc(book_id)
        meta = book_meta(book_id)
        titles = [(c["title"] or ("第 %d 章" % (i + 1)))
                  for i, c in enumerate(chapters[:upto])]
        _publish_mobi(book_id, titles, upto, meta)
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
    """搜索结果。每条点一下 = 加入书架 + 打开书页（可直接下载全本）。"""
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
    shelf = set(book_list())
    entries = []
    for b in books:
        bits = []
        if b["author"]:
            bits.append(b["author"])
        bits.append("%s · %d 章" % ("完结" if b["done"] else "连载", b["total"]))
        if b["words"]:
            bits.append("%.1f 万字" % (b["words"] / 10000.0))
        if b["score"] and b["score"] not in ("0", "0.0"):
            bits.append("%s 分" % b["score"])
        if b["category"]:
            bits.append(b["category"])
        desc = " · ".join(bits)
        if b["abstract"]:
            desc += "\n" + b["abstract"]
        mark = "✓ " if b["id"] in shelf else "＋ "
        s_author = ('<author><name>%s</name></author>' % html.escape(b["author"])) \
            if b["author"] else ""
        entries.append(
            '<entry><title>%s%s</title>%s<id>urn:tnd:s:%s</id><updated>%s</updated>'
            '<content type="text">%s</content>'
            '<link rel="subsection" href="%s/opds/book?book=%s&amp;add=1" '
            'type="application/atom+xml;profile=opds-catalog;kind=navigation"/></entry>'
            % (mark, html.escape(b["name"]), s_author, b["id"], now,
               html.escape(desc), base, b["id"]))
    if not entries:
        entries.append('<entry><title>没找到</title><id>urn:tnd:none</id>'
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
        # 顶部放一个「一键更新全部」，点一下就后台逐本核对并补齐所有书。
        entries.append(
            '<entry><title>⟳ 一键更新全部书籍（%d 本）</title>'
            '<id>urn:tnd:updateall</id><updated>%s</updated>'
            '<content type="text">逐本核对目录、只补新章，可退回继续看书，不影响后台</content>'
            '<link rel="subsection" href="%s/update_all" '
            'type="application/atom+xml;profile=opds-catalog;kind=navigation"/></entry>'
            % (len(shelf), now, base))
    for bid in shelf:
        # 书架页只读缓存，没缓存就显示占位名，绝不联网阻塞
        m = book_meta(bid, allow_net=False)
        total = m["total"]
        name = m["name"] or ("书 %s（点进去加载书名）" % bid)
        if total:
            desc = "%s · 共 %d 章" % (html.escape(m["author"] or "未知作者"), total)
        else:
            desc = "点进去加载目录（需联网）"
        r_author = ('<author><name>%s</name></author>'
                    % html.escape(m["author"])) if m.get("author") else ""
        entries.append(
            '<entry><title>%s</title>%s<id>urn:tnd:book:%s</id><updated>%s</updated>'
            '<content type="text">%s</content>'
            '<link rel="subsection" href="%s/opds/book?book=%s" '
            'type="application/atom+xml;profile=opds-catalog;kind=navigation"/>'
            '</entry>'
            % (html.escape(name), r_author, bid, now, desc, base, bid))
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

    # 书本身的信息：书名 · 作者 · 评分 · 分类。
    # KOReader 的 OPDS 列表只渲染「标题」一行，<content> 和 <author> 标签要么不显示、
    # 要么和标题里的作者重复；所以只拼一个干净的 title，简介不再放（长按也无反应）。
    info_title = m["name"] or book_id
    if m.get("author"):
        info_title += " · " + m["author"]
    if m.get("score") and m["score"] not in ("0", "0.0"):
        info_title += " · %s 分" % m["score"]
    if m.get("category"):
        info_title += " · " + m["category"]
    entries.append(
        '<entry><title>%s</title><id>urn:tnd:info:%s</id><updated>%s</updated>'
        '<link rel="subsection" href="%s/opds/book?book=%s" '
        'type="application/atom+xml;profile=opds-catalog;kind=navigation"/></entry>'
        % (html.escape(info_title), book_id, now, base, book_id))
    ws = warm_state(book_id)
    have = int(ws.get("done") or 0)
    snap = int(ws.get("snap_upto") or 0)
    state = ws.get("state") or "idle"
    busy = state in ("checking", "running", "packing", "cooling")
    pct = (have * 100 // total) if total else 0
    if busy:
        head = "… 更新中 %d%%（已就绪 %d/%d 章）" % (pct, have, total)
    elif snap:
        head = "▶ 检查更新（书库里已有 %d/%d 章）" % (snap, total)
    else:
        head = "▶ 下载全本（共 %d 章，一次下完）" % total
    entries.append(
        '<entry><title>%s</title><id>urn:tnd:upd:%s</id><updated>%s</updated>'
        '<content type="text">只拉本地没有的章节；书库 documents 里生成 .mobi'
        '（Kindle 自带阅读器直接读），已下过的章节不会重下</content>'
        '<link rel="subsection" href="%s/update?book=%s" '
        'type="application/atom+xml;profile=opds-catalog;kind=navigation"/></entry>'
        % (head, book_id, now, base, book_id))
    if full_ready(book_id):
        entries.append(
            '<entry><title>整本 EPUB（给 KOReader 或转格式用）</title>'
            '<id>urn:tnd:full:%s</id><updated>%s</updated>'
            '<content type="text">给 KOReader 用（它不认 MOBI）；documents 里已经放了一份同名 epub，约 %d 章</content>'
            '<link rel="http://opds-spec.org/acquisition" '
            'href="%s/epub?book=%s&amp;full=1" type="application/epub+zip"/></entry>'
            % (book_id, now, total, base, book_id))
    if book_id in set(book_list()):
        entries.append(
            '<entry><title>✕ 从书架移除（彻底删除本书、缓存与文件）</title>'
            '<id>urn:tnd:del:%s</id><updated>%s</updated>'
            '<content type="text">删书架登记、分章缓存、documents 里的 mobi/epub，不可恢复</content>'
            '<link rel="subsection" href="%s/del?book=%s" '
            'type="application/atom+xml;profile=opds-catalog;kind=navigation"/></entry>'
            % (book_id, now, base, book_id))
    return _atom(m["name"], "%s/opds/book?book=%s" % (base, book_id),
                 entries, "共 %d 章 · 下载后书库里出现 MOBI，Kindle 自带阅读器直接看" % total,
                 base + "/opds/search?q={searchTerms}")


def opds_warm(base, book_id):
    st = warm_state(book_id)
    done = int(st.get("done") or 0)
    total = int(st.get("total") or 0)
    state = st.get("state") or "idle"
    snap = int(st.get("snap_upto") or 0)
    title = st.get("snap_title") or ""
    pct = (done * 100 // total) if total else 0
    newly = int(st.get("newly") or 0)
    rate = float(st.get("rate") or 0)
    eta = ""
    if rate > 0.05 and total > done:
        left = (total - done) / rate
        eta = "，预计还需 %d 分 %d 秒" % (int(left) // 60, int(left) % 60) if left >= 60 \
            else "，预计还需 %d 秒" % int(left)
    msg = {"queued": "已加入下载队列，等前面的书下完自动开始…",
           "checking": "正在核对目录，看有没有新章…",
           "running": "本次需拉 %d 章，已就绪 %d/%d%s；可以退回继续看书，不影响后台"
                      % (newly, done, total, eta),
           "cooling": "服务端限流（约每 100 章要停 20 秒），已就绪 %d/%d%s，会自动继续"
                      % (done, total, eta),
           "packing": "章节齐了，正在写入书库文件…",
           "limited": st.get("msg") or ("服务端额度用完：已下 %d/%d 章，稍后自动接着下"
                                        % (done, total)),
           "done": "完成：本地 %d 章，书库里的书已更新，重开即见新章" % done,
           "error": "出错了：%s" % (st.get("msg") or "未知")}.get(state, "已开始")
    if snap:
        msg += "；书库里「%s（连载）」当前 %d 章" % (title or "本书", snap)
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    entry = ('<entry><title>%d%%（%d/%d 章）</title><id>urn:tnd:updstate:%s</id>'
             '<updated>%s</updated><content type="text">%s</content>'
             '<link rel="subsection" href="%s/opds/book?book=%s" '
             'type="application/atom+xml;profile=opds-catalog;kind=navigation"/></entry>'
             % (pct, done, total, book_id, now, html.escape(msg), base, book_id))
    return _atom("下载 / 更新", "%s/update?book=%s" % (base, book_id), [entry], msg)


def opds_update_all(base):
    """一键更新全部：给书架上每本还没在跑的书触发一次 update_book，然后列状态。"""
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
    if started:
        names = [book_meta(bid, allow_net=False)["name"] or bid for bid in started]
        entries.append(
            '<entry><title>已加入队列 %d 本（逐本顺序更新）</title><id>urn:tnd:ua:started</id>'
            '<updated>%s</updated><content type="text">%s</content>'
            '<link rel="subsection" href="%s/opds" '
            'type="application/atom+xml;profile=opds-catalog;kind=navigation"/></entry>'
            % (now, "、".join(html.escape(n) for n in names), base))
    if skipped:
        entries.append(
            '<entry><title>已在下载中，跳过 %d 本</title><id>urn:tnd:ua:skip</id>'
            '<updated>%s</updated><content type="text">这些书本来就在后台下载，不用重复触发</content>'
            '<link rel="subsection" href="%s/opds" '
            'type="application/atom+xml;profile=opds-catalog;kind=navigation"/></entry>'
            % (now, len(skipped), base))
    if not shelf:
        entries.append(
            '<entry><title>书架空着</title><id>urn:tnd:ua:empty</id>'
            '<updated>%s</updated><content type="text">先去搜索并添加几本书，才能一键更新</content>'
            '<link rel="subsection" href="%s/opds/search?q={searchTerms}" '
            'type="application/atom+xml;profile=opds-catalog;kind=navigation"/></entry>'
            % (now, base))
    msg = "已排队 %d 本，逐本顺序核对目录、只补新章；可退回继续看书" % len(started)
    return _atom("一键更新全部", base + "/update_all", entries, msg)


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

    def send_file(self, path, filename):
        size = os.path.getsize(path)
        # KOReader 会对 filename 做 urlDecode，所以这里百分号编码传中文名
        enc = urllib.parse.quote(filename, safe="")
        # 支持 HTTP Range，让 KOReader 下载大 epub 中断后能断点续传
        start, end, status = 0, size - 1, 200
        rng = self.headers.get("Range")
        if rng and rng.startswith("bytes="):
            try:
                spec = rng[6:].split("-", 1)
                if spec[0] == "":
                    # 后缀范围：bytes=-N 取最后 N 字节
                    n = int(spec[1])
                    start, end = max(0, size - n), size - 1
                else:
                    start = int(spec[0])
                    end = int(spec[1]) if spec[1] else size - 1
                if start > end or start >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", "bytes */%d" % size)
                    self.end_headers()
                    return
                end = min(end, size - 1)
                status = 206
            except ValueError:
                start, end, status = 0, size - 1, 200
        self.send_response(status)
        self.send_header("Content-Type", "application/epub+zip")
        self.send_header("Accept-Ranges", "bytes")
        if status == 206:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Content-Disposition", 'attachment; filename="%s"' % enc)
        self.end_headers()
        with open(path, "rb") as f:
            f.seek(start)
            remaining = end - start + 1
            while remaining > 0:
                chunk = f.read(min(65536, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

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
                # 从搜索结果点进来时带 add=1：先进书架，再开书页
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
                base = self.base_url()
                book = (qs.get("book") or [""])[0]
                if not book.isdigit():
                    return self.send_atom(opds_root_error(base, "书号不合法"), 400)
                name = (book_meta(book, allow_net=False) or {}).get("name") or book
                remove_book(book)
                now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                return self.send_atom(_atom("已删除", "%s/del?book=%s" % (base, book), [
                    '<entry><title>已删除《%s》</title><id>urn:tnd:delok:%s</id>'
                    '<updated>%s</updated><content type="text">'
                    '书架登记、缓存章节、documents 里的 mobi/epub 都已清掉；'
                    '想再读就再搜一次加回来</content>'
                    '<link rel="subsection" href="%s/opds" '
                    'type="application/atom+xml;profile=opds-catalog;kind=navigation"/>'
                    '</entry>' % (html.escape(name), book, now, base)],
                    "点条目回书架", base + "/opds/search?q={searchTerms}"))
            if path == "/epub":
                if SKIP_EPUB:
                    return self.send_err("已关闭 EPUB（只用 MOBI）。如需整本 EPUB 请设 TND_SKIP_EPUB=0 重启")
                book = (qs.get("book") or [""])[0]
                if not book.isdigit():
                    return self.send_err("书号不合法")
                src = full_path(book) if full_ready(book) else None
                if not src:
                    update_book(book)
                    return self.send_atom(
                        opds_root_error(self.base_url(),
                                        "整本还没准备好，稍后再点一次（书页上有进度）"), 503)
                total = len(get_toc(book, allow_net=False)) or 0
                name = "%s 全%d章.epub" % (book_meta(book)["name"], total) if total \
                    else "%s.epub" % book_meta(book)["name"]
                return self.send_file(src, name)
            if path in ("/update", "/warm"):
                # 下载 / 更新：刷目录 -> 只拉本地缺的章 -> 重写同一个文件
                book = (qs.get("book") or [""])[0]
                if not book.isdigit():
                    return self.send_atom(opds_root_error(self.base_url(), "书号不合法"), 400)
                update_book(book)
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
