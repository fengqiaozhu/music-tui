# MUSIC · Studio Terminal Music Player

<p align="center">
  <img src="assets/demo.gif" alt="music-tui demo" width="900" />
</p>

一款 **零外部播放器依赖** 的全屏 Hi-Fi 工作室风格终端音乐播放器（TUI），基于 Python + [Textual](https://github.com/Textualize/textual) 与内嵌 [miniaudio](https://github.com/irmen/pyminiaudio) 构建，直连系统原生音频后端（macOS CoreAudio / Linux ALSA·Pulse / Windows WASAPI），自带 **1024 点实时 FFT 频谱仪**、**同步滚动 LRC 歌词** 与 **HTTP Range 无损 FLAC 流式拖动**。

---

## 特性一览

- **零外部播放器依赖**：无需安装 `mpv`、`ffmpeg` 或任何虚拟声卡，内嵌 `miniaudio` 原生解码 **FLAC / MP3 / WAV / Vorbis** 并直出系统音频设备；直接解析 FLAC `STREAMINFO` 头实时展示真实采样率与位深（如 `44.1kHz 24b`）。
- **真·1024 点实时 FFT 频谱仪（RTA）**：从实时送往声卡的 Float32 PCM 样本直接做 Radix-2 FFT，划分为 **24 组对数频段（43 Hz – 16 kHz）**，带重力下落**峰值保持帽（Peak Hold）**；按 `v` 或鼠标点击可在 **紧凑频谱 + 歌词 / 沉浸大频谱（带 `0d / -18 / -48` 分贝标尺）/ 隐藏** 三态间切换。
- **Hi-Fi 工作室界面与单色几何图标**：哑光深黑（Warm Obsidian）+ 信号朱红（`#F06434`）+ 拉丝金无损标识，全单色等宽几何图标（零系统彩色 Emoji 割裂感），配备旋转黑胶唱片、动态声波徽标与搜索流光骨架屏（Skeleton Shimmer）。
- **流式分块预取与秒级拖动**：内置 256 KB 分块 LRU 缓存 + 后台顺序预取，支持 HTTP `206 Range` 无损流拖动，进度条和任意歌词行均支持**鼠标直接点击跳转**。
- **一体化工作流**：单屏完成多音源检索、播放队列管理（列表循环 / 单曲循环 / 顺序 / 随机）、后台无损下载入库与曲库浏览；同时兼容一次性 CLI 命令与传统 REPL 模式。

---

## 安装

需要 Python 3.10+。推荐使用 [`uv`](https://docs.astral.sh/uv/) 一键全局安装（自动隔离环境，不污染系统 Python）：

```bash
# 直接从 GitHub 安装
uv tool install git+https://github.com/fengqiaozhu/music-tui.git
```

或克隆仓库本地安装：

```bash
git clone https://github.com/fengqiaozhu/music-tui.git
cd music-tui
./install.sh
# 或：pip install .
```

---

## 配置

创建 `~/.config/music-online/config.json`（参考 [`config.example.json`](config.example.json)），指向你的 `music-api` 服务地址与密钥（支持局域网或 Tailscale 等组网地址）：

```bash
mkdir -p ~/.config/music-online
cat > ~/.config/music-online/config.json <<'EOF'
{
  "url": "http://127.0.0.1:8331",
  "key": "your-api-key"
}
EOF
chmod 600 ~/.config/music-online/config.json
```

也可通过环境变量覆盖：

```bash
export MUSIC_API_URL="http://127.0.0.1:8331"
export MUSIC_API_KEY="your-api-key"
```

---

## 使用方法

```bash
music                    # 启动全屏 Studio TUI 播放器
music -q 周杰伦 晴天      # 启动 TUI 并立即搜索
music search 晴天         # 一次性 CLI 搜索
music play 晴天           # 一次性 CLI 搜索并播放第一条
music download 晴天       # 一次性 CLI 下载第一条到服务端曲库
music --repl             # 传统命令行交互模式
```

### TUI 快捷键与鼠标操作

| 按键 / 操作 | 功能 | 按键 / 操作 | 功能 |
| :--- | :--- | :--- | :--- |
| `/` / `Esc` | 聚焦搜索框 / 返回列表 | `Enter` | 播放选中曲目 |
| `Space` | 暂停 / 继续 | `a` / `Shift+A` | 单首 / 全部加入队列 |
| `←` / `→` | 快退 / 快进 5 秒（`[` / `]` 为 15 秒） | `n` / `p` | 下一首 / 上一首 |
| `-` / `+` / `M` | 音量减 / 音量加 / 静音 | `m` | 切换播放模式（列表/单曲/顺序/随机） |
| `s` / `f` | 切换音源 / 音质筛选（支持搜索中实时重搜） | `v` | 切换频谱模式（紧凑 / 沉浸大频谱 / 隐藏） |
| `d` | 后台下载当前曲目到服务端曲库 | `x` / `Shift+C` | 队列移除单首 / 清空队列 |
| `Tab` / `1` `2` `3` | 切换 搜索 / 队列 / 曲库 | `L` / `q` | 显隐右侧面板 / 退出 |
| **点击进度条** | 直接跳转到对应播放时间 | **点击歌词行** | 直接跳转到该句歌词时间点 |

---

## 项目结构

```text
music-tui/
├── src/music_tui/     # 全屏 TUI 客户端与内嵌 miniaudio + FFT 播放引擎
├── api/               # 配套 music-api 服务端（搜歌/流/歌词/下载，Docker 部署见 api/README.md）
├── assets/demo.gif    # 终端界面与实时频谱演示动图
├── pyproject.toml     # Python 打包配置
├── install.sh         # 本地一键安装脚本
└── config.example.json
```

---

## License

[MIT](LICENSE)
