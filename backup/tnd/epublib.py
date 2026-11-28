# -*- coding: utf-8 -*-
"""把若干章拼成一个 EPUB2 文件（纯标准库）。

只做 Kindle/KOReader 需要的最小合规集合：
  mimetype(store) + META-INF/container.xml + content.opf + toc.ncx + 每章 xhtml

两种写入方式：
  build_epub_file  全量打包，直接写盘；为 opf/ncx 预留「固定槽位」
  append_epub      原地追加：旧章节数据一个字节都不动，只在文件尾部接上新章，
                   opf/ncx 写回各自槽位，因此几乎不产生填充垃圾

槽位（slot）说明
  ZIP 的中央目录在文件末尾，条目数据之间允许存在任意字节（读取器按索引 offset 定位）。
  于是 opf/ncx 写完后可以跟一段 0 填充，作为「下次原地改写」的空间：新版本只要不超出
  槽位，就 seek 回去覆盖，长度变短的部分继续保持填充。槽位坐标存在 EOCD 的 comment 里，
  跟着文件走；文件被别的工具改过（坐标对不上）就自动放弃、改在末尾重新分配一个槽。
"""
import io
import json
import os
import time
import zipfile
import zlib

CSS = """body{font-family:serif;line-height:1.7;margin:0;padding:0;}
h1{font-size:1.25em;line-height:1.5;margin:0.8em 0 0.6em 0;text-align:center;}
p{text-indent:2em;margin:0 0 0.7em 0;}
"""

MIMETYPE = "application/epub+zip"
CONTAINER = ('<?xml version="1.0" encoding="utf-8"?>\n'
             '<container version="1.0" '
             'xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
             '<rootfiles><rootfile full-path="OEBPS/content.opf" '
             'media-type="application/oebps-package+xml"/></rootfiles></container>')
OPF = "OEBPS/content.opf"
NCX = "OEBPS/toc.ncx"
MASK_SLOT = b"TNDSLOT1 "
SLOT_FACTOR = 1.6
SLOT_MIN = 4096


def _xhtml_escape(text):
    return (text.replace("&", "&amp;").replace("<", "&lt;")
                .replace(">", "&gt;").replace('"', "&quot;"))


def _chapter_xhtml(title, body_text, book_title=""):
    paras = []
    for line in body_text.split("\n"):
        line = line.strip()
        if line:
            paras.append("<p>%s</p>" % _xhtml_escape(line))
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<!DOCTYPE html>\n'
        '<html xmlns="http://www.w3.org/1999/xhtml"><head>'
        '<meta http-equiv="Content-Type" content="text/html; charset=utf-8"/>'
        '<title>%s</title>'
        '<link rel="stylesheet" type="text/css" href="style.css"/>'
        '</head><body><h1>%s</h1>\n%s\n</body></html>'
        % (_xhtml_escape(title), _xhtml_escape(title), "\n".join(paras))
    )


def chapter_bytes(title, text, book_title=""):
    """单章 xhtml 字节。正文不变时可缓存复用，重打包上千章时省掉大量转义与拼接。"""
    return _chapter_xhtml(title, text, book_title).encode("utf-8")


def _label(book_title, first_title):
    # dc:title 只写书名本身，不要再拼接首章标题；否则 KOReader/图书馆会把
    # "书名（第1章）" 当成完整书名显示。
    return book_title or "未命名"


def _spine_parts(titles):
    """按章节顺序生成 manifest / spine / navPoints 三段 XML。"""
    manifest, spine, navpoints = [], [], []
    for i, t in enumerate(titles, 1):
        name = "chap_%04d.xhtml" % i
        cid = "c%04d" % i
        manifest.append('<item id="%s" href="%s" media-type="application/xhtml+xml"/>'
                        % (cid, name))
        spine.append('<itemref idref="%s"/>' % cid)
        navpoints.append(
            '<navPoint id="np%d" playOrder="%d"><navLabel><text>%s</text></navLabel>'
            '<content src="%s"/></navPoint>'
            % (i, i, _xhtml_escape(t), name))
    return "".join(manifest), "".join(spine), "".join(navpoints)


