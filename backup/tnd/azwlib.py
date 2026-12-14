# -*- coding: utf-8 -*-
"""最小 KF8（AZW3）写入器（纯标准库，Kindle 原生阅读器可读）。

Kindle 原生系统认 AZW/AZW3/MOBI/TXT/PDF。AZW3 = KF8：一个 PalmDB 容器里装
MOBI8 头 + EXTH + 正文流（flow）+ 索引表（skeleton / fragment / NCX 目录）。
结构参照 calibre writer8（GPLv3）与 KindleUnpack / MobileRead 的格式文档写出来，
但只保留小说需要的部分：单一 HTML 骨架、每章一个 fragment、两级 NCX 目录。

    PalmDB 头
    record0       PalmDOC(16) + MOBI 头(264) + EXTH + 书名
    正文记录       palm-doc 压缩的 flow 串（4096 字节一条，多字节字符不跨条）
    SKEL 索引      骨架表（每卷 1 个文本骨架）
    DIV 索引       片段表（每章 1 个片段，插入点 + 选择器）
    NCX 索引       目录（每章一条，offset/length/label/pos_fid）
    CNCX 记录      索引里用到的字符串表
    FDST           flow 边界表（flow 0 = 正文流）
    FLIS / FCIS
    EOF 记录

读 Kindle 侧的 KF8 很挑剔：索引里每个字段是用 TAGX 位掩码"控制字节"编码的一组
变长整数。这里按 calibre 的做法逐字段生成，字段顺序不能动（Kindle 自己按表解）。
"""
import os
import re
import struct
import time
import zlib

RECORD_SIZE = 4096
NULL_INDEX = 0xFFFFFFFF
MOBI_HEADER_LENGTH = 264
EXTH_FLAGS = 0x50
LOCALE_ZH = 0x0804
ANCHOR_PREFIX = "k"

FLIS = (b"FLIS\0\0\0\x08\0\x41\0\0\0\0\0\0\xff\xff\xff\xff\0\x01\0\x03"
        b"\0\0\0\x03\0\0\0\x01" + b"\xff" * 4)


# ---------------------------------------------------------------- 基础编码
def _align_block(raw, multiple=4, pad=b"\0"):
    extra = len(raw) % multiple
    if extra == 0:
        return raw
    return raw + pad * (multiple - extra)


def _encint(value):
    """MOBI 变长整数：大端、每字节 7 位，首字节最高位为 1。"""
    if value < 0:
        raise ValueError("negative value")
    byts = bytearray()
    while True:
        b = value & 0x7F
        value >>= 7
        byts.append(b)
        if value == 0:
            break
    byts[0] |= 0x80
    byts.reverse()
    return bytes(byts)


def _encint_back(value):
    """反向编码的 MOBI 变长整数：大端、每字节 7 位，最后一个字节最高位为 1。

    TBS 尾字节序列与它的长度前缀都是这种「从尾部读」的编码（calibre 的
    encint(forward=False) / decint(forward=False)）。"""
    if value < 0:
        raise ValueError("negative value")
    byts = bytearray()
    while True:
        b = value & 0x7F
        value >>= 7
        byts.append(b)
        if value == 0:
            break
    byts[-1] |= 0x80
    byts.reverse()
    return bytes(byts)


def _encint_back_dec_len(value):
    return len(_encint_back(value))


def _to_base(num, base=32, min_digits=0):
    digits = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    if num == 0:
        return "0" * min_digits or "0"
    ans = []
    while num:
        ans.append(digits[num % base])
        num //= base
    if len(ans) < min_digits:
        ans.extend("0" * (min_digits - len(ans)))
    ans.reverse()
    return "".join(ans)


def _to_ref(n):
    """索引记录号用 4 位 base32。"""
    return _to_base(n, 32, 4)


def _esc(text):
    return (text.replace("&", "&amp;").replace("<", "&lt;")
                .replace(">", "&gt;"))


# ---------------------------------------------------------------- PalmDOC 压缩
def _palmdoc_compress(data):
    """PalmDOC 压缩（与 calibre py_compress_doc 一致）。"""
    out = bytearray()
    i = 0
    n = len(data)
    while i < n:
        if i > 10 and (n - i) > 10:
            chunk = b""
            match = -1
            for j in range(10, 2, -1):
                chunk = data[i:i + j]
                try:
                    match = data.rindex(chunk, 0, i)
                except ValueError:
                    continue
                if (i - match) <= 2047:
                    break
                match = -1
            if match >= 0:
                m = i - match
                ln = len(chunk)
                code = 0x8000 + ((m << 3) & 0x3FF8) + (ln - 3)
                out += struct.pack(">H", code)
                i += ln
                continue
        ch = data[i]
        i += 1
        if ch == 0x20 and i < n:
            nch = data[i]
            if 0x40 <= nch < 0x80:
                out.append(nch ^ 0x80)
                i += 1
                continue
        if ch == 0 or (8 < ch < 0x80):
            out.append(ch)
        else:
            j = i - 1
            seq = [ch]
            while j + 1 < n and len(seq) < 8:
                c2 = data[j + 1]
                if c2 == 0 or (8 < c2 < 0x80):
                    break
                seq.append(c2)
                j += 1
            out.append(len(seq))
            out.extend(seq)
            i = j + 1
    return bytes(out)


