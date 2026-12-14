# WiFi 传书 / wifi-transfer

Kindle 端跑一个网页服务，电脑或手机浏览器打开就能把电子书直接传进 `documents/`。

- 上游项目：<https://github.com/mzlogin/kual-wifi-transfer>（MIT）
- 本目录版本：1.3.0-k8，针对 5.16.x 固件做过适配；1.3 起可在同一页面「上传代码（番茄模块）」，见下文

## 前置条件：python3

上游插件靠 python3 运行，Kindle 原厂固件**没有** python3，必须先装：

1. 下载 `kindle-python`（MobileRead 的 NiLuJe 包，或书伴的镜像）
2. 解压后把 `Update_python3_0.xx.N_install_pw2_and_up.bin` 放进 Kindle 根目录的 `mrpackages/`
3. Kindle 上打开 KUAL → `Helper` → `Install MR Packages`
   （或在搜索框输入 `;log mrpi` 回车）
4. 装完会自动重启，出现 `Success` 字样才算成功

装好后先点本扩展的 **「4. 环境检查」**，屏幕显示 `python3 OK` 就可以用了。

## 用法

1. KUAL → `WiFi 传书` → `1. 开始传书`
2. Kindle 屏幕会显示 `http://192.168.x.x:8000`
3. 电脑/手机浏览器打开这个地址，选文件，点上传
4. 回到 Kindle 书架，书就在里面了

服务是后台进程，退出 KUAL 不会中断；不用时点 `2. 停止服务`，或直接重启 Kindle。

### 上传番茄模块代码

页面第二张卡片「上传代码（番茄模块）」只接受白名单文件名（`reader.py`、`tndlib.py`、`mobilib.py`、`azwlib.py`、`selfupdate.py`、`run.sh`、`update.sh`、`start.sh`、`stop.sh`、`common.sh`、`wifi.sh`、`main.py`），分别写到 `/mnt/us/tnd/` 或扩展目录；上传 `reader.py` / `tndlib.py` / `mobilib.py` / `azwlib.py` / `run.sh` 后会自动清 `__pycache__` 并重启番茄阅读服务。.sh 里的 CRLF 会自动转成 LF。

> 该服务没有鉴权，只应在同一 WiFi 下临时开启；用完记得停止。

## 与原版的差异

| 项目 | 原版 | 这里 |
| --- | --- | --- |
| 进程管理 | 依赖 `lsof`（设备上常常没有） | pidfile，不依赖外部命令 |
| 运行方式 | 前台阻塞，KUAL 卡住 | `setsid` 后台，KUAL 立即返回 |
| 上传落盘 | 逐行 readline | 按 `Content-Length` 精确截断，大文件快 |
| 文件名 | 直接拼接，可能带路径 | 只取 basename，拒绝目录穿越 |
| 格式限制 | 无 | 只收电子书扩展名，防止 `.bin` 被当更新包 |
| 页面 | 极简表单 | 显示 IP、剩余空间、最近文件 |

## 排障

- 日志：`/var/tmp/wifi-transfer.log`
- 端口：8000（被占用就改 `main.py` 里的 `BIND_PORT` 与 `wifi.sh` 里的 `PORT`）
- 上传后书架没有：Kindle 索引有延迟，锁屏再唤醒一次通常就出来了
- 手机连不上：确认手机和 Kindle 在同一个 WiFi，且路由器没开 AP 隔离
