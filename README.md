# Kindle 8 (K8) 越狱与维护备份

国行 **Kindle 第八代（2016 入门版，K8）** 在固件 **5.16.2.1.1** 上的越狱、OTA 封堵、去注册弹窗，以及自建「番茄阅读」下载服务的完整记录与备份。

> 本仓库不包含受版权保护的书籍文件，也不包含亚马逊的原始二进制文件；补丁均由设备自身文件在本地生成，方法与脚本公开。

## 内容一览

- **越狱**：LanguageBreak 1.0.2.1 + hotfix，完整操作记录见 `docs/操作清单.md`
- **OTA 封堵**：三层封堵（`otav3`/`otaupd` 空壳 + 阻断下载目录 + 清残留），KUAL 菜单一键开关
- **去注册弹窗**：修补书库界面 `KPPMainApp.js.hbc`，去掉「云端不可用／必须注册」弹窗
- **番茄阅读（tnd）**：自建下载服务，把连载正文拉到本地打包成 MOBI 供 Kindle 原生阅读器打开，同时开 8080 端口供 KOReader 走 OPDS 阅读

## 设备信息

| 项 | 值 |
|---|---|
| 型号 | Kindle 第八代（2016 入门版 / K8），NXP i.MX6SL（ARMv7） |
| 固件 | 5.16.2.1.1（K8 末版） |
| 存储 | 4 GB，用户分区 3.04 GB（FAT32） |
| 组件 | MRPI、KUAL、KOReader v2026.07.1 |

## 目录

```
backup/
  documents/         阅读索引快照（.sdr / .apnx / .mbp1 等）
  tnd/               番茄阅读下载服务：reader.py + tndlib.py + mobilib.py + epublib.py + run.sh
  mkk/               KUAL 依赖的开发者证书套件
  extensions/        KUAL 扩展（tomato-reader / wifi-transfer / koreader / KPPfix / OTAblock 等）
  languagebreak_log.txt  越狱完整日志

tools/
  restore_to_kindle.py   一键推回设备（--dry-run 可先预览）
  kppfix/            去注册弹窗补丁扩展
  otablock/          OTA 封堵扩展
  patch_all.py       弹窗补丁生成脚本

docs/
  操作清单.md        越狱全过程操作记录
```

## 番茄阅读（tnd）

Kindle 联网后从 KUAL 启动，纯 Python 3 标准库实现：拉取连载正文、本地解密、打包成 MOBI 进 `documents/`（原生阅读器直接打开），同时提供 OPDS 供 KOReader 阅读。追更走增量，只补新章。

## 还原

- 弹窗补丁 / OTA 封堵：KUAL 菜单内一键还原
- 越狱后从零还原：按 `docs/操作清单.md` 越狱 → 装 KUAL/python3/KOReader → 跑 `python tools/restore_to_kindle.py D://`

## 许可与致谢

- 越狱 [notmarek/LanguageBreak](https://github.com/notmarek/LanguageBreak) · 菜单 [KUAL](https://github.com/KindleModding/KUAL) · 阅读器 [KOReader](https://github.com/koreader/koreader)
- 弹窗补丁思路 [Schweik7/kindle-tweaks](https://github.com/Schweik7/kindle-tweaks) · Hermes 工具 [P1sec/hermes-dec](https://github.com/P1sec/hermes-dec)

本仓库自有脚本以 MIT 许可发布；`tools/third_party/` 下代码遵循其原始许可。