def _split_text_records(text):
    """按 4096 字节切正文记录，不切断 UTF-8 多字节字符。

    返回 (records, overlaps)：每条记录后附的 overlap 是下一条记录开头为了补全
    被截断字符而重复的字节（KF8 的 extra_data_flags=1 要求）。
    """
    records, overlaps = [], []
    pos, n = 0, len(text)
    while pos < n:
        end = min(pos + RECORD_SIZE, n)
        if end < n:
            # 若 end 落在多字节字符中间，向前退到字符边界
            e = end
            while e > pos and (text[e] & 0xC0) == 0x80:
                e -= 1
            if e > pos:
                end = e
        rec = text[pos:end]
        pos = end
        # overlap: 下一条记录开头要补齐本条没能包含完的字符
        ov = b""
        if pos < n and pos > 0:
            # 从 pos 往前找字符起始，看该字符是否被截断
            s = pos
            while s > 0 and (text[s] & 0xC0) == 0x80:
                s -= 1
            if s < pos:
                # 字符起始在 s，但完整字符可能跨到 pos 之后
                ov = text[pos:pos + 4]
        records.append(rec)
        overlaps.append(ov)
    if not records:
        records, overlaps = [b""], [b""]
    return records, overlaps


# ---------------------------------------------------------------- 索引表 (INDX)
# 字段：(名字, 编号, 每项值个数, 位掩码, 是否结束标记)
_MASK_SHIFT = {1: 0, 2: 1, 3: 0, 4: 2, 8: 3, 12: 2, 16: 4, 32: 5, 48: 4, 64: 6, 128: 7, 192: 6}
_END_TAG = ("eof", 0, 0, 0, 1)

SKEL_TAGS = (("chunk_count", 1, 1, 3, 0), ("geometry", 6, 2, 12, 0), _END_TAG)
DIV_TAGS = (("cncx_offset", 2, 1, 1, 0), ("file_number", 3, 1, 2, 0),
            ("sequence_number", 4, 1, 4, 0), ("geometry", 6, 2, 8, 0), _END_TAG)
NCX_TAGS = (("offset", 1, 1, 1, 0), ("length", 2, 1, 2, 0), ("label", 3, 1, 4, 0),
            ("depth", 4, 1, 8, 0), ("parent", 21, 1, 16, 0),
            ("first_child", 22, 1, 32, 0), ("last_child", 23, 1, 64, 0),
            ("pos_fid", 6, 2, 128, 0), _END_TAG)
GUIDE_TAGS = (("title", 1, 1, 1, 0), ("pos_fid", 6, 2, 2, 0), _END_TAG)


class _CNCX(object):
    """索引字符串表：每条 <vwi 长度><utf8>，每 64KB 一条记录。"""

    MAX_STRING = 500

    def __init__(self, strings):
        self.strings = {}
        self.records = []
        buf = bytearray()
        offset = 0
        limit = 0x10000 - 1024
        seen = {}
        for s in strings:
            if s in seen:
                self.strings[s] = seen[s]
                continue
            utf8 = s[:self.MAX_STRING].encode("utf-8")
            raw = _encint(len(utf8)) + utf8
            if len(buf) + len(raw) > limit:
                self.records.append(_align_block(bytes(buf)))
                buf = bytearray()
                offset = len(self.records) * 0x10000
            buf += raw
            seen[s] = offset
            self.strings[s] = offset
            offset += len(raw)
        if buf:
            self.records.append(_align_block(bytes(buf)))

    def __getitem__(self, key):
        return self.strings[key]

    def __len__(self):
        return len(self.records)


class _IndexHeader(object):
    """索引头记录（INDX ... TAGX ... geometry ... IDXT）。"""
    HEADER_LENGTH = 192

    @staticmethod
    def build(num_entries, num_records, num_cncx, tagx, geometry, idxt):
        buf = bytearray(b"INDX")
        buf += struct.pack(">I", _IndexHeader.HEADER_LENGTH)   # header length
        buf += b"\0" * 8
        buf += struct.pack(">I", 2)                    # index type (calibre/kindlegen 写 2)
        buf += struct.pack(">I", _IndexHeader.HEADER_LENGTH + len(tagx) + len(geometry))  # IDXT offset
        buf += struct.pack(">I", num_records)          # 索引记录条数（不含头记录）
        buf += struct.pack(">I", 65001)                # utf-8
        buf += struct.pack(">I", NULL_INDEX)
        buf += struct.pack(">I", num_entries)
        buf += struct.pack(">I", 0)                    # ORDT offset
        buf += struct.pack(">I", 0)                    # LIGT offset
        buf += struct.pack(">I", 0)                    # num ORDT/LIGT
        buf += struct.pack(">I", num_cncx)
        buf += b"\0" * 124
        buf += struct.pack(">I", _IndexHeader.HEADER_LENGTH)  # TAGX offset
        buf += b"\0" * 8
        assert len(buf) == _IndexHeader.HEADER_LENGTH
        return bytes(buf) + tagx + geometry + idxt


