# -*- coding: utf-8 -*-
"""最小 MOBI6 写入器（纯标准库，Kindle 原生阅读器可读）。

Kindle 原生系统认 AZW/AZW3/MOBI/TXT/PDF，不认 USB 侧载的 EPUB；而 AZW3(KF8) 需要
skeletal/frag/indx 索引，实现成本极高。MOBI6（老 mobi）只由三部分组成：

    PalmDB 头  +  record0(PalmDOC 头 + MOBI 头 + EXTH + 书名)  +  文本记录

所以小说完全可以用 MOBI6 落地。代价是：
  · 正文是 HTML 子集，没有 CSS（行距字号由阅读器决定，反而更整齐）
  · 目录不做 NCX 索引，改用「内嵌目录页 + guide 引用」：
    Go To 菜单里会出现「目录」，每个条目是 filepos 字节跳转，1496 章一样能点

追更为什么要整本重写：PalmDB 的记录表在文件头，记录数一变整张表就变长，后面
所有字节都要平移，格式上做不到 ZIP 那样的原地追加。能省的是「重新生成正文」
——旧正文一个字节都不必重算，直接从旧文件里读出来接在新目录后面：

    <head guide> <目录页(定长)> <正文> </body>

目录页用固定面积（右侧补空格，HTML 折叠后不可见），guide 里同时写
reference type="start" 记录正文起点，于是旧文件自带全部坐标，可原地续写。
"""
import os
import re
import struct
import time
import zlib

REC_SIZE = 4096
EOF_MARK = b"\xe9\x8e\r\n"
MOBI_HDR_LEN = 232          # 0xE8，够覆盖 INDX 字段；之后的字节留零
LOCALE_ZH = 0x0804          # 中文（中国）
FILEPOS_W = 10              # filepos 用 10 位十进制零填充，宽度固定才能回填

TAIL = b"</body></html>\n"
TOC_HEAD = '<h2>目录</h2>\n'.encode("utf-8")
BACK_TPL = '<p><a filepos=%010d>返回目录</a></p>\n'.encode("utf-8")
PAGEBREAK = b'<mbp:pagebreak/>'


def _esc(text):
    return (text.replace("&", "&amp;").replace("<", "&lt;")
                .replace(">", "&gt;"))


def _paras(text):
    out = []
    for line in (text or "").split("\n"):
        line = line.strip()
        if line:
            out.append("<p>%s</p>" % _esc(line))
    return "\n".join(out)


def chapter_html(title, text):
    """单章内部 HTML（不含 <html>/<body> 外壳）。"""
    return ('<h2>%s</h2>\n%s' % (_esc(title or ""), _paras(text))).encode("utf-8")


# ---------------------------------------------------------------- 结构
def _exth(pairs):
    """每条记录的 length 直接含填充，凑成 4 的倍数（kindlegen/Calibre 都是这个规矩：
    解析器按 length 直接跳，不会额外补对齐）。"""
    body = bytearray()
    for tag, value in pairs:
        b = (value or "").encode("utf-8")
        size = 8 + len(b)
        pad = (4 - size % 4) % 4
        body += struct.pack(">II", tag, size + pad) + b + b"\x00" * pad
    total = 12 + len(body)
    return b"EXTH" + struct.pack(">II", total, len(pairs)) + bytes(body)


