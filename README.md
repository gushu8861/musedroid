# MuseDroid — 面向 Meta Muse 云端电脑的超轻量双模 Linux 安卓模拟器

**MuseDroid** 是专为受限 Linux 云端电脑（如 **Meta Muse Secure VM** 的 `systemd-nspawn` 零特权容器，2 vCPU / 8 GiB RAM）设计的**极小内存、极小存储、双模融合安卓手机软件**。

它让你的 Muse 拥有一台专属的、可视化可交互的安卓手机——Muse 可以在自带 Chromium 浏览器中直接观看、点按使用，也可以通过 CLI / HTTP API 自主操作，而你也能随时同步观看他的手机屏幕。

---

## 为什么采用「双模融合 + 极致微缩」架构？

Meta Muse 的云端电脑运行在隔离的 `systemd-nspawn` User Namespace 容器中，通常**没有 `/dev/kvm` 硬件虚拟化，也没有宿主机内核 `binder` 驱动**。传统方案（Android Studio Emulator / Waydroid / 完整 Docker 方案）要么无法启动，要么轻松吃掉 4–8 GB 磁盘与 2–4 GB 运存。

MuseDroid 通过双模架构同时解决「极小占用」「流畅观看」与「原生 `.apk` 支持」：

| 维度 | 模式 1：轻量虚拟安卓手机（默认常驻） | 模式 2：真安卓微缩引擎（按需唤醒） |
| :--- | :--- | :--- |
| **运行内存 (RSS)** | **~25–35 MB**（零 Node/Electron，纯 Python 3 标准库） | **512 MB**（32位/Go 极致档）/ **1024 MB**（64位推荐，开 `free-page-reporting` 实占 ~450–650 MB） |
| **磁盘占用** | **~350 KB** 程序本体 + 增量压缩 SQLite | **~350–600 MB** 只读 `zstd` 压缩底座 + **~0.2 MB** 初始 CoW 增量盘 |
| **CPU 占用** | 几乎 0%（事件驱动） | 闲置自动先 `balloon` 缩容再 `stop` 冻结至 **0% CPU**；无观众自动停止 zlib 压缩 |
| **核心能力** | 拟真安卓桌面、移动浏览器（含 SSRF 防护阅读模式绕过防嵌套）、64KB 流式影院、备忘录、消息/日记、相册、PWA、闹钟、计算器 | 自动探测最佳后端：`QEMU-KVM` > `Redroid` > **零特权 `QEMU-TCG` (`Westmere`+`virtio-rng`+`virtio-vga`)** > `远程 ADB` > `实验性 ATL`；内置 `uiautomator` 无障碍 `@ref` 语义点击 + 原生 MCP 服务 |
| **离线 / 防火墙兼容** | **100% 离线零外部 CDN**；CLI 自动绕过 `HTTP_PROXY` 适配 Sentinel 防火墙 | 纯用户态 SLIRP + 自动 Sentinel 宿主机代理中继（`10.0.2.2`），免 `CAP_NET_ADMIN` |

---

## 核心内存、运存与存储压缩技术

1. **零依赖纯标准库服务端**：后端、RFC 6143 VNC/RFB 帧流解码器、纯 Python PNG 编码器、RFC 6455 WebSocket 服务端全部基于 Python 3 标准库，砍掉 Electron、Node `node_modules`、SDL/GTK/X11 等数百 MB 依赖。
2. **zstd 只读底座 + 稀疏 CoW 增量盘**：通过 `scripts/build_micro_image.sh` 将安卓镜像压为 `zstd` 只读 `qcow2`，日常读写全部落在极小增量盘 `android-overlay.qcow2` 上，挂载 `discard=unmap,detect-zeroes=unmap` 实时打洞回收空间；支持一键 `musedroid compact` 二次压缩与 0.1 秒恢复出厂。
3. **无头 VNC 增量脏矩形推流**：QEMU 使用 `-display none -vnc 127.0.0.1:1` 彻底省去宿主桌面显存；前端浏览器利用原生 `DecompressionStream('deflate')` 解码脏矩形，带宽与内存极低。
4. **QMP 闲置自动冻结 + VirtIO 内存气球**：无人操作达到阈值（默认 120 秒）后自动发送 `stop` + `balloon` 缩容，CPU 立刻归零；点击屏幕或调用 API 时自动 `cont` 毫秒唤醒。
5. **安卓内部压榨调优**：内置 `scripts/optimize_android_adb.sh` 与一键按钮，将分辨率锁定在 `360x640 @ 160dpi`、关闭全部过渡动画、限制后台缓存进程数为 2、清理系统缓存。

---

## 快速部署（Meta Muse Linux 云端电脑）

### 1. 零特权极速安装（~260 KB 磁盘，立即启用虚拟手机模式）
```bash
git clone https://github.com/gushu8861/musedroid.git
cd musedroid
bash install.sh --minimal
musedroid serve --daemon --profile ultra_micro
```
> 若希望零镜像立即体验「真安卓实时画面推流与触控反馈」，可直接启动内置模拟真安卓流：
> ```bash
> musedroid serve --daemon --demo
> ```
> 若云端环境未安装 `git`，也可以直接一行下载并解压：
> ```bash
> curl -L https://github.com/gushu8861/musedroid/archive/refs/heads/main.tar.gz | tar -xz && cd musedroid-main && bash install.sh --minimal
> ```
在 Muse 自带的 Chromium 浏览器中打开 **`http://127.0.0.1:8765`** 即可观看与使用！随时可用 `musedroid stop` 优雅停止后台服务。