def _build_index(tag_types, entries, cncx):
    """生成一组索引记录（头记录 + 若干数据记录 + CNCX 记录）。

    entries: [(键字符串, {字段名: 值})]；值可为 int（单值）或 tuple（多值）。
    """
    control_count = 1
    # TAGX
    tagx = bytearray(b"TAGX")
    byts = bytearray()
    for (_n, number, vpe, mask, endflag) in tag_types:
        byts.append(number & 0xFF)
        byts.append(vpe & 0xFF)
        byts.append(mask & 0xFF)
        byts.append(endflag & 0xFF)
    tagx += struct.pack(">II", 12 + len(byts), control_count)
    tagx += byts
    tagx = _align_block(bytes(tagx))

    # 每条目的控制字节
    def control_bytes_for(tags):
        ans = 0
        for (name, number, vpe, mask, endflag) in tag_types:
            if endflag == 1:
                break
            tv = tags.get(name)
            if tv is None:
                continue
            nvals = 1 if isinstance(tv, int) else len(tv)
            nentries = nvals // vpe
            ans |= mask & (nentries << _MASK_SHIFT[mask])
        return ans

    RECORD_LIMIT = 0x10000 - _IndexHeader.HEADER_LENGTH - 1048
    blocks = [bytearray()]
    idxts = [bytearray()]
    counts = [0]
    last_keys = [""]

    for key, tags in entries:
        kbytes = key.encode("utf-8")
        raw = bytearray()
        raw.append(len(kbytes))
        raw += kbytes
        raw.append(control_bytes_for(tags))
        for (name, number, vpe, mask, endflag) in tag_types:
            if endflag == 1:
                continue
            v = tags.get(name)
            if v is None:
                continue
            vals = (v,) if isinstance(v, int) else v
            for val in vals:
                raw += _encint(val)
        if len(blocks[-1]) + len(idxts[-1]) + len(raw) + 2 > RECORD_LIMIT:
            blocks.append(bytearray())
            idxts.append(bytearray())
            counts.append(0)
            last_keys.append("")
        idxts[-1] += struct.pack(">H", _IndexHeader.HEADER_LENGTH + len(blocks[-1]))
        blocks[-1] += raw
        counts[-1] += 1
        last_keys[-1] = key

    records = []
    for blk, idxt, cnt in zip(blocks, idxts, counts):
        blk = _align_block(bytes(blk))
        idxt = _align_block(b"IDXT" + bytes(idxt))
        hdr = bytearray(b"INDX")
        hdr += struct.pack(">I", _IndexHeader.HEADER_LENGTH)
        hdr += b"\0" * 4
        hdr += struct.pack(">I", 1)             # record type 1 = index record
        hdr += b"\0" * 4
        hdr += struct.pack(">I", _IndexHeader.HEADER_LENGTH + len(blk))  # IDXT offset
        hdr += struct.pack(">I", cnt)
        hdr += b"\xff" * 8
        hdr += b"\0" * 156
        records.append(bytes(hdr) + blk + idxt)

    # geometry：每条索引记录的最后 key + 条目数；跟着一个 IDXT 表指向这些条目
    geo = bytearray()
    idxt_geo = bytearray(b"IDXT")
    pos = _IndexHeader.HEADER_LENGTH + len(tagx)
    for lk, cnt in zip(last_keys, counts):
        lb = lk.encode("utf-8")
        idxt_geo += struct.pack(">H", pos)
        geo.append(len(lb))
        geo += lb
        geo += struct.pack(">H", cnt)
        pos += 1 + len(lb) + 2
    geo = _align_block(bytes(geo))
    idxt_geo = _align_block(bytes(idxt_geo))

    header = _IndexHeader.build(sum(counts), len(records), len(cncx), tagx, geo, idxt_geo)
    return [header] + records + list(cncx.records)


# ---------------------------------------------------------------- 文件写出
def _palmdb(title_ascii, record_count, offsets_backup=None):
    head = bytearray()
    nb = title_ascii.encode("ascii", "ignore")[:31]
    if not nb:
        nb = b"TNDBOOK"
    head += nb + b"\0" * (32 - len(nb))
    head += struct.pack(">HH", 0, 0)
    ts = int(time.time()) & 0xFFFFFFFF
    head += struct.pack(">III", ts, ts, 0)
    head += struct.pack(">III", 0, 0, 0)
    head += b"BOOKMOBI"
    head += struct.pack(">IIH", 2 * record_count - 1, 0, record_count)
    return bytes(head)


def _exth(title, author, uid_bytes, extra=None):
    """EXTH 块。extra: [(code, int|bytes)]"""
    pairs = [(100, (author or "未知").encode("utf-8")),
             (503, title.encode("utf-8")),
             (105, title.encode("utf-8")),
             (524, b"zh"),
             (501, b"EBOK")]
    if extra:
        pairs += list(extra)
    out = bytearray()
    for code, val in pairs:
        if isinstance(val, bytes):
            data = val
        else:
            data = struct.pack(">I", val)
        out += struct.pack(">II", code, len(data) + 8) + data
    body = bytes(out)
    trail = len(body) % 4
    pad = b"\0" * ((4 - trail) if trail else 0)
    return b"EXTH" + struct.pack(">II", len(body) + 12, len(pairs)) + body + pad




