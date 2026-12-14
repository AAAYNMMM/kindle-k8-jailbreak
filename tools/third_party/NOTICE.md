# 第三方代码说明

## tools/third_party/patch_kpp.py

来源：<https://github.com/Schweik7/kindle-tweaks>（`tools/patch_kpp.py`）

作者：Schweik7

许可：GNU General Public License v3.0 or later（GPL-3.0-or-later）

用途：定位 Hermes 字节码中的 `invokeDeviceNotRegisteredDialog` 函数，把开头 4 字节改为
`LoadConstUndefined r0; Ret r0`，并重算文件末尾的 SHA1。

本项目未修改其逻辑，原样收录以便复现。按 GPL-3.0 要求，此处保留来源与许可声明；
若需再分发，请遵循 GPL-3.0-or-later 全文。

## 运行时依赖

- [hermes-dec](https://github.com/P1sec/hermes-dec) — 解析 Hermes HBC 字节码，用于取得函数偏移与操作码表

## 上游项目

- [notmarek/LanguageBreak](https://github.com/notmarek/LanguageBreak)
- [KindleModding/KUAL](https://github.com/KindleModding/KUAL)
- [koreader/koreader](https://github.com/koreader/koreader)
- [KindleModding/WinterBreak](https://github.com/KindleModding/WinterBreak)（hotfix 参考）

## tools/third_party/azwreader.koplugin/

来源：<https://github.com/Darthagnon/azwreader-koreader>（`azwreader.koplugin/`，v0.10.1）

许可：GNU General Public License v3.0 or later（GPL-3.0-or-later，见该目录 LICENSE）

用途：KOReader 插件，给 KOReader 增加 AZW3（KF8）文档支持（注册 `azw3` provider，
把 KF8 解成 HTML 后交给 crengine 渲染，目录可用）。安装到设备的
`/mnt/us/koreader/plugins/azwreader.koplugin/` 后，KOReader 才能在文件管理器里看到并打开
番茄阅读生成的 .azw3。

注意：该插件读取 AZW3 时会在 `/mnt/us/koreader/cache/azwreader/` 生成 HTML 缓存。
