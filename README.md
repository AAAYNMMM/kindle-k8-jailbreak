# Kindle 8 (K8) 越狱与维护备份

一台国行 **Kindle 第八代（2016 入门版，K8）** 在固件 **5.16.2.1.1** 上的越狱、OTA 封堵、以及去掉「必须注册」弹窗的完整记录与备份。

> 本仓库**不包含**任何受版权保护的书籍文件，也**不包含**亚马逊的原始二进制文件。所有补丁均由设备自身文件在本地生成，方法与脚本在此公开，二进制不入库。

## 设备信息

| 项 | 值 |
|---|---|
| 型号 | Kindle 第八代（2016 入门版 / K8），SoC 为 NXP i.MX6SL（ARMv7） |
| 序列号 | `G000K9**********`（已脱敏） |
| 固件 | 5.16.2.1.1（K8 末版），`002-juno_16020101_eanab_heisenberg-409749` |
| 存储 | 4 GB，用户分区 3.04 GB（FAT32） |
| 越狱 | LanguageBreak 1.0.2.1 + hotfix（zh-Hans-CN） |
| 组件 | MRPI 1.7.N-r19303、KUAL（coplate c6ac782）、KOReader v2026.07.1 |

K8 是 2016 年的入门机型，**不是 Android 设备**，USB 只暴露大容量存储（`VID_1949&PID_0004`），没有 fastboot/ADB，因此无法刷 Android。它跑的是亚马逊定制的 Linux。

## 目录

```
backup/
  documents/                  阅读索引快照（.sdr / .apnx / .mbp1 / .phl）
  tnd/                        番茄阅读（自研下载服务）：代码 + 运行脚本
    reader.py                 自带 Web/OPDS 服务的下载器（http.server，纯标准库）
    tndlib.py                 番茄接口：设备注册、签名、AES 解密、单章/批量取正文
    mobilib.py                MOBI6 读写（Kindle 原生阅读器直接打开）
    epublib.py                EPUB 打包（给 KOReader 用）
    run.sh                    启动器：找 python3、配 LD_LIBRARY_PATH、前台跑 reader.py
    config/meta.json          书单（书名/作者/章数）
    config/books.json         已加入书库的书号
  mkk/                        MKK（ixtab 的开发者证书套件）：KUAL 能启动的前提，出厂重置会丢
  extensions/                 KUAL 扩展快照（除 KPPfix/OTAblock，见 tools/）
    tomato-reader/            番茄阅读的 KUAL 菜单壳（启动/停止/状态）
    wifi-transfer/            无线传输小工具
    koreader/                 KOReader 的 KUAL 启动壳（真正的程序在 /mnt/us/koreader）
    MRInstaller/              MRPI（上游 1.7.N-r19303）
    KUAL.cfg                  KUAL 用户配置
  languagebreak_log.txt       越狱过程完整日志（含 root 提权与 uks 替换记录）
  version.txt                 设备版本信息
  pres_state_manifest.txt     越狱前用户文件全量清单
  pres_state_count.txt        清单条目数

tools/
  restore_to_kindle.py        一键推回：把 backup/ 里的东西写回设备（支持 --dry-run）
  kppfix/                     KUAL 扩展：去掉「云端不可用／必须注册」弹窗
    config.xml  menu.json
    bin/extract.sh            提取 /app/KPPMainApp/js/KPPMainApp.js.hbc（只读）
    bin/switch.sh             统一入口：boottest / apply / restore，两种补丁风味
    bin/status.sh             当前是原版、官方补丁还是保守版，以及是否临时挂载
    bin/diag.sh               只读诊断，把设备侧日志汇总成 /mnt/us/kppdiag.txt
  otablock/                   KUAL 扩展：OTA 升级封堵
    bin/block.sh              三层封堵
    bin/status.sh             屏显当前状态
    bin/restore.sh            恢复升级能力
  patch_all.py                KPPMainApp.js.hbc 补丁生成（按函数名定位，不依赖偏移）
  third_party/
    patch_kpp.py              上游同名脚本，见 NOTICE.md

docs/
  操作清单.md                 越狱全过程操作记录（序列号已脱敏）
```

## 三个关键技术点

### 1. 越狱（LanguageBreak）

走演示模式通道：`;enter_demo` → 演示菜单「导入内容」(Sideload Content) → 「销售设备」(Resell Device) → 长按电源键 → 语言选中文触发漏洞 → 装 hotfix。

会清空设备用户文件，所以**先备份**。越狱只改文件系统、不写 bootloader；最坏情况卡在演示模式，可用 `;demo → 转售` 或恢复出厂退出。

### 2. OTA 封堵（三层）

固件 ≥ 5.11 的机器不能只靠 `update.bin.tmp.partial` 目录，需要同时处理升级程序：

1. `/usr/bin/otav3`、`/usr/bin/otaupd` → 备份为 `.bck`，原位替换成 `#!/bin/sh` + `/bin/true` 空壳
2. 根目录建立同名**目录** `update.bin.tmp.partial`，阻断下载落地
3. 清理已下载的 `update*.bin`