class _Rec0(object):
    """record0 = PalmDOC(16) + MOBI 头(264) 的布局。

    偏移按 record0 起点算（与 calibre reader 的 headers.py 读法一致）。
    """

    @staticmethod
    def build(text_length, n_text_records, uid, *, first_non_text, title_offset,
              title_len, fdst_rec, fdst_count, fcis_rec, flis_rec,
              extra_data_flags, chunk_idx, skel_idx, ncx_idx, guide_idx):
        rec = bytearray(16 + MOBI_HEADER_LENGTH)
        # PalmDOC 头（16 字节）
        struct.pack_into(">HHIHHHH", rec, 0, 2, 0, text_length, n_text_records,
                         RECORD_SIZE, 0, 0)
        m = 16   # MOBI 头起点
        rec[m:m + 4] = b"MOBI"
        struct.pack_into(">I", rec, m + 0x04, MOBI_HEADER_LENGTH)  # 头部长度
        struct.pack_into(">I", rec, m + 0x08, 2)                   # 书类型
        struct.pack_into(">I", rec, m + 0x0C, 65001)               # UTF-8
        struct.pack_into(">I", rec, m + 0x10, uid & 0xFFFFFFFF)    # uid
        struct.pack_into(">I", rec, m + 0x14, 8)                   # 文件版本 = 8 (KF8)
        for k in range(0x18, 0x50, 4):                             # orth/infl/extra0..7
            struct.pack_into(">I", rec, m + k, NULL_INDEX)
        struct.pack_into(">I", rec, m + 0x40, first_non_text)      # 第一条非正文记录
        struct.pack_into(">I", rec, m + 0x44, title_offset)        # 书名偏移（相对 record0）
        struct.pack_into(">I", rec, m + 0x48, title_len)           # 书名字节数
        struct.pack_into(">I", rec, m + 0x4C, LOCALE_ZH)           # 语言
        struct.pack_into(">I", rec, m + 0x50, 0)                   # in_lang
        struct.pack_into(">I", rec, m + 0x54, 0)                   # out_lang
        struct.pack_into(">I", rec, m + 0x58, 8)                   # 最低版本
        struct.pack_into(">I", rec, m + 0x5C, NULL_INDEX)          # 第一个资源记录
        # 0x60..0x6C huff（全零）
        struct.pack_into(">I", rec, m + 0x70, EXTH_FLAGS)          # EXTH 标志
        struct.pack_into(">I", rec, m + 0x94, NULL_INDEX)          # unknown index
        struct.pack_into(">I", rec, m + 0x98, NULL_INDEX)          # DRM offset
        struct.pack_into(">I", rec, m + 0xB0, fdst_rec)            # FDST 记录
        struct.pack_into(">I", rec, m + 0xB4, fdst_count)          # FDST 条数
        struct.pack_into(">I", rec, m + 0xB8, fcis_rec)            # FCIS 记录
        struct.pack_into(">I", rec, m + 0xBC, 1)                   # FCIS 条数
        struct.pack_into(">I", rec, m + 0xC0, flis_rec)            # FLIS 记录
        struct.pack_into(">I", rec, m + 0xC4, 1)                   # FLIS 条数
        struct.pack_into(">I", rec, m + 0xD0, NULL_INDEX)          # srcs 记录
        struct.pack_into(">I", rec, m + 0xD4, 0)                   # srcs 数
        struct.pack_into(">I", rec, m + 0xD8, NULL_INDEX)          # unknown4（calibre 填 NULL）
        struct.pack_into(">I", rec, m + 0xDC, NULL_INDEX)          # unknown4（calibre 填 NULL）
        struct.pack_into(">I", rec, m + 0xE0, extra_data_flags)    # extra data flags
        struct.pack_into(">I", rec, m + 0xE4, ncx_idx)             # NCX 目录索引
        struct.pack_into(">I", rec, m + 0xE8, chunk_idx)           # DIV/chunk 索引
        struct.pack_into(">I", rec, m + 0xEC, skel_idx)            # 骨架索引
        struct.pack_into(">I", rec, m + 0xF0, NULL_INDEX)          # datp
        struct.pack_into(">I", rec, m + 0xF4, guide_idx)           # oth/guide 索引
        struct.pack_into(">I", rec, m + 0xF8, NULL_INDEX)          # unknown5（calibre 填 NULL）
        struct.pack_into(">I", rec, m + 0xFC, 0)                   # unknown6
        struct.pack_into(">I", rec, m + 0x100, NULL_INDEX)         # unknown7（calibre 填 NULL）
        struct.pack_into(">I", rec, m + 0x104, 0)                  # unknown8
        return bytes(rec)


def _fdst_record(flow_sizes):
    entries = []
    start = 0
    for sz in flow_sizes:
        entries.append((start, start + sz))
        start += sz
    body = b"FDST" + struct.pack(">II", 12, len(entries))
    for a, b in entries:
        body += struct.pack(">II", a, b)
    return body


def _fcis(text_length):
    fcis = b"FCIS\x00\x00\x00\x14\x00\x00\x00\x10\x00\x00\x00\x02\x00\x00\x00\x00"
    fcis += struct.pack(">I", text_length)
    fcis += b"\x00\x00\x00\x00\x00\x00\x00\x28\x00\x00\x00\x00\x00\x00\x00"
    fcis += b"\x28\x00\x00\x00\x08\x00\x01\x00\x01\x00\x00\x00\x00"
    return fcis