def _opf_xml(uid, now, label, author, manifest, spine):
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" '
        'unique-identifier="BookId">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:opf="http://www.idpf.org/2007/opf">'
        '<dc:title>%s</dc:title>'
        '<dc:language>zh-CN</dc:language>'
        '<dc:creator opf:role="aut">%s</dc:creator>'
        '<dc:identifier id="BookId">%s</dc:identifier>'
        '<dc:date>%s</dc:date>'
        '<meta name="cover" content=""/>'
        '</metadata>'
        '<manifest>'
        '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
        '<item id="css" href="style.css" media-type="text/css"/>'
        '%s</manifest>'
        '<spine toc="ncx">%s</spine>'
        '</package>'
        % (_xhtml_escape(label), _xhtml_escape(author or ""), uid, now,
           manifest, spine)
    )


def _ncx_xml(uid, label, navpoints):
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<!DOCTYPE ncx PUBLIC "-//NISO//DTD ncx 2005-1//EN" '
        '"http://www.niso.org/schemas/ncx/ncx-1.dtd">\n'
        '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">'
        '<head><meta name="dtb:uid" content="%s"/>'
        '<meta name="dtb:depth" content="1"/>'
        '<meta name="dtb:totalPageCount" content="0"/>'
        '<meta name="dtb:maxPageNumber" content="0"/></head>'
        '<docTitle><text>%s</text></docTitle>'
        '<navMap>%s</navMap></ncx>'
        % (uid, _xhtml_escape(label), navpoints)
    )


def _write_head(zf):
    """mimetype 必须是第一个条目且不压缩，否则部分阅读器不认。"""
    info = zipfile.ZipInfo("mimetype", date_time=time.localtime()[:6])
    info.compress_type = zipfile.ZIP_STORED
    zf.writestr(info, MIMETYPE)
    zf.writestr("META-INF/container.xml", CONTAINER)
    zf.writestr("OEBPS/style.css", CSS)


# ---------------------------------------------------------------- 槽位
def _slot_size(n):
    return max(SLOT_MIN, int(n * SLOT_FACTOR) + 2048)


def _read_slots(zf):
    c = zf.comment or b""
    if not c.startswith(MASK_SLOT):
        return {}
    try:
        obj = json.loads(c[len(MASK_SLOT):].decode("utf-8"))
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def _set_slots(zf, slots):
    zf.comment = MASK_SLOT + json.dumps(slots).encode("utf-8")


def _write_slot(zf, name, data, off, size):
    """把 name 的数据原地写进 [off, off+size)，不足处用 0 填充。放不下返回 False。"""
    zi = zipfile.ZipInfo(name, date_time=time.localtime()[:6])
    zi.compress_type = zipfile.ZIP_STORED
    zi.header_offset = off
    zi.file_size = len(data)
    zi.compress_size = len(data)
    zi.CRC = zlib.crc32(data) & 0xFFFFFFFF
    header = zi.FileHeader()
    need = len(header) + len(data)
    if need > size:
        return False
    fp = zf.fp
    fp.seek(off)
    fp.write(header)
    fp.write(data)
    if need < size:
        fp.write(b"\x00" * (size - need))
    zf.filelist = [z for z in zf.filelist if z.filename != name]
    zf.filelist.append(zi)
    zf.NameToInfo[name] = zi
    return True


def _slot_usable(zf, name, slot):
    """槽位坐标还对不对得上（文件被别的工具改过就会失效）。"""
    try:
        off, size = int(slot[0]), int(slot[1])
    except Exception:
        return False
    if off <= 0 or size <= 0 or off + size > zf.start_dir:
        return False
    try:
        return zf.getinfo(name).header_offset == off
    except KeyError:
        return False


def _place(zf, slots, name, data):
    """优先进原槽位，放不下就在数据末尾新开一个更大的槽。"""
    slot = slots.get(name)
    if slot and _slot_usable(zf, name, slot):
        if _write_slot(zf, name, data, int(slot[0]), int(slot[1])):
            return False
    zf.fp.seek(zf.start_dir)
    off = zf.fp.tell()
    size = _slot_size(len(data))
    _write_slot(zf, name, data, off, size)
    zf.start_dir = zf.fp.tell()
    slots[name] = [off, size]
    return True


