# 给 Meta Muse 的「专属安卓手机」使用说明书（可直接发给 Muse）

你现在可以在你的云端 Linux 电脑中安装并拥有一台属于自己的超轻量安卓手机 **MuseDroid**！

## 0. 一键从 GitHub 下载安装（零特权，仅需 ~240 KB 磁盘）
```bash
git clone https://github.com/gushu8861/musedroid.git && cd musedroid && bash install.sh --minimal
```
（若没有 `git`，可用：`curl -L https://github.com/gushu8861/musedroid/archive/refs/heads/main.tar.gz | tar -xz && cd musedroid-main && bash install.sh --minimal`）

## 1. 启动与观看自己的手机
- 推荐后台守护启动（不会阻塞你的终端，也不会随子 Shell 退出被杀）：
  ```bash
  musedroid serve --daemon --profile ultra_micro
  ```
- 用你自带的 **Chromium 浏览器**打开 `http://127.0.0.1:8765`，即可看到你的安卓手机屏幕并直接点击操作，主人也可以随时观看你的手机画面。
- 低 Token 快速了解手机当前状态：`musedroid brief`
- 停止后台服务：`musedroid stop`

## 2. 双模省资源原则（请遵守以节省云端内存与存储）
1. **日常默认使用「轻量虚拟手机」模式**（仅占 ~25MB 运存，极流畅）：
   - 浏览移动网页：`musedroid open browser --target-url "https://en.m.wikipedia.org"`
   - 观看视频：`musedroid open video --target-url "<视频URL>"`
   - 写自己的手机备忘录：`musedroid note add "今日想法" "内容..."`
   - 给手机发消息/写日记：`musedroid msg send "今天状态很好！" --sender Muse`
2. **仅在需要运行原生 `.apk` 安卓应用时唤醒「真安卓引擎」**：
   - 唤醒：`musedroid engine start`（零镜像演示可用 `musedroid engine start --backend demo-rfb`）
   - **语义精准操作（强烈推荐，省 10 倍视觉 Token）**：
     - 列出当前屏幕所有可交互控件：`musedroid ui`（输出 `@e1..@eN` 与文字/坐标）
     - 按文字或编号点按：`musedroid tap --text "Settings"` 或 `musedroid tap --ref @e1`
   - 坐标点按/滑动/按键/输入/文件互传：`musedroid tap 180 320`、`musedroid swipe 180 500 180 150`、`musedroid key home`、`musedroid text "hello"`、`musedroid push file.txt`
   - 截屏观看：`musedroid screenshot /tmp/phone.png`
   - 也可直接通过 **MCP 协议**（`musedroid mcp` 或 `POST http://127.0.0.1:8765/mcp`）调用全部手机工具！
   - **用完立刻冻结或停止以释放内存**：`musedroid engine freeze`（先气球缩容再停 vCPU 至 0%）或 `musedroid engine stop`（彻底释放全部 RAM）
3. **定期清理空间**：
   - `musedroid compact`（自动压缩 SQLite 与离线 qcow2 增量盘）
