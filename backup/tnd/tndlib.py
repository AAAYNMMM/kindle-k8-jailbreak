# -*- coding: utf-8 -*-
"""番茄小说签名与正文解密 —— 纯标准库实现，无第三方依赖。

移植自 fanqie-web-free-reader 的 JS 实现（MIT）。
链路：设备注册 -> 签名头(x-argus/x-ladon/x-khronos) -> registerkey -> 正文 AES 解密。
"""
import base64
import gzip as _gzip
import hashlib
import http.client
import json
import os
import random
import struct
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid

MASK64 = 0xFFFFFFFFFFFFFFFF
MASK32 = 0xFFFFFFFF

AID = 1967
LICENSE_ID = 1611921764
PKG_NAME = "com.dragon.read"
SDK_VERSION = "v04.04.05-ov-android"
# 正文接口（单章）。2026-12 起旧版 api5-normal-sinfonlineb 上挂的正文都只剩
# batch_full（已下线，见下面 fetch_batch_raw 的说明），这里改走 c 接入点的同路径，
# 实测返回结构完全一致；a 接入点也可用，留作备用。
FULL_URL = os.environ.get("TND_FULL_URL") or \
    "https://api5-normal-sinfonlinec.fqnovel.com/reading/reader/full/v"
FULL_URL_FALLBACK = "https://api5-normal-sinfonlinea.fqnovel.com/reading/reader/full/v"
# 批量正文接口：上游已下线（详见 fetch_batch_raw），保留常量只为兼容旧配置。
BATCH_URL = "https://api5-normal-sinfonlineb.fqnovel.com/reading/reader/batch_full/v"
REGISTER_KEY_URL = "https://reading.snssdk.com/reading/crypt/registerkey"
DEVICE_REGISTER_URL = "https://log.snssdk.com/service/2/device_register/"

# ---- x-argus 常量 ----
ARGUS_SIGN_KEY = bytes.fromhex("fc78e0a9657a0c748ce51559903ccf03510e51d3cff232d71343e88a321c5304")
ARGUS_AES_KEY = bytes.fromhex("d31e3718288a1027baab59f146a09a9c")
ARGUS_AES_IV = bytes.fromhex("ea180a0336ed352fcd24e4d50018ae54")
ARGUS_PREFIX = bytes([0xF2, 0x81])
ARGUS_MAGIC8 = bytes([0xF2, 0xF7, 0xFC, 0xFF, 0xF2, 0xF7, 0xFC, 0xFF])
ARGUS_TAIL9 = bytes([0xEA, 0xFB, 0x2C, 0xFE, 0x85, 0x68, 0x51, 0x91, 0x54])

# ---- 设备注册 / registerkey 常量 ----
TT_FIXED_STRING_B64 = ("TdTC5rgxYgkOUrPHpnM7pByyRiuCmrWKGWs521cXdST0m69/COjWjSanLjfBqVovHwWlGJKu8pSXMrYq"
                       "OKrdWA==")
TT_MAGIC = bytes([0x74, 0x63, 0x05, 0x10, 0x00, 0x00])
REGISTER_KEY_MASTER = bytes.fromhex("ac25c67ddd8f38c1b37a2348828e222e")
REGISTER_KEY_REQ_KEY = base64.b64decode("rCXGfd2POMGzeiNIgo4iLg==")

UA = "com.dragon.read"


# ============================ 工具 ============================
def b2h(b):
    return b.hex()


def h2b(s):
    return bytes.fromhex(s)


def b64e(b):
    return base64.b64encode(b).decode("ascii")


def b64d(s):
    return base64.b64decode(s)


def rnd(n):
    return os.urandom(n)


def pkcs7_pad(data, block=16):
    n = block - (len(data) % block)
    return data + bytes([n]) * n


def pkcs7_unpad(data, block=16):
    if not data:
        return data
    n = data[-1]
    if 1 <= n <= block and len(data) >= n and data[-n:] == bytes([n]) * n:
        return data[:-n]
    return data


def _rotl64(v, n):
    n &= 63
    if n == 0:
        return v & MASK64
    return ((v << n) | (v >> (64 - n))) & MASK64


def _rotr64(v, n):
    n &= 63
    if n == 0:
        return v & MASK64
    return ((v >> n) | (v << (64 - n))) & MASK64


def _u64le(b, off):
    return int.from_bytes(b[off:off + 8], "little")


def _p64le(v):
    return (v & MASK64).to_bytes(8, "little")


def md5_hex(data):
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.md5(data).hexdigest()


# ============================ SM3 ============================
_SM3_IV = [0x7380166F, 0x4914B2B9, 0x172442D7, 0xDA8A0600,
           0xA96F30BC, 0x163138AA, 0xE38DEE4D, 0xB0FB0E4E]


def _sm3_rotl(x, n):
    n %= 32
    if n == 0:
        return x & MASK32
    return ((x << n) | (x >> (32 - n))) & MASK32


def _sm3_p0(x):
    return (x ^ _sm3_rotl(x, 9) ^ _sm3_rotl(x, 17)) & MASK32


def _sm3_p1(x):
    return (x ^ _sm3_rotl(x, 15) ^ _sm3_rotl(x, 23)) & MASK32


def _sm3_compress(v, block):
    w = list(struct.unpack(">16I", block))
    for j in range(16, 68):
        w.append((_sm3_p1(w[j - 16] ^ w[j - 9] ^ _sm3_rotl(w[j - 3], 15))
                  ^ _sm3_rotl(w[j - 13], 7) ^ w[j - 6]) & MASK32)
    a, b, c, d, e, f, g, h = v
    for j in range(64):
        if j < 16:
            ff = a ^ b ^ c
            gg = e ^ f ^ g
            t = 0x79CC4519
        else:
            ff = (a & b) | (a & c) | (b & c)
            gg = (e & f) | ((~e & MASK32) & g)
            t = 0x7A879D8A
        a2 = (a << 12 | a >> 20) & MASK32
        ss1 = _sm3_rotl((a2 + e + _sm3_rotl(t, j)) & MASK32, 7)
        ss2 = ss1 ^ a2
        tt1 = (ff + d + ss2 + (w[j] ^ w[j + 4])) & MASK32
        tt2 = (gg + h + ss1 + w[j]) & MASK32
        d, c, b, a = c, _sm3_rotl(b, 9), a, tt1
        h, g, f, e = g, _sm3_rotl(f, 19), e, _sm3_p0(tt2)
    return [x ^ y for x, y in zip(v, [a, b, c, d, e, f, g, h])]


def sm3_hash(msg):
    if isinstance(msg, str):
        msg = msg.encode("utf-8")
    data = bytearray(msg)
    bitlen = len(msg) * 8
    data.append(0x80)
    while len(data) % 64 != 56:
        data.append(0)
    data += bitlen.to_bytes(8, "big")
    v = list(_SM3_IV)
    for i in range(0, len(data), 64):
        v = _sm3_compress(v, bytes(data[i:i + 64]))
    return b"".join(x.to_bytes(4, "big") for x in v)


def sm3_prefix6(msg):
    return sm3_hash(msg)[:6]