def _split_body_chunks(body, max_size):
    """把 body 内容按 ~max_size 字节在标签边界切成若干 chunk（boko 的算法）。

    Kindle 渲染器对超过 8192 字节的 chunk 会卡死，所以必须在"闭合标签 /
    自闭合标签"边界处切，保证每个 chunk <= max_size（除非单个元素本身超长）。
    """
    if not body:
        return [b""]
    chunks = []
    chunk_start = 0
    i = 0
    n = len(body)
    while i < n:
        if body[i] != 0x3C:            # '<'
            i += 1
            continue
        tag_start = i
        nxt = body[i + 1] if i + 1 < n else None
        if nxt in (0x21, 0x3F):        # '!' '?'（注释/声明/处理指令）
            j = body.find(b">", tag_start)
            i = n if j < 0 else j + 1
            continue
        is_close = (nxt == 0x2F)        # '/'
        # 找到本标签的 '>'（处理引号内 '>'）
        j = tag_start + 1
        in_quote = None
        while j < n:
            c = body[j]
            if in_quote is not None:
                if c == in_quote:
                    in_quote = None
            elif c in (0x22, 0x27):     # '"' 或 "'"
                in_quote = c
            elif c == 0x3E:             # '>'
                break
            j += 1
        if j >= n:
            break
        tag_end = j + 1
        self_closing = (j > 0 and body[j - 1] == 0x2F)
        i = tag_end
        if (is_close or self_closing) and (i - chunk_start) >= max_size:
            chunks.append(body[chunk_start:i])
            chunk_start = i
    if chunk_start < n:
        tail = body[chunk_start:]
        if chunks and len(tail) < max_size // 16:
            chunks[-1] = chunks[-1] + tail
        else:
            chunks.append(tail)
    if not chunks:
        chunks = [body]
    return chunks


def _chapter_body_html(title, text, aidfn):
    """一章的正文 HTML：<h2 aid=..>标题</h2> + <p aid=..>段落</p>，每个块元素都带 aid。

    与 kindlegen/calibre 一致：aid 是给「每个块级元素」的连续 base32 编号
    （body 是第一个），不是一章一个。Kindle 的渲染器/索引器靠它定位。
    """
    paras = []
    for line in (text or "").split("\n"):
        line = line.strip()
        if line:
            paras.append('<p aid="%s">%s</p>' % (aidfn(), _esc(line)))
    return '<h2 aid="%s">%s</h2>\n%s' % (aidfn(), _esc(title or ""), "\n".join(paras))


# ---------------------------------------------------------------- TBS（尾字节序列）
# kindlegen / calibre 在每个正文记录末尾附带一段 TBS：说明哪些 NCX 目录条目
# 起始/结束/跨越了这一条记录（Kindle 用它算进度/位置）。所有正规生成的
# KF8 都有它；Kindle 原生阅读器遇到没有 TBS 的自制文件会报"出现错误"。
# 下面是 calibre writer8/tbs.py 的移植（单层目录：depth 全 0、无父子节点）。
_TBS_TYPE = 8


class _TbsEntry(object):
    __slots__ = ("index", "start", "length", "depth", "parent",
                 "start_offset", "length_offset", "rec_len", "action")

    def __init__(self, index, start, length, depth=0, parent=None):
        self.index = index
        self.start = start          # 正文流里的绝对偏移
        self.length = length
        self.depth = depth
        self.parent = parent
        self.start_offset = None
        self.length_offset = None
        self.rec_len = None
        self.action = None

    def filled(self, start_offset, rec_len):
        e = _TbsEntry(self.index, self.start, self.length, self.depth, self.parent)
        e.start_offset = start_offset
        e.length_offset = start_offset + self.length
        e.rec_len = rec_len
        if start_offset < 0:
            e.action = "spans" if e.length_offset > rec_len else "ends"
        else:
            e.action = "starts" if e.length_offset > rec_len else "completes"
        return e


def _tbs_populate_strand(parent, entries):
    """calibre populate_strand 的单层简化：把紧随其后的连续同层兄弟并进同一 strand。"""
    ans = [parent]
    current_index = parent.index
    while True:
        sib = None
        for e in entries:
            if (e.depth == parent.depth and e.parent == parent.parent
                    and e.index == current_index + 1):
                sib = e
                break
        if sib is None:
            break
        entries.remove(sib)
        ans.append(sib)
        current_index = sib.index
    return ans


def _tbs_collect(entries, rec_lengths):
    """每条正文记录 → 与之相交的目录条目组（strands）。
    calibre collect_indexing_data + separate_strands 的单层版。"""
    data = []
    entries = sorted(entries, key=lambda e: e.start)
    rec_start = 0
    for rl in rec_lengths:
        nxt = rec_start + rl
        local = []
        for e in entries:
            if e.start >= nxt:
                break
            if e.start + e.length <= rec_start:
                continue
            local.append(e.filled(e.start - rec_start, rl))
        strands = []
        while local:
            top = local.pop(0)
            strands.append(_tbs_populate_strand(top, local))
        data.append(strands)
        rec_start += rl
    return data


