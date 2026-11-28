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
  languagebreak_log.txt       越狱过程完整日志（含 root 提权与 uks 替换记录）
  version.txt                 设备版本信息
  pres_state_manifest.txt     越狱前用户文件全量清单
  pres_state_count.txt        清单条目数

tools/
  kppfix/                     KUAL 扩展：去掉「云端不可用／必须注册」弹窗
    config.xml  menu.json
    bin/extract.sh            提取 /app/KPPMainApp/js/KPPMainApp.js.hbc（只读）
    bin/boottest.sh           开机前 bind mount 补丁（一次性任务，自动撤销）
    bin/apply.sh              永久写入
    bin/restore.sh            还原原版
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
| 一次性开机挂载（推荐先试） | `bin/boottest.sh` | 否 | 再开机一次即还原（任务会自我删除） |
| 永久写入 | `bin/apply.sh` | 是 | `bin/restore.sh` |
| 手工 bind mount | `mount --bind patched target && restart kppmainapp` | 否 | 重启 |

⚠️ **不要用 `restart kppmainapp` 验证**。从 KUAL 里重启书库进程会落到「欢迎使用 Kindle」首启路由且触摸不响应，看起来像打坏了，其实是这个动作本身的问题。要验证就走 `boottest.sh`，走真实开机流程。

⚠️ **永久写入前必须先卸掉 bind mount**。若开机测试的挂载还在（点是第 3 项前没重启），会发生两件事：

```
mv: can't rename '...KPPMainApp.js.hbc.new': Device or resource busy
```

内核不允许 `rename` 覆盖一个挂载点，系统分区其实一个字节都没写；而随后的 `md5sum` 会**读穿挂载**，读到的仍是补丁内容，于是校验通过、提示成功、自动重启——重启后挂载消失，文件回到原版，看上去就是「永久应用无效」。

所以 `apply.sh` / `restore.sh` 都先 `umount` 目标，并且用 `/proc/mounts` 确认它已不是挂载点，才允许写入和校验。`status.sh` 可随时区分「临时挂载中」与「已写入磁盘」。

⚠️ **必须保留 `/app/KPPMainApp/js/KPPMainApp.js.hbc` 的原件**（`extract.sh` 会存到 `extensions/KPPfix/files/`）。打坏了用 `restore.sh` 一键回原版。

## 未包含的文件

| 文件 | 原因 |
|---|---|
| `update_kindle_8th_5.16.2.1.1.bin`（249 MB，官方回退固件） | GitHub 单文件 100 MB 上限；可从亚马逊官方固件源重新下载 |
| `KPPMainApp.js.hbc.orig` / `.patched`（各 2.9 MB） | 亚马逊专有字节码，不入库；用 `extract.sh` 随时从自己设备重新提取 |
| KUAL / MRPI / KOReader 安装包（88 MB） | 上游 release 直接下载，无需镜像 |
| 书籍文件（.azw3 / .mobi / .azw） | 版权原因，已从备份中移除 |
| `driveinfo.calibre` / `metadata.calibre` | 含本机路径与书单，隐私原因不上传 |

## 还原路径

| 想撤销 | 做法 |
|---|---|
| 弹窗补丁 | KUAL →「去掉「必须注册」弹窗」→「4. 还原原版」 |
| OTA 封堵 | KUAL →「OTA 封锁」→「3. 恢复升级能力」 |
| 整个越狱 | 把官方 `update_kindle_8th_5.16.2.1.1.bin` 放根目录，`;log mrpi` 之外的正常升级流程刷回 |

## 许可与致谢

- 越狱：[notmarek/LanguageBreak](https://github.com/notmarek/LanguageBreak)（1.0.2.1）
- 菜单框架：[KUAL](https://github.com/KindleModding/KUAL)（coplate 版）
- 阅读器：[KOReader](https://github.com/koreader/koreader)
- 弹窗补丁思路与 `patch_kpp.py`：[Schweik7/kindle-tweaks](https://github.com/Schweik7/kindle-tweaks)（GPL-3.0-or-later）
- Hermes 字节码工具：[P1sec/hermes-dec](https://github.com/P1sec/hermes-dec)

本仓库自有脚本以 MIT 许可发布；`tools/third_party/` 下的代码遵循其原始许可，见 [NOTICE.md](tools/third_party/NOTICE.md)。