# ============================ AES-128 ============================
def _build_sbox():
    sbox = [0] * 256
    inv = [0] * 256
    p = q = 1
    while True:
        p = (p ^ ((p << 1) & 0xFF) ^ (0x1B if p & 0x80 else 0)) & 0xFF
        q ^= (q << 1) & 0xFF
        q ^= (q << 2) & 0xFF
        q ^= (q << 4) & 0xFF
        q &= 0xFF
        if q & 0x80:
            q ^= 0x09
        x = q ^ ((q << 1) | (q >> 7)) & 0xFF
        x ^= ((q << 2) | (q >> 6)) & 0xFF
        x ^= ((q << 3) | (q >> 5)) & 0xFF
        x ^= ((q << 4) | (q >> 4)) & 0xFF
        sbox[p] = (x ^ 0x63) & 0xFF
        if p == 1:
            break
    sbox[0] = 0x63
    for i in range(256):
        inv[sbox[i]] = i
    return sbox, inv



SBOX, INV_SBOX = _build_sbox()
_RCON = [0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36]


def _gmul(a, b):
    """GF(2^8) 乘法，只在建表时用。"""
    r = 0
    while b:
        if b & 1:
            r ^= a
        a = ((a << 1) ^ (0x1B if a & 0x80 else 0)) & 0xFF
        b >>= 1
    return r


def _pack4(a, b, c, d):
    return (a << 24) | (b << 16) | (c << 8) | d


# T 表：把 SubBytes + ShiftRows + MixColumns 合成「一次查表 + 三次异或」。
# 逐字节 state 列表的写法在 Kindle 单核上解一章（约 3KB 密文）要几十毫秒，
# 而且吃满 GIL，多线程一点也帮不上忙；换成 32 位字查表后本机快 6 倍以上。
_M2 = tuple(_gmul(x, 2) for x in range(256))
_M3 = tuple(_gmul(x, 3) for x in range(256))
_M9 = tuple(_gmul(x, 9) for x in range(256))
_M11 = tuple(_gmul(x, 11) for x in range(256))
_M13 = tuple(_gmul(x, 13) for x in range(256))
_M14 = tuple(_gmul(x, 14) for x in range(256))

TE0 = tuple(_pack4(_M2[s], s, s, _M3[s]) for s in SBOX)
TE1 = tuple(_pack4(_M3[s], _M2[s], s, s) for s in SBOX)
TE2 = tuple(_pack4(s, _M3[s], _M2[s], s) for s in SBOX)
TE3 = tuple(_pack4(s, s, _M3[s], _M2[s]) for s in SBOX)
TD0 = tuple(_pack4(_M14[s], _M9[s], _M13[s], _M11[s]) for s in INV_SBOX)
TD1 = tuple(_pack4(_M11[s], _M14[s], _M9[s], _M13[s]) for s in INV_SBOX)
TD2 = tuple(_pack4(_M13[s], _M11[s], _M14[s], _M9[s]) for s in INV_SBOX)
TD3 = tuple(_pack4(_M9[s], _M13[s], _M11[s], _M14[s]) for s in INV_SBOX)

_KEY_CACHE = {}