def _record0(title, author, uid, n_text, text_len, last_text_rec, lang_name):
    """record0：PalmDOC(16) + MOBI(232) + EXTH + 书名。"""
    # EXTH 524 才是语言（Calibre/kindlegen 都用这个）；504 是另一个字段，
    # 写成 504 会让 Kindle 索引器读不到 zh，配合下面非 ASCII 的 PalmDB name
    # 就会导致书放进 documents 却不在图书馆显示。
    # 100=作者 503=书名 501=EBOK，105=标题再写一份，兼容只读 105 的老固件。
    exth = _exth([(100, author), (503, title), (105, title),
                  (524, lang_name), (501, "EBOK")])
    name = title.encode("utf-8")
    full_off = 16 + MOBI_HDR_LEN + len(exth)

    rec = bytearray(16 + MOBI_HDR_LEN)
    struct.pack_into(">HHIHHHH", rec, 0, 1, 0, text_len, n_text, REC_SIZE, 0, 0)

    m = 16
    rec[m:m + 4] = b"MOBI"
    struct.pack_into(">I", rec, m + 4, MOBI_HDR_LEN)      # 0x04 header length
    struct.pack_into(">I", rec, m + 8, 2)                 # 0x08 type = book
    struct.pack_into(">I", rec, m + 12, 65001)            # 0x0C UTF-8
    struct.pack_into(">I", rec, m + 16, uid & 0xFFFFFFFF)  # 0x10 unique id
    struct.pack_into(">I", rec, m + 20, 6)                # 0x14 file version
    # 0x18..0x3C：orth/inflection/index names/keys/extra0-5 全部无
    for k in range(24, 64, 4):
        struct.pack_into(">I", rec, m + k, 0xFFFFFFFF)
    # 0x40 first non-book：Calibre/kindlegen 都填「记录总数」，不是 0xFFFFFFFF。
    # 写最大值时 Kindle 索引器会把整本当作索引记录跳过 —— 图书馆里就不显示。
    struct.pack_into(">I", rec, m + 64, n_text + 1)
    struct.pack_into(">II", rec, m + 68, full_off, len(name))
    struct.pack_into(">III", rec, m + 76, LOCALE_ZH, LOCALE_ZH, LOCALE_ZH)
    struct.pack_into(">I", rec, m + 88, 6)                # 0x58 min version
    struct.pack_into(">I", rec, m + 92, n_text + 1)       # 0x5C first image = 记录总数（无图）
    struct.pack_into(">IIII", rec, m + 96, 0, 0, 0, 0)    # huffman 全空
    struct.pack_into(">I", rec, m + 112, 0x50)            # 0x70 EXTH 标志（同 kindlegen）
    struct.pack_into(">IIII", rec, m + 148, 0xFFFFFFFF, 0, 0, 0)  # 无 DRM
    struct.pack_into(">HH", rec, m + 172, 1, last_text_rec)  # 0xAC/0xAE first/last content record
    struct.pack_into(">I", rec, m + 176, 0)               # 0xB0 unknown（kindlegen 填 0）
    struct.pack_into(">I", rec, m + 180, 0xFFFFFFFF)      # 0xB4 FCIS record number 无
    struct.pack_into(">I", rec, m + 184, 0)               # 0xB8 FCIS record count 无
    struct.pack_into(">I", rec, m + 188, 0xFFFFFFFF)      # 0xBC FLIS record number 无
    struct.pack_into(">I", rec, m + 192, 0)               # 0xC0 FLIS record count 无
    struct.pack_into(">I", rec, m + 204, 0)               # 0xCC unknown
    struct.pack_into(">I", rec, m + 208, 0xFFFFFFFF)      # 0xD0 unknown
    struct.pack_into(">I", rec, m + 212, 0)               # 0xD4 extra record data flags
    struct.pack_into(">I", rec, m + 216, 0xFFFFFFFF)      # 0xD8 INDX 无
    return bytes(rec) + exth + name


def _palmdb(title, offsets):
    head = bytearray()
    # PalmDB 头部的 name 字段按规范是 Latin-1/ASCII，Kindle 固件拿它做文件名
    # 与索引键。塞 UTF-8 中文会被截在 multi-byte 中间，文件管理器显示成乱码、
    # 图书馆也不收。转不成 ASCII 时退成文件 ID，书名仍由 EXTH 503/105 提供。
    nb = title.encode("ascii", "ignore")[:31]
    if not nb:
        nb = ("TND%s" % (offsets[0] if offsets else 0)).encode("ascii")[:31]
    head += nb + b"\x00" * (32 - len(nb))
    head += struct.pack(">HH", 0, 0)
    ts = int(time.time()) & 0xFFFFFFFF
    head += struct.pack(">III", ts, ts, 0)      # 创建/修改/备份时间
    head += struct.pack(">III", 0, 0, 0)        # 修改号 / appInfo / sortInfo
    head += b"BOOK" + b"MOBI"
    head += struct.pack(">II", 0xFFFFFFFF, 0)
    head += struct.pack(">H", len(offsets))
    for i, off in enumerate(offsets):
        head += struct.pack(">I", off) + b"\x00" + struct.pack(">I", i)[1:]
    head += b"\x00\x00"
    return bytes(head)