# ---------------------------------------------------------------- 全量打包
def _build_into(zf, book_id, book_title, author, chapters, uid):
    it = iter(chapters)
    first = next(it, None)
    if first is None:
        raise ValueError("没有章节可打包")
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    label = _label(book_title, first["title"])

    _write_head(zf)
    titles = []

    def _iter_all():
        yield first
        for c in it:
            yield c

    for i, ch in enumerate(_iter_all(), 1):
        titles.append(ch["title"])
        zf.writestr("OEBPS/chap_%04d.xhtml" % i,
                    ch.get("xhtml") if ch.get("xhtml") is not None
                    else _chapter_xhtml(ch["title"], ch["text"], book_title))

    manifest, spine, navpoints = _spine_parts(titles)
    opf = _opf_xml(uid, now, label, author, manifest, spine).encode("utf-8")
    ncx = _ncx_xml(uid, label, navpoints).encode("utf-8")
    slots = {}
    for name, data in ((OPF, opf), (NCX, ncx)):
        _place(zf, slots, name, data)
    _set_slots(zf, slots)
    return len(titles)


def build_epub(book_id, book_title, author, chapters, uid=None):
    """全量打包到内存，返回 EPUB 字节（带槽位标记，便于后续原地追加）。"""
    if not uid:
        uid = "urn:tnd:%s:%d" % (book_id, int(time.time()))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:
        _build_into(zf, book_id, book_title, author, chapters, uid)
    return buf.getvalue()


def build_epub_file(path, book_id, book_title, author, chapters, uid=None):
    """全量打包直接写盘（章节生成器不会被整本读进内存），返回打包章数。"""
    if not uid:
        uid = "urn:tnd:%s:%d" % (book_id, int(time.time()))
    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as zf:
        n = _build_into(zf, book_id, book_title, author, chapters, uid)
    return n


# ---------------------------------------------------------------- 原地追加
def append_epub(path, book_id, book_title, author, titles, added, uid=None):
    """在已有 EPUB 尾部追加新章，opf/ncx 写回槽位。

    path    已存在的 EPUB
    titles  全书（1..total）章节标题，用来重建目录与 spine
    added   [(下标0, xhtml 字节), ...]，只包含比已打包章节更新的那几章

    新章节数据写在「旧索引」所在位置，新索引紧接其后写到文件末尾，旧索引被完全覆盖，
    所以追加只让文件增长「新增正文的字节数」，不会像重打包那样多出一份目录。
    """
    if not added:
        raise ValueError("没有新增章节")
    with zipfile.ZipFile(path, "a", zipfile.ZIP_STORED) as zf:
        slots = _read_slots(zf)
        if not uid:
            uid = _uid_of(zf, book_id)
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        label = _label(book_title, titles[0] if titles else "")

        for idx0, body in added:
            zf.writestr("OEBPS/chap_%04d.xhtml" % (idx0 + 1), body)

        manifest, spine, navpoints = _spine_parts(titles)
        opf = _opf_xml(uid, now, label, author, manifest, spine).encode("utf-8")
        ncx = _ncx_xml(uid, label, navpoints).encode("utf-8")

        for name, data in ((OPF, opf), (NCX, ncx)):
            _place(zf, slots, name, data)
        _set_slots(zf, slots)
    return path


def _uid_of(zf, book_id):
    try:
        opf = zf.read(OPF).decode("utf-8", "replace")
        i = opf.find('<dc:identifier id="BookId">')
        if i >= 0:
            j = opf.find("</dc:identifier>", i)
            val = opf[i + len('<dc:identifier id="BookId">'):j].strip()
            if val:
                return val
    except Exception:
        pass
    return "urn:tnd:%s" % book_id


def payload_bytes(path):
    """有效载荷 ≈ 各条目头 + 数据。和文件实际大小一比就知道攒了多少废弃字节。"""
    try:
        with zipfile.ZipFile(path) as z:
            return sum(z.getinfo(n).compress_size + 78 for n in z.namelist())
    except Exception:
        return 0


def chapter_count(path):
    """已打包的章节数（按 chap_NNNN.xhtml 计）。"""
    try:
        with zipfile.ZipFile(path) as z:
            return sum(1 for n in z.namelist()
                       if n.startswith("OEBPS/chap_") and n.endswith(".xhtml"))
    except Exception:
        return 0


def slot_report(path):
    """调试用：返回 {条目名: [offset, size]}，没有槽位返回空字典。"""
    try:
        with zipfile.ZipFile(path) as z:
            return _read_slots(z)
    except Exception:
        return {}


def size_of(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0