def _expand_words(key):
    """返回 (加密轮密钥, 解密轮密钥, 轮数)，三种长度都支持，按 key 缓存。"""
    hit = _KEY_CACHE.get(key)
    if hit is not None:
        return hit
    if len(key) not in (16, 24, 32):
        raise ValueError("AES key 长度必须是 16/24/32")
    nk = len(key) // 4
    nr = nk + 6
    rk = list(struct.unpack(">%dI" % nk, key))
    for i in range(nk, 4 * (nr + 1)):
        t = rk[i - 1]
        if i % nk == 0:
            t = ((t << 8) & 0xFFFFFFFF) | (t >> 24)
            t = _pack4(SBOX[t >> 24], SBOX[(t >> 16) & 255],
                       SBOX[(t >> 8) & 255], SBOX[t & 255])
            t ^= _RCON[i // nk - 1] << 24
        elif nk > 6 and i % nk == 4:
            t = _pack4(SBOX[t >> 24], SBOX[(t >> 16) & 255],
                       SBOX[(t >> 8) & 255], SBOX[t & 255])
        rk.append(rk[i - nk] ^ t)

    # 等价逆密码：轮密钥倒序，中间轮先做一次 InvMixColumns
    dk = rk[4 * nr:4 * nr + 4]
    for r in range(nr - 1, 0, -1):
        for j in range(4):
            w = rk[4 * r + j]
            b0, b1, b2 = w >> 24, (w >> 16) & 255, (w >> 8) & 255
            b3 = w & 255
            dk.append(_pack4(_M14[b0] ^ _M11[b1] ^ _M13[b2] ^ _M9[b3],
                             _M9[b0] ^ _M14[b1] ^ _M11[b2] ^ _M13[b3],
                             _M13[b0] ^ _M9[b1] ^ _M14[b2] ^ _M11[b3],
                             _M11[b0] ^ _M13[b1] ^ _M9[b2] ^ _M14[b3]))
    dk.extend(rk[0:4])
    out = (rk, dk, nr)
    if len(_KEY_CACHE) > 32:
        _KEY_CACHE.clear()
    _KEY_CACHE[key] = out
    return out


def _enc_words(s0, s1, s2, s3, rk, nr):
    s0 ^= rk[0]
    s1 ^= rk[1]
    s2 ^= rk[2]
    s3 ^= rk[3]
    k = 4
    for _ in range(1, nr):
        t0 = TE0[s0 >> 24] ^ TE1[(s1 >> 16) & 255] ^ TE2[(s2 >> 8) & 255] ^ TE3[s3 & 255] ^ rk[k]
        t1 = TE0[s1 >> 24] ^ TE1[(s2 >> 16) & 255] ^ TE2[(s3 >> 8) & 255] ^ TE3[s0 & 255] ^ rk[k + 1]
        t2 = TE0[s2 >> 24] ^ TE1[(s3 >> 16) & 255] ^ TE2[(s0 >> 8) & 255] ^ TE3[s1 & 255] ^ rk[k + 2]
        t3 = TE0[s3 >> 24] ^ TE1[(s0 >> 16) & 255] ^ TE2[(s1 >> 8) & 255] ^ TE3[s2 & 255] ^ rk[k + 3]
        s0, s1, s2, s3 = t0, t1, t2, t3
        k += 4
    return (_pack4(SBOX[s0 >> 24], SBOX[(s1 >> 16) & 255], SBOX[(s2 >> 8) & 255], SBOX[s3 & 255]) ^ rk[k],
            _pack4(SBOX[s1 >> 24], SBOX[(s2 >> 16) & 255], SBOX[(s3 >> 8) & 255], SBOX[s0 & 255]) ^ rk[k + 1],
            _pack4(SBOX[s2 >> 24], SBOX[(s3 >> 16) & 255], SBOX[(s0 >> 8) & 255], SBOX[s1 & 255]) ^ rk[k + 2],
            _pack4(SBOX[s3 >> 24], SBOX[(s0 >> 16) & 255], SBOX[(s1 >> 8) & 255], SBOX[s2 & 255]) ^ rk[k + 3])


def _dec_words(s0, s1, s2, s3, dk, nr):
    s0 ^= dk[0]
    s1 ^= dk[1]
    s2 ^= dk[2]
    s3 ^= dk[3]
    k = 4
    for _ in range(1, nr):
        t0 = TD0[s0 >> 24] ^ TD1[(s3 >> 16) & 255] ^ TD2[(s2 >> 8) & 255] ^ TD3[s1 & 255] ^ dk[k]
        t1 = TD0[s1 >> 24] ^ TD1[(s0 >> 16) & 255] ^ TD2[(s3 >> 8) & 255] ^ TD3[s2 & 255] ^ dk[k + 1]
        t2 = TD0[s2 >> 24] ^ TD1[(s1 >> 16) & 255] ^ TD2[(s0 >> 8) & 255] ^ TD3[s3 & 255] ^ dk[k + 2]
        t3 = TD0[s3 >> 24] ^ TD1[(s2 >> 16) & 255] ^ TD2[(s1 >> 8) & 255] ^ TD3[s0 & 255] ^ dk[k + 3]
        s0, s1, s2, s3 = t0, t1, t2, t3
        k += 4
    return (_pack4(INV_SBOX[s0 >> 24], INV_SBOX[(s3 >> 16) & 255],
                   INV_SBOX[(s2 >> 8) & 255], INV_SBOX[s1 & 255]) ^ dk[k],
            _pack4(INV_SBOX[s1 >> 24], INV_SBOX[(s0 >> 16) & 255],
                   INV_SBOX[(s3 >> 8) & 255], INV_SBOX[s2 & 255]) ^ dk[k + 1],
            _pack4(INV_SBOX[s2 >> 24], INV_SBOX[(s1 >> 16) & 255],
                   INV_SBOX[(s0 >> 8) & 255], INV_SBOX[s3 & 255]) ^ dk[k + 2],
            _pack4(INV_SBOX[s3 >> 24], INV_SBOX[(s2 >> 16) & 255],
                   INV_SBOX[(s1 >> 8) & 255], INV_SBOX[s0 & 255]) ^ dk[k + 3])


def aes_cbc_encrypt(data, key, iv):
    rk, _dk, nr = _expand_words(key)
    out = bytearray()
    c0, c1, c2, c3 = struct.unpack(">4I", iv)
    for i in range(0, len(data), 16):
        s0, s1, s2, s3 = struct.unpack(">4I", data[i:i + 16])
        c0, c1, c2, c3 = _enc_words(s0 ^ c0, s1 ^ c1, s2 ^ c2, s3 ^ c3, rk, nr)
        out += struct.pack(">4I", c0, c1, c2, c3)
    return bytes(out)


def aes_cbc_decrypt(data, key, iv):
    _rk, dk, nr = _expand_words(key)
    out = bytearray()
    c0, c1, c2, c3 = struct.unpack(">4I", iv)       # 前一块密文（首块用 IV）
    for i in range(0, len(data), 16):
        s0, s1, s2, s3 = struct.unpack(">4I", data[i:i + 16])
        o0, o1, o2, o3 = _dec_words(s0, s1, s2, s3, dk, nr)
        out += struct.pack(">4I", o0 ^ c0, o1 ^ c1, o2 ^ c2, o3 ^ c3)
        c0, c1, c2, c3 = s0, s1, s2, s3
    return bytes(out)



# ============================ Simon 128/256 ============================
SIMON_Z = 0x3DC94C3A046D678B


def _simon_key_expand(key_words):
    out = list(key_words)
    for i in range(4, 72):
        tmp = _rotr64(out[i - 1], 3)
        tmp ^= out[i - 3]
        tmp ^= _rotr64(tmp, 1)
        not_val = (~out[i - 4]) & MASK64
        bit_val = (SIMON_Z >> ((i - 4) % 62)) & 1
        out.append((not_val ^ tmp ^ bit_val ^ 3) & MASK64)
    return out


def _simon_encrypt(pt0, pt1, key_words):
    key = _simon_key_expand(key_words)
    x = pt0
    y = pt1
    for i in range(72):
        tmp = y
        f = (_rotl64(y, 1) & _rotl64(y, 8)) & MASK64
        y = (x ^ f ^ _rotl64(y, 2) ^ key[i]) & MASK64
        x = tmp
    return x, y


def _simon_encrypt_padded(data):
    key = [_u64le(ARGUS_SIGN_KEY, i * 8) for i in range(4)]
    out = bytearray()
    for i in range(len(data) // 16):
        c0, c1 = _simon_encrypt(_u64le(data, i * 16), _u64le(data, i * 16 + 8), key)
        out += _p64le(c0) + _p64le(c1)
    return bytes(out)


# ============================ protobuf ============================
def _varint(v):
    v &= MASK64
    out = bytearray()
    while v >= 128:
        out.append((v & 0x7F) | 0x80)
        v >>= 7
    out.append(v & 0x7F)
    return bytes(out)


class ProtoBuf(object):
    def __init__(self):
        self.buf = bytearray()

    def put_varint(self, idx, value):
        self.buf += _varint((idx << 3) | 0)
        self.buf += _varint(value & MASK32)
        return self

    def put_bytes(self, idx, data):
        self.buf += _varint((idx << 3) | 2)
        self.buf += _varint(len(data))
        self.buf += data
        return self

    def put_utf8(self, idx, text):
        return self.put_bytes(idx, text.encode("utf-8"))

    def put_protobuf(self, idx, nested):
        return self.put_bytes(idx, bytes(nested.buf))

    def to_bytes(self):
        return bytes(self.buf)


# ============================ x-argus ============================
def _argus_body_hash(stub_hex):
    return sm3_prefix6(bytes(16) if not stub_hex else h2b(stub_hex))


def _argus_query_hash(query):
    return sm3_prefix6(bytes(16) if not query else query.encode("utf-8"))


def argus_encrypt_551(bean):
    pb = pkcs7_pad(bean.to_bytes(), 16)
    enc_pb = _simon_encrypt_padded(pb)
    un = ARGUS_MAGIC8 + enc_pb + ARGUS_TAIL9
    buf = bytearray(ARGUS_MAGIC8)
    for i in range(8, len(un)):
        buf.append(un[i] ^ ARGUS_MAGIC8[i % 8])
    buf.reverse()
    aligned = pkcs7_pad(bytes(buf) + b"ao", 16)
    enc = aes_cbc_encrypt(aligned, ARGUS_AES_KEY, ARGUS_AES_IV)
    return b64e(ARGUS_PREFIX + enc)


def query_param(query_string, name):
    if not query_string:
        return ""
    for part in query_string.split("&"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        if urllib.parse.unquote_plus(k) == name:
            return urllib.parse.unquote_plus(v)
    return ""


def argus_get_sign(query_string="", stub_hex="", timestamp=None,
                   device_id="", install_id="", aid=AID, license_id=LICENSE_ID):
    ts = timestamp or int(time.time())
    rand_field = struct.unpack("<i", rnd(4))[0]

    bean = ProtoBuf()
    bean.put_varint(1, 1077940818)
    bean.put_varint(2, 2)
    bean.put_varint(3, rand_field)
    bean.put_utf8(4, str(aid))
    bean.put_utf8(5, device_id or "")
    bean.put_utf8(6, str(license_id))
    bean.put_utf8(7, query_param(query_string, "version_name"))
    bean.put_utf8(8, "v04.04.05-ov-android")
    bean.put_varint(9, 134744640)
    bean.put_bytes(10, bytes(8))
    bean.put_varint(11, 0)
    bean.put_varint(12, ts * 2)
    bean.put_bytes(13, _argus_body_hash(stub_hex or ""))
    bean.put_bytes(14, _argus_query_hash(query_string or ""))

    sub15 = ProtoBuf()
    sub15.put_varint(1, 1)
    sub15.put_varint(2, 1)
    sub15.put_varint(3, 1)
    sub15.put_varint(7, 0xC792ECCC)
    bean.put_protobuf(15, sub15)

    bean.put_utf8(16, install_id or "")
    bean.put_utf8(20, "none")
    bean.put_varint(21, 738)

    sub23 = ProtoBuf()
    sub23.put_utf8(1, "NX551J")
    sub23.put_varint(2, 8196)
    sub23.put_varint(4, 0x80E0D800)
    bean.put_protobuf(23, sub23)

    bean.put_varint(25, 2)
    return argus_encrypt_551(bean)


# ============================ x-ladon ============================
def _ladon_expand_table(md5_hex_value):
    ht = bytearray(288)
    raw = md5_hex_value.encode("utf-8")[:32]
    ht[0:len(raw)] = raw

    def load(off):
        return _u64le(ht, off)

    temp = [load(0), load(8), load(16), load(24)]
    b0, b8 = temp[0], temp[1]
    temp = temp[2:]
    for i in range(34):
        x9 = b0
        x8 = b8
        x8 = _rotr64(x8, 8)
        x8 = (x8 + x9) & MASK64
        x8 ^= i
        temp.append(x8)
        x8 ^= _rotl64(x9, 3)
        for j in range(8):
            ht[(i + 1) * 8 + j] = (x8 >> (j * 8)) & 0xFF
        b0 = x8
        b8 = temp[0]
        temp.pop(0)
    return ht


def _ladon_encrypt_block(ht, block):
    d0 = _u64le(block, 0)
    d1 = _u64le(block, 8)
    for i in range(34):
        h = _u64le(ht, i * 8)
        d1 = h ^ ((d0 + _rotr64(d1, 8)) & MASK64)
        d0 = d1 ^ _rotl64(d0, 3)
    return _p64le(d0) + _p64le(d1)


def _ladon_encrypt_raw(md5_hex_value, data):
    ht = _ladon_expand_table(md5_hex_value)
    padlen = 16 - (len(data) % 16)
    new_size = len(data) + padlen
    buf = bytearray(data) + bytes([padlen]) * padlen
    out = bytearray()
    for i in range(new_size // 16):
        out += _ladon_encrypt_block(ht, bytes(buf[i * 16:(i + 1) * 16]))
    return bytes(out)


def ladon_encrypt(khronos, lc_id, aid, rand4):
    data = ("%s-%s-%s" % (khronos, lc_id, aid)).encode("utf-8")
    keygen = rand4 + str(aid).encode("utf-8")
    enc = _ladon_encrypt_raw(md5_hex(keygen), data)
    return b64e(rand4 + enc)


# ============================ 签名头 ============================
def sign_headers(query_string="", body=None, device_id="", install_id="", timestamp=None):
    ts = timestamp or int(time.time())
    stub_hex = md5_hex(body) if body else ""
    headers = {
        "x-ss-req-ticket": str(ts * 1000),
        "x-khronos": str(ts),
        "x-ladon": ladon_encrypt(ts, LICENSE_ID, AID, rnd(4)),
    }
    headers["x-argus"] = argus_get_sign(
        query_string=query_string, stub_hex=stub_hex, timestamp=ts,
        device_id=query_param(query_string, "device_id") or device_id,
        install_id=install_id,
    )
    if stub_hex:
        headers["x-ss-stub"] = stub_hex
    return headers


# ============================ 设备注册加密 ============================
def tt_encrypt(data):
    r = rnd(32)
    fixed = b64d(TT_FIXED_STRING_B64)
    hv = hashlib.sha512(hashlib.sha512(r).digest() + fixed).digest()
    aes_key, aes_iv = hv[:16], hv[16:32]
    padded = pkcs7_pad(hashlib.sha512(data).digest() + data, 16)
    return TT_MAGIC + r + aes_cbc_encrypt(padded, aes_key, aes_iv)


def decrypt_register_key(encrypted_b64):
    data = b64d(encrypted_b64)
    iv, ct = data[:16], data[16:]
    return pkcs7_unpad(aes_cbc_decrypt(ct, REGISTER_KEY_MASTER, iv), 16)


def reverse_hex(device_id):
    hexs = "%032x" % int(device_id)
    return "".join(hexs[i - 2:i] for i in range(len(hexs), 0, -2))


def encrypt_register_key_request(device_id):
    iv = rnd(16)
    padded = pkcs7_pad(h2b(reverse_hex(device_id)), 16)
    return b64e(iv + aes_cbc_encrypt(padded, REGISTER_KEY_REQ_KEY, iv))


# ============================ HTTP ============================
# Kindle 上每章重做一次 TLS 握手要多花约 1 秒，所以复用连接。
# 池按 host 分组，取用/归还都加锁；线程可并发（预取和前台请求互不阻塞）。
_POOL = {}
_POOL_LOCK = threading.Lock()
_POOL_MAX = 16          # 和并发线程数对齐，避免每条请求都重做一次 TLS 握手
_SSL_CTX = None


def _ssl_context():
    global _SSL_CTX
    if _SSL_CTX is None:
        try:
            import ssl
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            _SSL_CTX = ctx
        except Exception:
            _SSL_CTX = False
    return _SSL_CTX or None


def _conn_take(scheme, host, port, timeout):
    with _POOL_LOCK:
        lst = _POOL.get(host)
        if lst:
            conn = lst.pop()
            conn.timeout = timeout
            try:
                if conn.sock is not None:
                    conn.sock.settimeout(timeout)
            except Exception:
                pass
            return conn, True
    if scheme == "https":
        return http.client.HTTPSConnection(host, port, timeout=timeout,
                                           context=_ssl_context()), False
    return http.client.HTTPConnection(host, port, timeout=timeout), False


def _conn_put(host, conn, reusable):
    if reusable:
        with _POOL_LOCK:
            lst = _POOL.setdefault(host, [])
            if len(lst) < _POOL_MAX:
                lst.append(conn)
                return
    try:
        conn.close()
    except Exception:
        pass


def _decode_body(body):
    # 上游可能返回 gzip，按魔数判断最稳（不依赖响应头是否被中间层改写）
    if len(body) > 2 and body[0] == 0x1F and body[1] == 0x8B:
        try:
            return _gzip.decompress(body)
        except Exception:
            pass
    return body


def http_request(url, data=None, headers=None, timeout=20):
    parts = urllib.parse.urlsplit(url)
    scheme = (parts.scheme or "https").lower()
    host = parts.hostname
    port = parts.port
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query

    hdrs = dict(headers or {})
    # 与原先 urllib 发出的头保持一致（签名不覆盖 UA，但别改动已验证的组合）
    if not any(k.lower() == "user-agent" for k in hdrs):
        hdrs["User-Agent"] = "Python-urllib/%d.%d" % sys.version_info[:2]
    method = "POST" if data is not None else "GET"

    for attempt in (0, 1):
        conn, reused = _conn_take(scheme, host, port, timeout)
        try:
            conn.request(method, path, body=data, headers=hdrs)
            resp = conn.getresponse()
            body = resp.read()
            status = resp.status
            # 读完整个响应体后，连接仍可复用（will_close 由服务端 Connection 头决定）
            _conn_put(host, conn, not resp.will_close)
            return status, _decode_body(body)
        except Exception:
            _conn_put(host, conn, False)
            # 池里取出的连接可能已被服务端关掉：换新连接重试一次
            if reused and attempt == 0:
                continue
            raise
    raise IOError("http_request failed")



def _go_query_escape(text):
    safe = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_.~"
    out = []
    for b in text.encode("utf-8"):
        if b in safe:
            out.append(chr(b))
        elif b == 0x20:
            out.append("+")
        else:
            out.append("%%%02X" % b)
    return "".join(out)


def sorted_query(pairs):
    return "&".join("%s=%s" % (_go_query_escape(k), _go_query_escape(v))
                    for k, v in sorted(pairs, key=lambda x: x[0]))


def _random_hex_lower(n):
    return "".join("%x" % (b % 16) for b in rnd(n))


def _random_alnum(n):
    chars = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
    return "".join(chars[b % len(chars)] for b in rnd(n))


def new_device_info():
    tt_net = "TTNetVersion:9ac8d95c 2024-11-25 QuicVersion:3f326df4 2024-11-14"
    info = {
        "deviceType": "MI 12", "osApi": "29", "osVersion": "10",
        "openudid": _random_hex_lower(16),
        "resolution": "1440*2392", "dpi": "560",
        "cdid": str(uuid.uuid4()), "clientudid": str(uuid.uuid4()),
        "rom": "EMUI-" + _random_alnum(13), "romVersion": _random_alnum(2),
        "deviceBrand": "Xiaomi", "channel": "xiaomi_1967_64",
        "versionCode": "65132", "versionName": "6.5.1.32",
        "manifestVersionCode": "65132", "updateVersionCode": "65132",
    }
    info["userAgent"] = ("com.dragon.read/%s (Linux; U; Android %s; zh_CN; %s; Build/MMB29M; Cronet/%s)"
                         % (info["manifestVersionCode"], info["osVersion"], info["deviceType"], tt_net))
    return info


def device_url_params(info, extra=None):
    now_s = str(int(time.time()))
    now_ms = str(int(time.time() * 1000))
    pairs = [
        ("tt_data", "a"), ("os_api", info["osApi"]), ("device_type", info["deviceType"]),
        ("ssmix", "a"), ("manifest_version_code", info["manifestVersionCode"]),
        ("dpi", info["dpi"]), ("version_name", info["versionName"]), ("ts", now_s),
        ("cpu_support64", "true"), ("app_type", "normal"), ("appTheme", "light"),
        ("ac", "wifi"), ("host_abi", "arm64-v8a"), ("update_version_code", info["updateVersionCode"]),
        ("channel", info["channel"]), ("_rticket", now_ms), ("device_platform", "android"),
        ("version_code", info["versionCode"]), ("cdid", info["cdid"]), ("os", "android"),
        ("is_android_pad", "0"), ("openudid", info["openudid"]), ("package", PKG_NAME),
        ("resolution", info["resolution"]), ("os_version", info["osVersion"]), ("language", "zh"),
        ("device_brand", info["deviceBrand"]), ("need_personal_recommend", "1"), ("aid", "1967"),
        ("minor_status", "0"), ("app_name", "novel"), ("mcc_mnc", "46007"),
    ]
    for k, v in (extra or []):
        pairs = [(a, b) for a, b in pairs if a != k]
        pairs.append((k, v))
    return pairs


def device_register(info=None):
    info = info or new_device_info()
    header = {
        "display_name": "番茄小说", "update_version_code": info["updateVersionCode"],
        "manifest_version_code": info["manifestVersionCode"], "aid": AID,
        "channel": info["channel"], "package": PKG_NAME, "app_version": info["versionName"],
        "version_code": info["versionCode"], "sdk_version": SDK_VERSION, "sdk_target_version": 29,
        "os": "Android", "os_version": info["osVersion"], "os_api": info["osApi"],
        "device_model": info["deviceType"], "device_brand": info["deviceBrand"],
        "device_manufacturer": "Google", "device_category": "phone", "cpu_abi": "arm64-v8a",
        "release_build": str(uuid.uuid4()), "density_dpi": info["dpi"], "display_density": "mdpi",
        "resolution": info["resolution"].replace("*", "x"), "language": "zh",
        "mac": ":".join("%02X" % b for b in rnd(6)),
        "timezone": 8, "access": "wifi", "not_request_sender": 0, "carrier": "CHINA MOBILE",
        "mcc_mnc": "46007", "rom": info["rom"], "rom_version": info["romVersion"],
        "sig_hash": md5_hex(str(uuid.uuid4())), "openudid": info["openudid"],
        "clientudid": info["clientudid"], "sim_serial_number": [], "region": "CN",
        "tz_name": "Asia/Shanghai", "tz_offset": 28800, "sim_region": "cn",
    }
    body = {"magic_tag": "ss_app_log", "header": header, "_gen_time": int(time.time() * 1000)}
    gz = _gzip.compress(json.dumps(body, separators=(",", ":")).encode("utf-8"), 9)
    post = tt_encrypt(gz)

    query = sorted_query(device_url_params(info))
    code, resp = http_request(
        DEVICE_REGISTER_URL + "?" + query, data=post,
        headers={"content-type": "application/octet-stream;tt-data=a",
                 "accept-encoding": "gzip", "user-agent": info["userAgent"]})
    if code != 200:
        raise IOError("设备注册 HTTP %s" % code)
    if not resp.strip():
        # 实测连注册也会偶发 200 空体，按普通网络错误处理让调用方重试
        raise ApiError("设备注册返回空响应")
    payload = json.loads(resp.decode("utf-8", "replace"))
    device_id = str(payload.get("device_id_str") or payload.get("device_id") or "")
    install_id = str(payload.get("install_id_str") or payload.get("install_id") or "")
    if not device_id or not install_id:
        raise IOError("设备注册响应缺少 id: %s" % str(payload)[:200])
    return device_id, install_id


def register_key(device_id, install_id):
    content = encrypt_register_key_request(device_id)
    parts = sorted([
        "aid=1967", "app_name=novelapp", "channel=0", "device_id=%s" % device_id,
        "device_platform=android", "iid=%s" % install_id, "os_version=0",
        "version_code=6.1.5.32", "version_name=6.1.5.32",
    ])
    param_string = "&".join(parts)
    compressed = _gzip.compress(json.dumps({"content": content}, separators=(",", ":")).encode("utf-8"), 9)
    headers = sign_headers(query_string=param_string, body=compressed, install_id=install_id)
    headers.update({"User-Agent": UA, "Content-Encoding": "gzip",
                    "Content-Type": "application/json; charset=utf-8"})
    code, resp = http_request(REGISTER_KEY_URL + "?" + param_string, data=compressed, headers=headers)
    if code != 200:
        raise IOError("registerkey HTTP %s" % code)
    if not resp.strip():
        raise ApiError("registerkey 返回空响应")
    payload = json.loads(resp.decode("utf-8", "replace"))
    key = str((payload.get("data") or {}).get("key") or "")
    if not key:
        raise IOError("registerkey 响应缺少 key: %s" % str(payload)[:200])
    return b2h(decrypt_register_key(key)).upper()


def new_device(retries=2):
    """注册一台新「设备」：所有接入点都认这台设备的 device_id + secretKey。"""
    last = None
    for attempt in range(retries + 1):
        try:
            info = new_device_info()
            device_id, install_id = device_register(info)
            if install_id == "False" or device_id == "False":
                # 上游限流时字段会直接变成字符串 "False"，别把坏凭据写进 device.json
                raise ApiError("设备注册被拒（id=False）")
            secret = register_key(device_id, install_id)
            return {"deviceId": device_id, "installId": install_id, "secretKey": secret,
                    "deviceType": info["deviceType"], "cdid": info["cdid"],
                    "openudid": info["openudid"]}
        except (ApiError, ValueError) as exc:
            last = exc
            time.sleep(1.0 * (attempt + 1))
    raise last


# ============================ 正文 ============================
def base_query(device):
    # device_type 必须是无空格的字符串：base_query 拼出的 query 会原样拼到 URL 上
    # （request_json 里 http_request(url + "?" + query)），不经过 URL 编码。
    # 之前写死 "Honor10"（无空格）一直正常；若换成注册自报的 "MI 12"（中间有空格），
    # urlsplit 会抛 InvalidURL（URL 含控制字符），搜索/下载/目录请求全部失败。
    # 所以这里统一用无空格的 "Honor10"，别再改成带空格的值。
    #
    # 同理，device_id 也是裸拼进 URL 的（不经转码），必须保持纯数字。
    # 它来自 device.json（注册返回的 device_id_str），正常就是数字串；
    # 若哪天上游改成带字母/下划线，这里必须换成 _go_query_escape(device["deviceId"])。
    return [
        "aid=1967", "app_name=novelapp", "channel=0", "device_platform=android",
        "device_id=%s" % device["deviceId"], "device_type=Honor10",
        "os_version=0", "version_code=66.9", "novel_text_type=0",
    ]


def decrypt_content(encrypted_b64, secret_key_hex):
    raw = b64d(encrypted_b64)
    iv, ct = raw[:16], raw[16:]
    plain = pkcs7_unpad(aes_cbc_decrypt(ct, h2b(secret_key_hex), iv), 16)
    if len(plain) >= 2 and plain[0] == 0x1F and plain[1] == 0x8B:
        plain = _gzip.decompress(plain)
    return plain.decode("utf-8", "replace")


class Throttled(IOError):
    """服务端限额/风控：HTTP 200 但返回空体，或返回里没有正文。

    和普通网络错误分开，因为处理方式完全不同：这种是设备号本身的额度用完了，
    换号立刻就好；在这个号上反复重试只会把惩罚拉得更长
    （实测连撞 300 次后静默 90 秒只放出 1 章）。
    """


class ApiError(IOError):
    """可重试的接口错误，用 kind 区分根因：

      kind="net"  连接失败/超时/返回非 JSON：网络问题，换接入点或歇一会儿；
      kind="api"  非 200、业务错误码、返回里没有 data：接口变化。换号没用，
                  插件会在状态里提示、并停下来重试几次，不再瞎撞。
    """

    def __init__(self, msg, kind="net"):
        IOError.__init__(self, msg)
        self.kind = kind


def request_json(url, query, device):
    headers = {"User-Agent": UA, "Accept": "application/json"}
    headers.update(sign_headers(query_string=query, device_id=device["deviceId"],
                                install_id=device["installId"]))
    try:
        code, resp = http_request(url + "?" + query, headers=headers)
    except Exception as exc:
        # 连接失败/超时：不是限额，也不是接口变化，是网络
        raise ApiError("网络连接失败：%s: %s" % (type(exc).__name__, str(exc)[:60]))
    if code != 200:
        raise ApiError("正文接口 HTTP %s" % code, kind="api")
    text = resp.decode("utf-8", "replace")
    if not text.strip():
        raise Throttled("服务器返回空响应（设备号限量或被风控）")
    try:
        return json.loads(text)
    except ValueError:
        raise ApiError("正文接口返回非 JSON：%r" % text[:80])


# 单章请求的接入点轮换：上一次失败（网络错误/接入点故障）就先换一个再试。
# base_query 的每个参数都进签名，所以换接入点时必须重新签名——fetch_raw 里整个
# 重新走一遍 request_json。
_ep_lock = threading.Lock()
_ep_state = {"idx": 0}


def _endpoint_for(attempt):
    eps = [FULL_URL, FULL_URL_FALLBACK]
    with _ep_lock:
        if attempt == 0:
            idx = _ep_state["idx"]
        else:
            idx = (_ep_state["idx"] + attempt) % len(eps)
    return eps[idx]


def _mark_endpoint(url):
    """第一次尝试成功用的是默认接入点时，把轮换指针钉在它上面。"""
    with _ep_lock:
        try:
            _ep_state["idx"] = [FULL_URL, FULL_URL_FALLBACK].index(url)
        except ValueError:
            pass


def probe_device(device, item_id):
    """用一个（通常刚注册、没用过的）设备号复核一次：能拿到正文就说明设备号可用。

    返回字典：
      ok      True=这个号能下正文；False=这个号也被限或出错
      kind    ok / device / api / network
      detail  给人看的一句话
    """
    try:
        fetch_raw(item_id, device, retries=1)
        return {"ok": True, "kind": "ok", "detail": "新设备号可用"}
    except Throttled as exc:
        return {"ok": False, "kind": "device", "detail": str(exc)}
    except ApiError as exc:
        return {"ok": False, "kind": exc.kind, "detail": str(exc)}


def fetch_raw(item_id, device, retries=2):
    """只发请求、拿密文，不做解密——把 CPU 留给解码线程。

    失败的三种情况分开抛，调用方据此分别处理：
      Throttled            200 空体 / code=-1 / content="Invalid" => 设备号额度用完
      ApiError(kind=api)   非 200、业务错误码（如 110）、返回里没有 data => 接口变化
      ApiError(kind=net)   连接失败、超时、返回非 JSON                 => 网络
    只有网络/接入点问题会在这里换接入点重试；限额绝不在这里重试（只会延长惩罚），
    接口变化也不换号重试（换号救不了）。
    """
    body = None
    last = None
    for attempt in range(retries + 1):
        url = _endpoint_for(attempt)
        query = "&".join(base_query(device) + ["item_id=%s" % item_id])
        try:
            payload = request_json(url, query, device)
        except Throttled:
            raise
        except Exception as exc:
            last = exc
            # 接入点切换指针：这次失败的那个先别再用
            with _ep_lock:
                eps = [FULL_URL, FULL_URL_FALLBACK]
                if url in eps and eps[0] != eps[1]:
                    _ep_state["idx"] = (eps.index(url) + 1) % len(eps)
            time.sleep(0.3 * (attempt + 1))
            continue
        if not isinstance(payload, dict):
            last = ApiError("正文接口返回的不是 JSON 对象", kind="api")
            time.sleep(0.3 * (attempt + 1))
            continue
        # code=-1「请求过于频繁」按「设备号限量」处理。
        if str(payload.get("code")) == "-1":
            raise Throttled("请求过于频繁：%s" % str(payload.get("message"))[:60])
        if payload.get("code") not in (0, None):
            # 业务错误码（110 接口关闭 / 404 路径变了 / 参数被拒 …）是接口变化：
            # 换接入点试一下（可能只是这个域的事），换号没用，所以不当限额。
            last = ApiError("正文接口业务错误 code=%s %s"
                            % (payload.get("code"), str(payload.get("message"))[:60]),
                            kind="api")
            time.sleep(0.3 * (attempt + 1))
            continue
        body = payload
        _mark_endpoint(url)
        break
    if body is None:
        if isinstance(last, ApiError):
            raise last
        raise ApiError("正文接口不可用：%s: %s" % (type(last).__name__, last))
    data = body.get("data")
    if not isinstance(data, dict) or not data:
        # code=0 却没有 data：接口结构变了（既不像限额的空体，也不像解密问题）
        raise ApiError("接口返回 code=0 但没有 data（接口结构可能变了）", kind="api")
    content = str(data.get("content") or "")
    # 风控时服务端会返回 content="Invalid"（非空但非密文），必须识别成风控，
    # 否则会被当成合法密文送进 AES 解密，报 "Incorrect padding" 刷屏。
    if not content or content == "Invalid":
        raise Throttled("响应里没有正文（设备号额度用完或被风控）")
    novel = data.get("novel_data") or {}
    # 多设备号池：请求用的 device 可能已经切到别的号，而返回里的密钥字段
    # （ttEncryptKey / key）才是解这一章真正要用的，带回给调用方。
    return {
        "secretKey": str(data.get("key") or device.get("secretKey") or ""),
        "encryptKey": str(data.get("ttEncryptKey") or ""),
        "title": str(data.get("title") or ""),
        "content": content,
        "nextItemId": str(novel.get("next_item_id") or ""),
        "bookId": str(novel.get("book_id") or ""),
        "bookName": str(novel.get("book_name") or ""),
        "author": str(novel.get("author") or ""),
    }


# ============================ 新正文接口（mget，2026-12 起） ============================
# 2026-12 番茄把正文接口从 GET reading/reader/full/v（aid=1967）换成了
# POST novelfm-hl.snssdk.com/novelfm/playerapi/full/mget/v1/（aid=3040），
# 且正文改用「CM 握手（Diffie-Hellman，RFC 3526 1536 位 MODP 群）」动态协商密钥：
#   1. 客户端取 32 字节私钥 priv（对 P-1 取模），算 pub = 2^priv mod P；
#   2. 用固定握手密钥（ac25c6…，即旧的 REGISTER_KEY_MASTER）AES-128-CBC 加密
#      pub 的大端字节，拼随机 IV，base64 → 放进请求体 "key"；
#   3. 服务端回它自己的公钥（响应里每个 item 的 "key"）；
#   4. shared = server_key^priv mod P，取大端字节前 32 字节作 AES-256 密钥；
#   5. 正文 = base64 解出的 [iv(16)][密文]，AES-256-CBC 解密后去 PKCS7。
# 一次 mget 可带多个 item_ids、共享同一个 key（一次握手解多章）。
MGET_URL = ("https://novelfm-hl.snssdk.com/novelfm/playerapi/full/mget/v1/"
            "?aid=3040&app_name=novelapp&channel=0&device_id=%(device_id)s"
            "&device_platform=android&device_type=UGFFI55&iid=%(iid)s"
            "&os_version=0&version_code=58932&version_name=5.8.9.32")
MGET_AID = 3040

_CM_PRIME = int(
    "ffffffffffffffffc90fdaa22168c234c4c6628b80dc1cd129024e088a67cc74"
    "020bbea63b139b22514a08798e3404ddef9519b3cd3a431b302b0a6df25f14374fe1356d6d51c245"
    "e485b576625e7ec6f44c42e9a637ed6b0bff5cb6f406b7edee386bfb5a899fa5ae9f24117c4b1fe6"
    "49286651ece45b3dc2007cb8a163bf0598da48361c55d39a69163fa8fd24cf5f83655d23dca3ad96"
    "1c62f356208552bb9ed529077096966d670c354e4abc9804f1746c08ca237327ffffffffffffffff", 16)
_CM_PRIME_MINUS_1 = _CM_PRIME - 1
_CM_HANDSHAKE_KEY = REGISTER_KEY_MASTER   # ac25c67ddd8f38c1b37a2348828e222e（复用）


def _cm_handshake():
    """做一次 CM 握手，返回 (key_b64, priv)。priv 解密响应正文时要用。"""
    priv_bytes = rnd(32)
    priv = int.from_bytes(priv_bytes, "big") % _CM_PRIME_MINUS_1
    pub = pow(2, priv, _CM_PRIME)
    pub_bytes = pub.to_bytes((pub.bit_length() + 7) // 8, "big")
    iv = rnd(16)
    ct = aes_cbc_encrypt(pkcs7_pad(pub_bytes, 16), _CM_HANDSHAKE_KEY, iv)
    key_b64 = b64e(iv + ct)
    return key_b64, priv


def _cm_decrypt(priv, server_key_b64, content_b64):
    """用 CM 握手的私钥解一章正文，返回 UTF-8 文本。"""
    server = int.from_bytes(b64d(server_key_b64), "big")
    shared = pow(server, priv, _CM_PRIME)
    sb = shared.to_bytes((shared.bit_length() + 7) // 8, "big")
    aes_key = sb[:32]
    blob = b64d(content_b64)
    iv, ct = blob[:16], blob[16:]
    plain = pkcs7_unpad(aes_cbc_decrypt(ct, aes_key, iv), 16)
    return plain.decode("utf-8", "replace")


def fetch_mget_raw(item_ids, device, retries=2):
    """新正文接口：一次 mget 拉若干章，返回 {item_id: {"title","bookName","author","text"}}。

    内部完成 CM 握手 + 解密 + clean_content（正文已经是纯文本）。
    失败分类沿用旧的语义：Throttled=限流/风控，ApiError(kind=api)=接口变化，
    ApiError(kind=net)=网络。
    """
    ids = [str(x) for x in item_ids if x]
    if not ids:
        return {}
    last = None
    for attempt in range(retries + 1):
        key_b64, priv = _cm_handshake()
        url = MGET_URL % {"device_id": device["deviceId"], "iid": device["installId"]}
        body = json.dumps({"book_id": "", "item_ids": ids, "key": key_b64},
                          separators=(",", ":"))
        query = url.split("?", 1)[1]
        stub = md5_hex(body)
        ts = int(time.time())
        headers = {"User-Agent": UA, "Content-Type": "application/json; charset=utf-8",
                   "x-ss-req-ticket": str(ts * 1000), "x-khronos": str(ts),
                   "x-ss-stub": stub}
        headers["x-argus"] = argus_get_sign(query_string=query, stub_hex=stub, timestamp=ts,
                                             device_id=device["deviceId"],
                                             install_id=device["installId"], aid=MGET_AID)
        headers["x-ladon"] = ladon_encrypt(ts, LICENSE_ID, MGET_AID, rnd(4))
        try:
            code, resp = http_request(url, data=body.encode("utf-8"), headers=headers, timeout=15)
        except Exception as exc:
            last = ApiError("mget 网络失败：%s" % str(exc)[:80])
            time.sleep(0.3 * (attempt + 1))
            continue
        if code != 200:
            last = ApiError("mget HTTP %s" % code, kind="api")
            time.sleep(0.3 * (attempt + 1))
            continue
        text = resp.decode("utf-8", "replace")
        if not text.strip():
            raise Throttled("mget 返回空响应（设备号限量或被风控）")
        try:
            root = json.loads(text)
        except ValueError:
            last = ApiError("mget 返回非 JSON：%r" % text[:80], kind="api")
            time.sleep(0.3 * (attempt + 1))
            continue
        if root.get("code") not in (0, None):
            if str(root.get("code")) == "-1":
                raise Throttled("mget 请求过于频繁")
            last = ApiError("mget 业务错误 code=%s %s"
                            % (root.get("code"), str(root.get("message"))[:60]), kind="api")
            time.sleep(0.3 * (attempt + 1))
            continue
        infos = ((root.get("data") or {}).get("item_infos")) or {}
        out = {}
        for iid, item in infos.items():
            item = item or {}
            ck = str(item.get("content") or "")
            sk = str(item.get("key") or "")
            title = str(item.get("title") or "")
            if not ck or ck == "Invalid" or not sk:
                continue
            try:
                txt = _cm_decrypt(priv, sk, ck)
            except Exception:
                continue
            nd = item.get("novel_data") or {}
            out[str(iid)] = {"title": title,
                             "bookName": str(nd.get("book_name") or ""),
                             "author": str(nd.get("author") or ""),
                             "text": clean_content(txt)}
        if out:
            return out
        # 没解出任何一章：可能是这一批全被风控，当限流
        raise Throttled("mget 没有解出正文（设备号额度用完或被风控）")
    if isinstance(last, ApiError):
        raise last
    raise ApiError("mget 不可用：%s" % (type(last).__name__,))


BATCH_MAX = 30          # batch_full 一次最多 30 章带正文（接口已下线，仅作上限参考）

# 批量接口是否还活着。2026-12 实测：所有接入点上的 batch_full 都固定返回
# {"code":110,"data":{},"message":"ERROR"}，甚至换成正确路径发同样请求也是这个码，
# 说明上游把带正文批量下发整个关掉了（用官方「缓存全本」也一样）。撞上这个码
# 说明不是限流，再退避、再换设备号都没用，只会白等，所以直接判定为下线，
# 本次进程内不再尝试，调用方改走单章接口。
_batch_state = {"dead": os.environ.get("TND_BATCH", "1") == "0"}


class BatchGone(IOError):
    """批量接口已下线（或配置成单章模式），调用方应改走 fetch_raw。"""


def batch_available():
    return not _batch_state["dead"]


def kill_batch(reason=""):
    if not _batch_state["dead"]:
        _batch_state["dead"] = True
        sys.stderr.write("batch_full 不可用（%s），改用单章接口\n" % reason)


def fetch_batch_raw(item_ids, device):
    """一次拿多章密文（手机端「缓存全本」走的就是这条路）。

    返回 {item_id: raw}，只包含真拿到正文的章；桶快空时同批里有些章会是空的，
    调用方把缺的挑出来下一批再要就行。req_type=1 是必须的，缺了会 101009。
    接口已下线时抛 BatchGone。
    """
    ids = [str(x) for x in item_ids if x][:BATCH_MAX]
    if not ids:
        return {}
    if len(ids) == 1:
        return {ids[0]: fetch_raw(ids[0], device)}
    if _batch_state["dead"]:
        raise BatchGone("批量接口已关闭")
    # base_query 作为签名输入，批量接口必须沿用原来那套参数（device_type=Honor10、
    # version_code=66.9）；新增的接入点上的单章接口验证过也认这套参数。
    query = "&".join(base_query(device) + ["item_ids=%s" % ",".join(ids),
                                           "req_type=1"])
    headers = {"User-Agent": UA, "Accept": "application/json"}
    headers.update(sign_headers(query_string=query, device_id=device["deviceId"],
                                install_id=device["installId"]))
    code, resp = http_request(BATCH_URL + "?" + query, headers=headers)
    text = resp.decode("utf-8", "replace").strip()
    if code != 200 or not text:
        # 非 200：接入点暂时故障，交给调用方按网络错误重试；空体：限额
        if code != 200:
            raise ApiError("批量接口 HTTP %s" % code)
        raise Throttled("批量接口返回空响应（额度用完或被风控）")
    try:
        payload = json.loads(text)
    except ValueError:
        kill_batch("返回非 JSON: %r" % text[:60])
        raise BatchGone("批量接口返回非 JSON")
    pcode = payload.get("code")
    if pcode in (110, 404) or (payload.get("message") or "").upper() in ("ERROR", "NOT_FOUND"):
        kill_batch("code=%s %s" % (pcode, payload.get("message")))
        raise BatchGone("批量接口返回 %s" % pcode)
    if pcode == -1:
        raise Throttled("批量接口请求过于频繁")
    if pcode not in (0, None):
        raise ApiError("批量接口业务错误 code=%s" % pcode)
    data = payload.get("data") or {}
    out = {}
    for iid, node in data.items():
        node = node or {}
        content = str(node.get("content") or "")
        # 风控返回 content="Invalid"（非空非密文），跳过这章，别送进解密报 padding 错
        if not content or content == "Invalid":
            continue
        novel = node.get("novel_data") or {}
        out[str(iid)] = {
            "secretKey": str(node.get("key") or device.get("secretKey") or ""),
            "encryptKey": str(node.get("ttEncryptKey") or ""),
            "title": str(node.get("title") or ""),
            "content": content,
            "nextItemId": str(novel.get("next_item_id") or ""),
            "bookId": str(novel.get("book_id") or ""),
            "bookName": str(novel.get("book_name") or ""),
            "author": str(novel.get("author") or ""),
        }
    return out


def fetch_chapter(item_id, device):
    """一步到位版（保留给单章阅读、测试脚本用）。"""
    raw = fetch_raw(item_id, device)
    raw["content"] = decrypt_content(
        raw["content"], raw.get("encryptKey") or raw.get("secretKey") or device["secretKey"])
    return raw


def clean_content(html_text):
    """把正文 HTML 片段转成纯文本段落。"""
    import re
    import html as _html
    s = re.sub(r"<header>.*?</header>", "", html_text, flags=re.S)
    s = re.sub(r"<footer>.*?</footer>", "", s, flags=re.S)
    s = re.sub(r"</?article>", "", s)
    s = re.sub(r"<p[^>]*>", "\n", s)
    s = re.sub(r"</p>", "", s)
    s = re.sub(r"<[^>]+>", "", s)
    s = s.replace("\\u003c", "").replace("\\u003e", "")
    # 解码 HTML 实体：番茄正文里的半角双引号常以 &#34; 等形式出现，不解码就会
    # 以字面 &#34; 显示成乱码（中文弯引号是原字符，本来就正常）。放在去标签之后。
    s = _html.unescape(s)
    lines = [ln.strip() for ln in s.split("\n")]
    return "\n".join(ln for ln in lines if ln)