封堵后可以关闭飞行模式正常联网，不会被后台升级抹掉越狱。

### 3. 去掉「云端不可用／必须注册」弹窗

**成因**：中国区 Kindle 商店 2023 年 6 月关停，设备无法注册。从 5.14.2 固件起，书库界面在 `componentDidMount` / `componentDidUpdate` 里调用 `IsDeviceRegistered()`，返回假就弹出「云端不可用 —— 您必须注册 Kindle 方可查看和下载云端内容」。关网络、改设置都没用，因为它只认真实注册下发的凭证。

**做法**：书库界面 `KPPMainApp.js.hbc` 是 React Native 打包出的 **Hermes 字节码**。找到函数 `invokeDeviceNotRegisteredDialog`，把开头 4 字节改成：

```
LoadConstUndefined r0    ; 立即返回 undefined
Ret r0
```

再重算文件末尾 20 字节的 SHA1（Hermes 文件末尾是前文的 SHA1，运行时其实不校验，但重算后反编译工具能正常解析）。

在本机固件上实测（字节码版本 84，`LoadConstUndefined=0x70`、`Ret=0x58`）：

| 函数 | 偏移 | 原始字节 | 补丁后 |
|---|---|---|---|
| `invokeDeviceNotRegisteredDialog` #6931 | `0x170260` | `27 00 00 2c` | `70 00 58 00` |
| `invokeDeviceNotRegisteredDialog` #7878 | `0x18f443` | `27 00 00 2c` | `70 00 58 00` |

本机 bundle 里该模块存在两份副本，**两处都要打**。偏移仅对 `G000K9` 这一批 K8 / 5.16.2.1.1 有效，其他机型请用 `tools/patch_all.py` 按函数名重新生成，不要套用偏移。

#### 三种生效方式

| 方式 | 命令 | 是否改系统分区 | 撤销方式 |
|---|---|---|---|
| 状态检查 | `bin/status.sh` | 否 | — |
| 一次性开机挂载（推荐先试） | `bin/switch.sh boottest regpatch` | 否 | 再开机一次即还原（任务会自我删除） |
| 永久写入 | `bin/switch.sh apply regpatch` | 是 | `bin/switch.sh restore` |
| 保守版（只改 `IsDeviceRegistered`） | 上面两条把 `regpatch` 换成 `regtrue` | 同上 | 同上 |
| 手工 bind mount | `mount --bind patched target && restart kppmainapp` | 否 | 重启 |

`regpatch` 是官方补丁（连 `invokeDeviceNotRegisteredDialog` 一起改），`regtrue` 是保守版（只让注册判定返回真），出问题先退保守版。

⚠️ **不要用 `restart kppmainapp` 验证**。从 KUAL 里重启书库进程会落到「欢迎使用 Kindle」首启路由且触摸不响应，看起来像打坏了，其实是这个动作本身的问题。要验证就走 `switch.sh boottest`，走真实开机流程。

⚠️ **永久写入前必须先卸掉 bind mount**。若开机测试的挂载还在（点是第 3 项前没重启），会发生两件事：

```
mv: can't rename '...KPPMainApp.js.hbc.new': Device or resource busy
```

内核不允许 `rename` 覆盖一个挂载点，系统分区其实一个字节都没写；而随后的 `md5sum` 会**读穿挂载**，读到的仍是补丁内容，于是校验通过、提示成功、自动重启——重启后挂载消失，文件回到原版，看上去就是「永久应用无效」。

所以 `switch.sh apply` / `switch.sh restore` 都先 `umount` 目标，并且用 `/proc/mounts` 确认它已不是挂载点，才允许写入和校验。`status.sh` 可随时区分「临时挂载中」与「已写入磁盘」。

⚠️ **必须保留 `/app/KPPMainApp/js/KPPMainApp.js.hbc` 的原件**（`extract.sh` 会存到 `extensions/KPPfix/files/`）。打坏了用 `switch.sh restore` 一键回原版。

## 番茄阅读（tnd）

设备上跑的一个自建下载服务：Kindle 联网后从 KUAL 启动，它把连载正文拉下来，在本地打包成一本
MOBI 放进 `documents/`，Kindle 原生阅读器直接打开；同时对外开 8080 端口，KOReader 走 OPDS 也能看。

- **纯 Python 3 标准库**（`http.server` / `http.client` / 手写 AES 与 SM3），不装任何第三方包
- 正文是 AES-128-CBC 密文，密钥来自设备注册；解密是纯 Python 查表实现，3.3 KB 一章约 3 ms
- 下载走服务端的 `batch_full` 批量接口：**一次最多 30 章**，桶满时整包给、桶快空时一包里只给一两章，
  所以策略是「给多少吃多少、缺的下包再补」，实测 1100 余章约 58 秒（约 22 章/秒）；
  一章一请求的老写法只有 2.8 章/秒，还会撞限流进 60–900 秒惩罚
- 追更是增量的：MOBI 只补新章（旧正文整段平移、只重排目录页），1500 章 0.04 秒

依赖三件套：