def _tbs_encode_strands(strands, tbs_type=_TBS_TYPE):
    """calibre encode_strands_as_sequences（单层）+ sequences_to_bytes。"""
    ans = []           # [(index, extra_dict)]，extra: {0b1:.., 0b10:.., 0b100:.., 0b1000:..}
    last_index = None
    first_entry = None
    for strand in strands:
        for entry in strand:
            if first_entry is None:
                first_entry = entry
    for si, strand in enumerate(strands):
        entries = strand
        extra = {}
        if entries[-1].action == "spans":
            extra[0b1] = 0
        if entries[0] is first_entry:
            extra[0b10] = tbs_type
        if len(entries) > 1:
            extra[0b100] = len(entries)
        index = entries[0].index - (entries[0].parent or 0)
        if ans and si > 0:
            index = last_index - entries[0].index
            if index < 0:
                raise ValueError("negative strand index")
            extra[0b1000] = True
        last_index = entries[-1].index
        ans.append((index, extra))
    for i, seq in enumerate(ans):
        if i + 1 < len(ans) and 0b1 in seq[1] and 0b1 in ans[i + 1][1]:
            del seq[1][0b1]

    out = bytearray()
    flag_size = 3
    for val, extra in ans:
        flags = 0
        for f in extra:
            flags |= f
        v = val << flag_size
        for i in range(flag_size):
            v |= flags & (1 << i)
        out += _encint(v)
        if 0b0010 in extra:
            out += _encint(extra[0b0010])
        if 0b0100 in extra:
            out.append(extra[0b0100] & 0xFF)
        if 0b0001 in extra:
            out += _encint(extra[0b0001])
        flag_size = 4
    return bytes(out)


def _tbs_trailing(raw):
    """<data><向后编码的长度（含长度自身）>（calibre encode_trailing_data）。"""
    lsize = 1
    while True:
        enc = _encint_back(len(raw) + lsize)
        if len(enc) == lsize:
            break
        lsize += 1
    return raw + enc


def _tbs_for_records(ncx_entries, rec_lengths):
    """ncx_entries: [(index, abs_offset, length)] → 每条正文记录要追加的 TBS 字节。"""
    entries = [_TbsEntry(i, off, ln) for i, off, ln in ncx_entries]
    data = _tbs_collect(entries, rec_lengths)
    out = []
    for strands in data:
        if not strands:
            out.append(b"")
            continue
        raw = _tbs_encode_strands(strands)
        out.append(_tbs_trailing(raw))
    return out