def _split_records(text):
    """按 UTF-8 字符边界切 4096 字节一块。"""
    out, pos, n = [], 0, len(text)
    while pos < n:
        end = min(pos + REC_SIZE, n)
        # 不切断多字节字符：0b10xxxxxx 说明落在字符中间
        while end < n and (text[end] & 0xC0) == 0x80:
            end -= 1
        out.append(text[pos:end])
        pos = end
    if not out:
        out = [b""]
    out[-1] += EOF_MARK
    return out


# ---------------------------------------------------------------- 文本流
def _guide(toc_pos, start_pos):
    """guide 写两条：目录页起点 + 正文起点。后者让旧文件自带正文坐标。"""
    return ('<html><head><guide>'
            '<reference type="toc" title="目录" filepos=%010d />'
            '<reference type="start" title="正文" filepos=%010d />'
            '</guide></head><body>\n'
            % (toc_pos, start_pos)).encode("utf-8")


HEAD_LEN = len(_guide(0, 0))        # guide 长度固定，回填不改变长度
GUIDE_SCAN = 4096                   # guide 一定落在文本流开头，扫这么多够了
_ITEM_RX = re.compile(rb'<p><a filepos=(\d{%d})>(.*?)</a></p>\n' % FILEPOS_W, re.S)


def _item_len(title):
    """单条目录项字节数：<p><a filepos=NNNNNNNNNN>标题</a></p>\\n"""
    return 34 + len(_esc(title or "").encode("utf-8"))


def _toc_page(titles, offsets):
    """目录页。长度随章数变，但正文里的「返回目录」指向页首（固定），
    所以旧正文只需要整体平移，不必改一个字节。"""
    buf = bytearray(TOC_HEAD)
    for t, off in zip(titles, offsets):
        buf += b'<p><a filepos=%010d>%s</a></p>\n' % (off, _esc(t or "").encode("utf-8"))
    return bytes(buf)


# ---------------------------------------------------------------- 写出
def _write(path, book_id, title, author, text, lang_name):
    records = _split_records(text)
    uid = zlib.crc32(("%s|%s" % (book_id, title)).encode("utf-8")) & 0xFFFFFFFF
    rec0 = _record0(title, author, uid, len(records), len(text) + len(EOF_MARK),
                    len(records), lang_name)

    pos = 78 + 8 * (1 + len(records)) + 2
    offsets = [pos]
    pos += len(rec0)
    for r in records:
        offsets.append(pos)
        pos += len(r)

    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(_palmdb(title, offsets))
        f.write(rec0)
        f.write(b"".join(records))          # 一次顺序写，别让 500 次小 write 拖慢
    os.replace(tmp, path)
    return os.path.getsize(path)


def _read(path):
    """解析旧 MOBI：返回 (正文, 各章相对正文起点的偏移, 旧 guide 长度)；不认返回 None。

    目录项按顺序连续匹配，匹配断在哪里，正文就从哪里开始——这样旧版本写的文件
    （guide 里只挂了目录一条引用）也能接着写，不必为此再整本重建一次。
    """
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            hdr = f.read(78)
            if len(hdr) < 78 or hdr[60:68] != b"BOOKMOBI":
                return None
            n = struct.unpack(">H", hdr[76:78])[0]
            if n < 2:
                return None
            tab = f.read(8 * n)
            if len(tab) < 8 * n:
                return None
            text_start = struct.unpack(">I", tab[8:12])[0]
            # PalmDB 的记录项没有长度字段，末条记录一直延到文件尾
            end = size
            if not (0 < text_start < end <= size):
                return None
            f.seek(text_start)
            text = f.read(end - text_start)
    except (OSError, struct.error):
        return None

    text = text.rstrip(b"\x00")
    if text.endswith(EOF_MARK):          # _split_records 给末条记录补的结束标记
        text = text[:-len(EOF_MARK)]
    if len(text) <= HEAD_LEN or not text.endswith(TAIL):
        return None

    vals = re.findall(rb"filepos=(\d{%d})" % FILEPOS_W, text[:GUIDE_SCAN])
    if not vals:
        return None
    toc_pos = int(vals[0])               # guide 首条引用 = 目录页起点 = 旧头长度
    if not (0 < toc_pos < len(text) - len(TAIL)):
        return None

    pos, offs = toc_pos, []
    if text.startswith(TOC_HEAD, pos):   # 目录页标题不属于条目
        pos += len(TOC_HEAD)
    while True:
        m = _ITEM_RX.match(text, pos)
        if not m:
            break
        offs.append(int(m.group(1)))
        pos = m.end()
    body_start = pos
    if not offs or body_start >= len(text) - len(TAIL):
        return None

    body = text[body_start:len(text) - len(TAIL)]
    rel = [o - body_start for o in offs]
    if rel[0] != 0 or any(a > b for a, b in zip(rel, rel[1:])):
        return None
    return body, rel, toc_pos