### 2. 启用本地真安卓 `.apk` 微缩引擎（可选）
```bash
# 安装精简版 QEMU（跳过所有桌面 GUI 膨胀包）与 ADB
bash install.sh --with-qemu

# 将轻量 Android-x86 / LineageOS-x86 镜像压制为 zstd 只读底座 + 稀疏增量盘
bash scripts/build_micro_image.sh /path/to/android-x86-minimal.img

# 启动服务并在页面点击「真安卓引擎 -> 唤醒真安卓」
musedroid serve --profile ultra_micro
```

### 3. 远程真安卓极轻桥接模式（Muse 端 < 20 MB 内存流畅跑大型 App）
如果 Muse 容器无 KVM 且希望 60 FPS 流畅运行抖音/B站/微信等大型 `.apk`，可在右侧面板的「高级连接」填入备用安卓手机或外部云手机的 `IP:5555`（或在启动时加 `--remote-adb <host:port>`），MuseDroid 将仅作为极轻观看与操控终端。

---

## Muse 自主操控指令（CLI & REST API）

可以将 [scripts/muse_skill_prompt.md](scripts/muse_skill_prompt.md) 的内容直接发给 Muse，让它学会操作自己的手机：

```bash
musedroid serve --daemon --profile ultra_micro  # 后台守护启动（适配 Muse 临时 Shell，不卡终端）
musedroid stop                                  # 优雅停止后台守护进程
musedroid probe                                 # 探测 Linux 容器/KVM/Binder/QEMU/Cgroup 内存限制
musedroid brief                                 # 极简低 Token 状态摘要（专为 Muse AI 省上下文）
musedroid status                                # 查看内存、磁盘与手机状态
musedroid logs                                  # 查看 QEMU / 守护进程最近日志
musedroid mode virtual | android                # 切换轻量虚拟手机 / 真安卓引擎
musedroid open browser --target-url https://... # 打开移动浏览器访问网页
musedroid open video --target-url https://...   # 打开影院观看视频（64KB 分块流式推流）
musedroid note add "标题" "正文"                 # 写备忘录
musedroid msg send "你好！" --sender Muse        # 在手机里发消息/写日记
musedroid engine start [--backend demo-rfb]     # 启动真安卓或内置模拟真安卓流
musedroid engine freeze | wake | stop           # 冻结(先气球缩容再停vCPU)/唤醒/停止
musedroid ui [--all]                            # 提取安卓无障碍 UI 控件树 (@e1..@eN，省 10x Token)
musedroid tap --text "允许" / --ref @e1         # 语义精准点按控件（无需盲猜像素）
musedroid tap 180 320                           # 坐标点击真安卓屏幕
musedroid swipe 180 500 180 150                 # 滑动真安卓屏幕
musedroid key home                              # 发送安卓按键 (home/back/recent/enter)
musedroid text "hello"                          # 向真安卓输入文本（支持 UTF-8 剪贴板粘贴）
musedroid screenshot phone.png                  # 抓取实时真安卓 PNG 截屏
musedroid push local.jpg                        # 推送文件到安卓 /sdcard/Download/
musedroid pull /sdcard/Download/a.txt ./a.txt   # 从安卓拉取文件到本地
musedroid reader https://news.ycombinator.com   # 移动端阅读模式抓取网页（绕过禁止 iframe）
musedroid apk install demo.apk                  # 64KB 流式上传并推送安装 .apk（零内存峰值）
musedroid mcp                                   # 启动零依赖 JSON-RPC 2.0 MCP 服务（也支持 HTTP POST /mcp）
musedroid compact                               # 一键压缩 SQLite 与 qcow2 磁盘空间
```

---

## 项目结构

- `musedroid.py` / `musedroid` — 统一 CLI 与轻量后台服务入口
- `core/config.py` — 极致微缩 / 紧凑 / 均衡三档内存磁盘配置
- `core/probe.py` — Linux 容器（`systemd-nspawn`/userns）、KVM、Binder、QEMU、内存/磁盘探测器
- `core/storage.py` — 增量回收 SQLite 虚拟手机持久化存储
- `core/rfb_bridge.py` — 纯 Python RFC 6143 VNC/RFB 帧流客户端与零依赖 PNG 编码器
- `core/adb_bridge.py` — ADB 控制与安卓内部内存压榨调优模块
- `core/engine.py` — 多后端真安卓编排器（QMP 冻结/气球/快照 + zstd CoW 镜像管理）
- `core/phone_os.py` — 双模手机状态机与事件同步中心
- `core/server.py` — 纯标准库多线程 HTTP + 原生 RFC 6455 WebSocket 推流服务
- `web/` — 零外部依赖离线手机界面与资源监控控制台
- `scripts/` — 镜像 zstd 压制脚本、ADB 调优脚本与 Muse 提示词卡
- `tests/` — 全链路自动化测试与本地模拟 VNC 帧流测试服务器