| 组件 | 设备位置 | 来源 |
|---|---|---|
| python3 3.9.8 | `/mnt/us/python3` | kindle-python `0.15.N r18981`（上游 release） |
| 代码 | `/mnt/us/tnd` | 本仓库 `backup/tnd` |
| KUAL 菜单 | `/mnt/us/extensions/tomato-reader` | 本仓库 `backup/extensions/tomato-reader` |

启动：KUAL →「番茄阅读」→「启动服务」。首次启动会自动注册一个设备号，存在 `data/device.json`。

## 未包含的文件

| 文件 | 原因 |
|---|---|
| `update_kindle_8th_5.16.2.1.1.bin`（249 MB，官方回退固件） | GitHub 单文件 100 MB 上限；可从亚马逊官方固件源重新下载 |
| `KPPMainApp.js.hbc.orig` / `.patched`（各 2.9 MB） | 亚马逊专有字节码，不入库；用 `extract.sh` 随时从自己设备重新提取 |
| KUAL / KOReader 安装包（88 MB） | 上游 release 直接下载；MRPI 本体已作为扩展快照入库 |
| 书籍文件（.azw3 / .mobi / .azw） | 版权原因，已从备份中移除 |
| 番茄阅读的章节缓存（`/mnt/us/tnd/data/cache`、`data/epub`，各约 12 MB） | 正文版权；空手启动会自己重新下 |
| `/mnt/us/tnd/data/device.json`（设备号与解密密钥） | 凭证不入库；首次启动自动注册新设备号 |
| `/mnt/us/python3`（148 MB）、`/mnt/us/koreader`（102 MB） | 上游 release 直接解压即可，不必镜像 |
| `driveinfo.calibre` / `metadata.calibre` | 含本机路径与书单，隐私原因不上传 |

## 还原路径

| 想撤销 | 做法 |
|---|---|
| 弹窗补丁 | KUAL →「去掉「必须注册」弹窗」→「3. 还原原版」 |
| OTA 封堵 | KUAL →「OTA 封锁」→「3. 恢复升级能力」 |
| 整个越狱 | 把官方 `update_kindle_8th_5.16.2.1.1.bin` 放根目录，`;log mrpi` 之外的正常升级流程刷回 |

### 恢复出厂设置之后（从零还原到当前状态）

按顺序做，前四步是环境、后一步是本仓库的备份：

1. **越狱**：按 [docs/操作清单.md](docs/操作清单.md) 走一遍 LanguageBreak + hotfix（K8 需要先降级到可越狱固件，清单里有记录）
2. **装 KUAL**：解压到根目录，跑一次 `;log mrpi` 注册菜单（MRPI 与 MKK 都在第 5 步由脚本一起推，
   没有 MKK 的 `developer.keystore`，KUAL 点了不会起）
3. **装 python3 与 KOReader**：kindle-python `0.15.N r18981` → `/mnt/us/python3`；KOReader → `/mnt/us/koreader`
4. **OTA 封堵**：KUAL →「OTA 封锁」→「1. 三层封堵」（封完仍可随时恢复）
5. **推回本仓库的备份**（USB 连电脑，盘符按实际改）：

```bash
python tools/restore_to_kindle.py D:// --dry-run   # 先看会写哪些
python tools/restore_to_kindle.py D://            # 真推
```

这一步会写 `/mnt/us/tnd`（下载器代码 + 书单）、`/mnt/us/mkk`（KUAL 依赖）、
`/mnt/us/extensions/{tomato-reader,wifi-transfer,koreader,MRInstaller,KPPfix,OTAblock}`，
共 49 个文件。若提示 `Permission denied`，先在 KUAL 里「停止服务」、拔线重插再跑（脚本会退而
删掉重建，FAT32 上能绕过设备端的占用）。

推完拔线，在 Kindle 上 **KUAL →「番茄阅读」→「启动服务」**，书会按 `data/meta.json` 里的书单
自己重新下（章节缓存不备份）。

> `data/device.json` 不在备份里：首次启动会重新注册一个设备号。原来那个设备号当天下载过猛被
> 服务端记了长惩罚，换新的反而更干净。

6. **KPP 弹窗补丁**（可选）：KUAL →「KPP」→「1. 提取原始文件」，电脑端 `python tools/patch_all.py`
   生成补丁，回设备 `switch.sh apply regpatch`。

## 许可与致谢

- 越狱：[notmarek/LanguageBreak](https://github.com/notmarek/LanguageBreak)（1.0.2.1）
- 菜单框架：[KUAL](https://github.com/KindleModding/KUAL)（coplate 版）
- 阅读器：[KOReader](https://github.com/koreader/koreader)
- 弹窗补丁思路与 `patch_kpp.py`：[Schweik7/kindle-tweaks](https://github.com/Schweik7/kindle-tweaks)（GPL-3.0-or-later）
- Hermes 字节码工具：[P1sec/hermes-dec](https://github.com/P1sec/hermes-dec)

本仓库自有脚本以 MIT 许可发布；`tools/third_party/` 下的代码遵循其原始许可，见 [NOTICE.md](tools/third_party/NOTICE.md)。
