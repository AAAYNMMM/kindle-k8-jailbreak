# Kindle 8 (K8) 越狱与维护备份

国行 **Kindle 第八代（2016 入门版，K8）** 在固件 **5.16.2.1.1** 上的越狱、OTA 封堵、去注册弹窗，以及自建「番茄阅读」下载服务的完整记录与备份。

> 本仓库不包含受版权保护的书籍文件，也不包含亚马逊的原始二进制文件；补丁均由设备自身文件在本地生成，方法与脚本公开。

## 内容一览

- **越狱**：LanguageBreak 1.0.2.1 + hotfix，完整操作记录见 `docs/操作清单.md`
- **OTA 封堵**：三层封堵（`otav3`/`otaupd` 空壳 + 阻断下载目录 + 清残留），KUAL 菜单一键开关
- **去注册弹窗**：修补书库界面 `KPPMainApp.js.hbc`，去掉「云端不可用／必须注册」弹窗
- **番茄阅读（tnd）**：自建下载服务，把连载正文拉到本地打包成 **分卷 MOBI**（每卷 500 章；追更的新章另开「更新卷」，每卷 ≤50 章）供 Kindle 原生阅读器打开，同时开 8080 端口供 KOReader 走 OPDS 阅读；支持 WiFi 更新代码（从 GitHub 拉取，或手机网页上传 .py）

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
  tnd/               番茄阅读下载服务：reader.py + tndlib.py + mobilib.py（MOBI 写出）+ selfupdate.py（GitHub 更新）+ run.sh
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

Kindle 联网后从 KUAL 启动，纯 Python 3 标准库实现：拉取连载正文、本地解密、按分卷打包成 MOBI 进 `documents/`（原生阅读器直接打开），同时提供 OPDS 供 KOReader 阅读。追更走增量，只补新章。

分卷规则：主卷每 500 章一卷，命名 `书名(卷一).mobi`、`书名(卷二).mobi` …（mobi 内的书名元数据同名）；书更新后新出的章单独进「更新卷」`书名(更新卷一).mobi`、`书名(更新卷二).mobi` …，每卷最多 50 章，放满开新卷。

> 试过手写 KF8/AZW3 写出，因 KF8 结构复杂，K8 原生阅读器打开会卡死重启，已放弃 AZW3，统一用 MOBI6（K8 原生和 KOReader 都原生支持，翻页省电）。

## WiFi 更新代码

两种方式都不用连 USB：

1. **Kindle 自己从 GitHub 拉取**：KUAL →「番茄阅读」→「3. 从 GitHub 更新代码（需 WiFi）」。`tnd/selfupdate.py` 按白名单从 `AAAYNMMM/kindle-k8-jailbreak` 的 `main` 分支拉取 `reader.py`、`tndlib.py`、`mobilib.py`、扩展脚本等，与本地比对后原子替换，核心文件有变化会自动重启服务。按 `fastly.jsdelivr.net → gcore.jsdelivr.net → ghproxy.net → raw.githubusercontent.com → cdn.jsdelivr.net → gh-proxy.com` 顺序回退（Kindle 在国内网络下前两个可用；raw/cdn.jsdelivr 常被重置）；所有源都连不上时连续失败即中止（不会傻等）。进度和结果显示在 Kindle 屏幕上（eips，英文：`TND update: DONE/already up to date/FAILED`），完整日志：`/mnt/us/tnd/selfupdate.log`。
2. **手机网页上传**：KUAL →「WiFi 传书」→ 启动服务，手机浏览器打开页面，在「上传代码（番茄模块）」里选下载好的 .py/.sh。只认白名单文件名（`reader.py`、`tndlib.py`、`mobilib.py`、`azwlib.py`、`selfupdate.py`、`run.sh`、`update.sh`、`start.sh`、`stop.sh`、`common.sh`、`wifi.sh`、`main.py`），写入固定位置，上传 `reader.py` 等核心文件后自动重启番茄服务。注意该服务无鉴权，只在需要时开启，用完在 KUAL 里停掉。

> 远程操控（可选）：KOReader 自带 SSH 插件（`/mnt/us/koreader/dropbear`，端口 2222）。在 `/mnt/us/koreader/settings.reader.lua` 里加 `["SSH_autostart"] = true`、`["SSH_allow_no_password"] = true`，打开一次 KOReader 后即可在局域网用 `ssh -p 2222 root@<kindle-ip>` 登录（同网段）。

## 还原

- 弹窗补丁 / OTA 封堵：KUAL 菜单内一键还原
- 越狱后从零还原：按 `docs/操作清单.md` 越狱 → 装 KUAL/python3/KOReader → 跑 `python tools/restore_to_kindle.py D://`

## 许可与致谢

- 越狱 [notmarek/LanguageBreak](https://github.com/notmarek/LanguageBreak) · 菜单 [KUAL](https://github.com/KindleModding/KUAL) · 阅读器 [KOReader](https://github.com/koreader/koreader)
- 弹窗补丁思路 [Schweik7/kindle-tweaks](https://github.com/Schweik7/kindle-tweaks) · Hermes 工具 [P1sec/hermes-dec](https://github.com/P1sec/hermes-dec)

本仓库自有脚本以 MIT 许可发布；`tools/third_party/` 下代码遵循其原始许可。
