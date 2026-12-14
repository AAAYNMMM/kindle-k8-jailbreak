# -*- coding: utf-8 -*-
"""把仓库里备份的番茄阅读与 KUAL 扩展推回 Kindle。

设备恢复出厂设置后，USB 连电脑（盘符通常是 D:\\），跑：

    python tools/restore_to_kindle.py D:\\
    python tools/restore_to_kindle.py D:\\ --dry-run     # 只看会写哪些文件
    python tools/restore_to_kindle.py D:\\ --only tnd    # 只推番茄阅读

这个脚本只搬我们自己写的东西：/tnd 下的代码、extensions 下的 KUAL 菜单脚本。
python3、KUAL、MRPI、KOReader、KPPfix 的补丁字节码都不入库，最后会打印待办清单。
"""
import argparse
import os
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
BACKUP = os.path.join(REPO, "backup")

# 设备上的扩展目录名与仓库里的目录名不一定同音同形，这里显式对应
EXT_MAP = [
    ("backup/extensions/tomato-reader", "extensions/tomato-reader"),
    ("backup/extensions/wifi-transfer", "extensions/wifi-transfer"),
    ("backup/extensions/koreader", "extensions/koreader"),
    ("backup/extensions/MRInstaller", "extensions/MRInstaller"),
    ("tools/kppfix", "extensions/KPPfix"),
    ("tools/otablock", "extensions/OTAblock"),
    ("backup/mkk", "mkk"),
]

TODO = [
    "python3（kindle-python 0.15.N r18981）装到 /mnt/us/python3",
    "KUAL（coplate）解压到根目录，跑一次 ;log mrpi 注册菜单",
    "KOReader 解压到 /mnt/us/koreader（extensions/koreader 只是启动壳）",
    "KPPfix：进 KUAL → 1. 提取原始文件，电脑端生成补丁后再 apply",
    "OTAblock：进 KUAL →「OTA 封锁」→ 1. 三层封堵",
]


def is_kindle_root(path):
    return (os.path.isdir(os.path.join(path, "extensions"))
            or os.path.isdir(os.path.join(path, "documents")))


def force_writable(path):
    """FAT32 上从 Windows 复制的文件常带只读位，覆盖前先摘掉。"""
    try:
        os.chmod(path, 0o666)
    except OSError:
        pass


def copy_one(src, dst):
    """写一个文件。原地覆盖被设备占住时，删掉重建——FAT32 上这条路走得通。"""
    force_writable(dst)
    try:
        shutil.copy2(src, dst)
        return
    except PermissionError:
        pass
    try:
        os.remove(dst)
    except FileNotFoundError:
        pass
    except OSError as exc:
        sys.exit("写不进 %s：%s\n先在 KUAL 里「停止服务」，拔线重插后再试。" % (dst, exc))
    shutil.copy2(src, dst)


def copy_tree(src, dst, dry=False, skip=()):
    n = 0
    for root, dirs, files in os.walk(src):
        rel = os.path.relpath(root, src)
        dirs[:] = [d for d in dirs if d not in skip and d != "__pycache__"]
        out = dst if rel == "." else os.path.join(dst, rel)
        if not dry:
            os.makedirs(out, exist_ok=True)
        for f in files:
            if f.endswith(".pyc"):
                continue
            d = os.path.join(out, f)
            if dry:
                print("    + %s" % os.path.relpath(d, dst))
                n += 1
                continue
            copy_one(os.path.join(root, f), d)
            n += 1
    return n


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("root", help="Kindle 挂载盘符，例如 D:\\")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--only", choices=["tnd", "ext"], help="只推番茄代码或只推扩展")
    a = ap.parse_args()

    root = os.path.abspath(a.root)
    if not os.path.isdir(root):
        sys.exit("找不到目录：%s" % root)
    if not is_kindle_root(root):
        sys.exit("%s 看着不像 Kindle 根目录（没有 extensions/ 或 documents/）" % root)

    total = 0

    if a.only in (None, "tnd"):
        print("[1/3] 番茄阅读代码 -> %s" % os.path.join(root, "tnd"))
        total += copy_tree(os.path.join(BACKUP, "tnd"), os.path.join(root, "tnd"),
                           a.dry_run, skip=("config",))
        cfg = os.path.join(root, "tnd", "data")
        if not a.dry_run:
            os.makedirs(cfg, exist_ok=True)
        print("[2/3] 书单配置 -> %s" % cfg)
        for f in ("meta.json", "books.json"):
            s = os.path.join(BACKUP, "tnd", "config", f)
            if not os.path.exists(s):
                continue
            if a.dry_run:
                print("    + %s" % os.path.join(cfg, f))
                continue
            copy_one(s, os.path.join(cfg, f))
            total += 1

    if a.only in (None, "ext"):
        print("[3/3] KUAL 扩展")
        for s_rel, d_rel in EXT_MAP:
            s = os.path.join(REPO, s_rel)
            if not os.path.isdir(s):
                continue
            print("  %-28s -> %s" % (s_rel, d_rel))
            total += copy_tree(s, os.path.join(root, d_rel), a.dry_run)
        print("  KOReader 插件 azwreader.koplugin（读 AZW3 用）")
        total += copy_tree(os.path.join(REPO, "tools", "third_party", "azwreader.koplugin"),
                           os.path.join(root, "koreader", "plugins", "azwreader.koplugin"),
                           a.dry_run)

    print("\n%s：%d 个文件" % ("将写入" if a.dry_run else "已写入", total))
    if not a.dry_run:
        print("\n还需要手动补的：")
        for i, t in enumerate(TODO, 1):
            print("  %d. %s" % (i, t))
        print("\n补充：/tnd/data 里不放设备身份，首次启动会自动注册新设备号；"
              "书籍缓存也不备份，书会自动重新下。")


if __name__ == "__main__":
    main()