def build_kf8_file(path, book_id, title, author, chapters, lang_name="zh"):
    """写出一个 KF8（AZW3）文件，Kindle 原生阅读器可直接打开，带章节目录。

    chapters: 可迭代，元素 dict {"title": 章节标题, "text": 纯文本}
              或 {"title": ..., "html": 内部 HTML 字节|str}
    返回 (章节数, 文件字节数)。
    """
    chapter_list = []
    for ch in chapters:
        t = ch.get("title") or ""
        body = ch.get("html")
        if body is None:
            body = ch.get("text") or ""
        if isinstance(body, bytes):
            body = body.decode("utf-8", "replace")
        chapter_list.append((t, body))
    if not chapter_list:
        raise ValueError("没有章节可打包")

    # ---- 1) 骨架 + 片段（每个块元素编 aid，按 8192 字节切 chunk）----
    # kindlegen/calibre 的做法：body 内的每个块级元素（h2/p/div…）都编一个连续的
    # base32 aid（body 是第 0 个），然后把 body 内容按 ~8192 字节在标签边界切成
    # 若干 chunk。Kindle 渲染器对超过 8192 字节的 chunk 会卡死（boko/calibre 都
    # 强制这个上限），所以我们不能"一章一个 chunk"——大章节必须拆开。
    _aid_counter = [0]

    def _next_aid():
        v = _aid_counter[0]
        _aid_counter[0] += 1
        return _to_base(v, 32, 4)      # 固定 4 位 base32，从 0000 开始

    body_aid = _next_aid()             # body 占第一个 aid "0000"

    # body 内容：每章 h2 + 段落，每个块元素一个 aid；记下每章 h2 的 aid
    body_parts = []
    chapter_anchor_aid = []            # 每章 h2 的 aid 计数值（NCX/目录用）
    for t, text in chapter_list:
        body_parts.append('<h2 aid="%s">%s</h2>' % (_next_aid(), _esc(t)))
        chapter_anchor_aid.append(_aid_counter[0] - 1)
        for line in (text or "").split("\n"):
            line = line.strip()
            if line:
                body_parts.append('<p aid="%s">%s</p>' % (_next_aid(), _esc(line)))
    body_content = "\n".join(body_parts).encode("utf-8")

    # 骨架：body aid 用上面生成的第一个 aid 值
    skel_open = ('<?xml version="1.0" encoding="UTF-8"?>\n'
                 '<html xmlns="http://www.w3.org/1999/xhtml">'
                 '<head><title>%s</title>'
                 '<link rel="stylesheet" type="text/css" href="kindle:flow:0001?mime=text/css"/>'
                 '</head><body aid="%s">' % (_esc(title), body_aid))
    skel_close = "</body></html>"
    open_bytes = skel_open.encode("utf-8")
    close_bytes = skel_close.encode("utf-8")
    skeleton = open_bytes + close_bytes
    skel_len = len(skeleton)

    # 按 ~8192 字节在 "闭合标签/自闭合标签" 边界切 chunk（boko 的 split_body_into_chunks）
    chunks = _split_body_chunks(body_content, 8192)

    # 计算每个 chunk 的 insert_pos / start_pos / flow_pos；以及每章 h2 的 aid
    # 对应到哪个 chunk + 偏移（供 NCX pos_fid 用）。
    ins = len(open_bytes)
    chunk_bytes = 0
    chunk_recs = []
    for c in chunks:
        chunk_recs.append({"raw": c, "insert_pos": ins, "start_pos": chunk_bytes,
                           "flow_pos": skel_len + chunk_bytes, "len": len(c)})
        ins += len(c)
        chunk_bytes += len(c)

    # 正文流：骨架在前，随后依次是各 chunk 字节；再加一个 CSS 流。
    flow0 = skeleton + b"".join(c["raw"] for c in chunk_recs)
    flow1 = b"body{margin:0;padding:0}\np{text-indent:2em}\n"
    full_text = flow0 + flow1
    text_length = len(full_text)

    # 每章 h2 的 aid -> (chunk 序号, chunk 内字节偏移)。用于 NCX 的 pos_fid。
    # 先建 aid -> 在 body 内容里的偏移；再映射到 chunk。
    # 简化：直接在 chunk_recs 里定位每章 h2 的 aid 文本出现位置。
    def _locate_aid(aid_hex):
        # aid_hex 是 aid 计数值（整数），转 4 位 base32
        astr = _to_base(aid_hex, 32, 4)
        pat = ('aid="%s"' % astr).encode("utf-8")
        # 扫描各 chunk 找第一个出现
        for si, c in enumerate(chunk_recs):
            off = c["raw"].find(pat)
            if off >= 0:
                return si, off
        return 0, 0

    chapter_pos = [_locate_aid(a) for a in chapter_anchor_aid]

    # ---- 2) 正文记录（PalmDOC 压缩，每条 4096，多字节字符不跨条）------
    text_records, overlaps = _split_text_records(full_text)
    records = []
    for rec, ov in zip(text_records, overlaps):
        comp = _palmdoc_compress(rec)
        records.append(comp + ov + struct.pack(">B", len(ov)))
    n_text = len(records)

    # ---- 3) FDST --------------------------------------------------------
    fdst = _fdst_record([len(flow0), len(flow1)])

    # ---- 4) SKEL 索引 ---------------------------------------------------
    skel_entries = [("SKEL%010d" % 0, {
        "chunk_count": (len(chunk_recs), len(chunk_recs)),
        "geometry": (0, skel_len, 0, skel_len),
    })]
    skel_records = _build_index(SKEL_TAGS, skel_entries, _CNCX([]))

    # ---- 5) DIV (fragment) 索引 -----------------------------------------
    # 片段选择器指向"包含该 chunk 的祖先块元素"。这里所有内容都在 body 内，
    # body aid 固定为 0000，所以所有 chunk 共用同一个选择器 P-//*[@aid='0000']
    # （boko 的做法）。这样 Kindle 渲染器能把 chunk 映射回 body 元素。
    _body_selector = "P-//*[@aid='%s']" % body_aid
    div_cncx = _CNCX([_body_selector])
    div_entries = [("%010d" % c["insert_pos"], {
        "cncx_offset": 0,             # CNCX 里唯一的字符串 _body_selector
        "file_number": 0,
        "sequence_number": i,
        "geometry": (c["start_pos"], c["len"]),   # (片段偏移, 长度)
    }) for i, c in enumerate(chunk_recs)]
    div_records = _build_index(DIV_TAGS, div_entries, div_cncx)

    # ---- 6) NCX 目录索引 ------------------------------------------------
    ncx_cncx = _CNCX([t for t, _ in chapter_list])
    width = max(2, len("%X" % (len(chapter_list) - 1)))
    # 先算每章的绝对 offset（h2 在正文流里的位置），再算 length = 到下一章的 offset
    chapter_offsets = []
    for i, (t, _) in enumerate(chapter_list):
        si, off = chapter_pos[i]
        chapter_offsets.append(skel_len + chunk_recs[si]["start_pos"] + off)
    ncx_entries = []
    for i, (t, _) in enumerate(chapter_list):
        abs_off = chapter_offsets[i]
        nxt = chapter_offsets[i + 1] if i + 1 < len(chapter_list) else (len(flow0) - 1)
        ncx_entries.append((("%0*X" % (width, i)), {
            "offset": abs_off,
            "length": max(1, nxt - abs_off),
            "label": ncx_cncx[t],
            "depth": 0,
            "pos_fid": chapter_pos[i],      # (chunk 序号, chunk 内偏移)
        }))
    ncx_records = _build_index(NCX_TAGS, ncx_entries, ncx_cncx)

    # ---- 6a) guide 索引（Go To 起点/目录引用）--------------------------------
    # kindlegen/calibre 都会写 guide；Key 是引用类型（text/toc），tag 1 是标题
    # 的 CNCX 偏移，tag 6 是 (pos, fid) 指向片段。
    guide_cncx = _CNCX(["正文", "目录"])
    guide_entries = [
        ("text", {"title": guide_cncx["正文"], "pos_fid": (0, 0)}),
        ("toc", {"title": guide_cncx["目录"], "pos_fid": (0, 0)}),
    ]
    guide_records = _build_index(GUIDE_TAGS, guide_entries, guide_cncx)

    # ---- 6b) TBS 尾字节序列：追加到每条正文记录末尾 ---------------------------
    rec_lengths = [len(r) for r in text_records]
    tbs_list = _tbs_for_records(
        [(i, ncx_entries[i][1]["offset"], ncx_entries[i][1]["length"])
         for i in range(len(ncx_entries))],
        rec_lengths)
    records = [r + t for r, t in zip(records, tbs_list)]

    # ---- 7) 记录排列 -------------------------------------------------------
    all_recs = [None]                       # 0 = record0 占位
    all_recs.extend(records)                # 1..n_text 正文
    # 与 calibre/kindlegen 一样：正文记录总字节不是 4 的倍数时补一条填充记录，
    # 让后面的索引记录从 4 字节边界开始
    records_size = sum(len(r) for r in records)
    if records_size % 4 != 0:
        all_recs.append(b"\0" * (records_size % 4))
    first_non_text = len(all_recs)
    skel_idx = len(all_recs)
    all_recs.extend(skel_records)
    chunk_idx = len(all_recs)               # DIV / chunk index
    all_recs.extend(div_records)
    ncx_idx = len(all_recs)
    all_recs.extend(ncx_records)
    guide_idx = len(all_recs)
    all_recs.extend(guide_records)
    fdst_idx = len(all_recs)
    all_recs.append(fdst)
    flis_idx = len(all_recs)
    all_recs.append(FLIS)
    fcis_idx = len(all_recs)
    all_recs.append(_fcis(text_length))
    all_recs.append(b"\xe9\x8e\r\n")

    # ---- 8) record0 ------------------------------------------------------
    uid = zlib.crc32(("%s|%s" % (book_id, title)).encode("utf-8")) & 0xFFFFFFFF
    # ASIN：Kindle 用 EXTH 113 作书的唯一标识（cc.db 的 cdeKey 也来自它）。
    # 用 book_id+uid 生成一个稳定唯一的 UUID 形式，确保每卷都不同且可复现。
    asin = "%08x-%04x-4%03x-9%03x-%012x" % (
        uid, (uid >> 16) & 0xFFFF, (uid >> 8) & 0xFFF, uid & 0xFFF,
        (uid * 2654435761) & 0xFFFFFFFFFFFF)
    # 跟 calibre/kindlegen 一样补上几个读者/索引器会读的 EXTH 字段：
    #   116 起始阅读位置（第一章的正文偏移）、125 资源数、131 kf8 未知计数、
    #   528 覆盖 Kindle 字体、204..207 kindlegen 版本号、113 ASIN、112 来源。
    start_pos = chunk_recs[0]["flow_pos"] if chunk_recs else 0
    exth_extra = [
        (116, start_pos),
        (125, 0),
        (131, 0),
        (204, 201), (205, 2), (206, 9), (207, 0),
        (528, b"true"),
        (113, asin.encode("ascii")),
        (112, ("calibre:" + asin).encode("ascii")),
    ]
    exth = _exth(title, author, None, exth_extra)
    name = title.encode("utf-8")
    title_offset = 16 + MOBI_HEADER_LENGTH + len(exth)   # 相对 record0 起点
    rec0 = _Rec0.build(
        text_length, n_text, uid,
        first_non_text=first_non_text,
        title_offset=title_offset, title_len=len(name),
        fdst_rec=fdst_idx, fdst_count=2,   # 两个 flow（正文 + CSS）
        fcis_rec=fcis_idx, flis_rec=flis_idx,
        extra_data_flags=3,   # 0b01 多字节尾字节 + 0b10 TBS 尾字节序列
        chunk_idx=chunk_idx, skel_idx=skel_idx, ncx_idx=ncx_idx,
        guide_idx=guide_idx,
    )
    all_recs[0] = rec0 + exth + name

    # ---- 9) 写 PalmDB 文件 --------------------------------------------------
    # PalmDB name 用 32 字节 ASCII（书名非 ASCII 时退成 "TND"+uid 十六进制，
    # 保证每卷唯一；显示书名仍由 EXTH 503/105 提供）。
    try:
        title.encode("ascii")
        ascii_name = title.replace(" ", "_")
    except UnicodeEncodeError:
        ascii_name = "TND%08X" % uid
    n = len(all_recs)
    head = _palmdb(ascii_name, n)
    pos = 78 + 8 * n + 2
    table = bytearray()
    for i, rec in enumerate(all_recs):
        table += struct.pack(">I", pos) + b"\0" + struct.pack(">I", 2 * i)[1:]
        pos += len(rec)
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(head)
        f.write(table)
        f.write(b"\0\0")
        for rec in all_recs:
            f.write(rec)
    os.replace(tmp, path)
    return len(chapter_list), os.path.getsize(path)
