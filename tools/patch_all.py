import hashlib, importlib, sys
from io import BytesIO
from hermes_dec.parsers.hbc_file_parser import HBCReader

TARGET = "invokeDeviceNotRegisteredDialog"
src, dst = sys.argv[1], sys.argv[2]
data = bytearray(open(src, "rb").read())

assert hashlib.sha1(data[:-20]).digest() == bytes(data[-20:]), "原文件末尾 SHA1 不符"

r = HBCReader(); r.read_whole_file(BytesIO(bytes(data)))
ver = r.header.version
ops = importlib.import_module(f"hermes_dec.parsers.hbc_opcodes.hbc{ver}")
undef, ret = ops.LoadConstUndefined.opcode, ops.Ret.opcode
print(f"字节码版本 {ver} | LoadConstUndefined=0x{undef:02x} Ret=0x{ret:02x}")

hits = [(i, h) for i, h in enumerate(r.function_headers)
        if r.strings[h.functionName] == TARGET]
if not hits:
    sys.exit(f"没找到 {TARGET}")
print(f"命中 {len(hits)} 处，全部打补丁：")

patch = bytes([undef, 0, ret, 0])
for fid, h in hits:
    off = h.offset
    print(f"  #{fid} 0x{off:x} 原 {data[off:off+4].hex(' ')} -> {patch.hex(' ')}  ({h.bytecodeSizeInBytes}B)")
    assert h.bytecodeSizeInBytes >= 4
    data[off:off+4] = patch

data[-20:] = hashlib.sha1(data[:-20]).digest()
open(dst, "wb").write(data)

# 复核：重新解析补丁版，确认结构完好且两处都已改写
chk = bytearray(open(dst, "rb").read())
r2 = HBCReader(); r2.read_whole_file(BytesIO(bytes(chk)))
ok = all(bytes(chk[h.offset:h.offset+4]) == patch for _, h in hits)
print("重新解析:", "通过" if len(r2.function_headers) == r.header.functionCount else "异常")
print("补丁落位:", "是" if ok else "否")
print("尾 SHA1:", "已重算且匹配" if hashlib.sha1(chk[:-20]).digest() == bytes(chk[-20:]) else "不匹配")
print("原版 md5:", hashlib.md5(open(src,'rb').read()).hexdigest())
print("补丁 md5:", hashlib.md5(bytes(chk)).hexdigest())
print("字节数:", len(chk), "(原", len(data), ")")