def mobile_chapters(path):
    """旧文件里已有多少章（不用 warm 状态，直接问文件）。"""
    info = _read(path)
    return len(info[1]) if info else 0


# ---------------------------------------------------------------- 组装
def build_mobi_file(path, book_id, title, author, chapters, lang_name="zh"):
    """写出 MOBI6 文件。

    chapters 可迭代，元素为 dict：
        {"title": 章节标题, "html": 内部 HTML 字节}  或  {"title": 标题, "text": 纯文本}
    返回 (章节数, 文件字节数)。
    """
    chapter_list = []
    for ch in chapters:
        t = ch.get("title") or ""
        body = ch.get("html")
        if body is None:
            body = chapter_html(t, ch.get("text") or "")
        chapter_list.append((t, body))
    if not chapter_list:
        raise ValueError("没有章节可打包")

    titles = [t for t, _ in chapter_list]
    body_start = HEAD_LEN + len(TOC_HEAD) + sum(_item_len(t) for t in titles)
    back = BACK_TPL % HEAD_LEN

    parts, offsets, pos = [], [], body_start
    for _t, body in chapter_list:
        chunk = PAGEBREAK + body + b"\n" + back
        offsets.append(pos)
        pos += len(chunk)
        parts.append(chunk)

    toc = _toc_page(titles, offsets)
    if len(toc) != body_start - HEAD_LEN:
        raise ValueError("目录页长度与预算不符")
    text = _guide(HEAD_LEN, body_start) + toc + b"".join(parts) + TAIL
    return len(chapter_list), _write(path, book_id, title, author, text, lang_name)


def append_mobi_file(path, book_id, title, author, titles, start, bodies, lang_name="zh"):
    """在旧 MOBI 后面接新章：旧正文直接复用，不重新取、不重新排版。

    titles  全量章节标题；start 旧文件已有章数；bodies 只给 start 之后的正文。
    旧文件章数对不上（或格式不认识）时返回 None，调用方改走全量重建。
    """
    old = _read(path)
    if not old:
        return None
    old_body, rel, old_head = old
    if len(rel) != start or start >= len(titles):
        return None
    if old_head != HEAD_LEN:
        # 旧版 guide 短一些，正文里「返回目录」指向旧页首；换成新页首即可，
        # 这些数字只可能是 back 链接（章节偏移都在几万以上，不会撞上）
        old_body = old_body.replace(b"filepos=%010d" % old_head,
                                    b"filepos=%010d" % HEAD_LEN)

    area = len(TOC_HEAD) + sum(_item_len(t) for t in titles)
    body_start = HEAD_LEN + area
    back = BACK_TPL % HEAD_LEN

    offsets = [body_start + r for r in rel]
    pos = body_start + len(old_body)
    chunks = []
    for i, body in enumerate(bodies, start):
        chunk = PAGEBREAK + body + b"\n" + back
        offsets.append(pos)
        pos += len(chunk)
        chunks.append(chunk)
    if len(offsets) != len(titles):
        return None

    toc = _toc_page(titles, offsets)
    if len(toc) != area:
        return None
    text = _guide(HEAD_LEN, body_start) + toc + old_body + b"".join(chunks) + TAIL
    return len(titles), _write(path, book_id, title, author, text, lang_name)
