# XLDrivers（小粒桌面驱动）

> **AI Sphere Butler 的 Windows 桌面端** —— 让全能管家「小粒」住进你的屏幕，能听、能看、能替你操作电脑。

[![主项目](https://img.shields.io/badge/主项目-AI--Sphere--Butler-blue)](https://github.com/latiaoge/AI-Sphere-Butler)
[![数字人形象](https://img.shields.io/badge/数字人形象-LiveAvatar-green)](https://github.com/TigerHH6866/LiveAvatar)
[![演示视频](https://img.shields.io/badge/演示视频-哔哩哔哩-00A1D6)](https://www.bilibili.com/video/BV1rDmdzaEM3)

## 演示视频

<p align="center">
  <a href="https://www.bilibili.com/video/BV1rDmdzaEM3" title="在哔哩哔哩观看：小粒XLDrivers开源项目演示">
    <img src="docs/screenshots/demo-video-cover.jpg" alt="小粒XLDrivers开源项目演示视频封面" width="70%" />
  </a>
</p>

<p align="center"><sub>▶ <a href="https://www.bilibili.com/video/BV1rDmdzaEM3">哔哩哔哩：小粒XLDrivers开源项目演示</a>（约 2 分钟）—— 透明悬浮数字人在桌面上「接话」，WorkBuddy 在底层执行</sub></p>

## 界面预览

<p align="center">
  <img src="docs/screenshots/idle-avatar-bar.png" alt="XLDrivers 收起态：透明全身数字人悬浮桌面与顶部麦克风胶囊" width="49%" />
  <img src="docs/screenshots/expanded-panel.png" alt="XLDrivers 展开态：双击数字人展开透明无边框输入与聊天面板" width="49%" />
</p>

<p align="center"><sub>左：收起态 —— 透明全身数字人「小粒」悬浮桌面 + 顶部麦克风胶囊「点击或按 Ctrl 说话」 · 右：展开态 —— 双击形象出现透明无边框面板（输入消息 / 发送 / 停 / 打断）</sub></p>

## 与主项目的关系

XLDrivers 是 [AI-Sphere-Butler](https://github.com/latiaoge/AI-Sphere-Butler) 的桌面端衍生项目。主项目描绘的是全场景 AI 全能管家「小粒」—— 跨设备、跨场景、能思考、能交流、能替主人办事；XLDrivers 负责把「小粒」真正落到 **Windows 桌面**上：

- 透明悬浮的全身数字人形象 + 顶部麦克风胶囊/字幕条；
- 全局语音交互、对话、主动看屏与电脑操作；
- 可作为主项目「任何屏幕都能承载小粒」愿景中的 PC 桌面形态。

## 数字人形象与素材来源

本项目使用的数字人形象、模型与前端推理方案来自开源项目 **[TigerHH6866/LiveAvatar](https://github.com/TigerHH6866/LiveAvatar)**（浏览器端 ONNX Runtime Web 推理 + 微笑口型数字人）。

- 数字人形象模型的**所有权归 LiveAvatar 作者所有**；
- 仅可用于研究、学习、演示，**不可直接商用**；
- 如需商用或训练自己的数字人形象，请通过 LiveAvatar 仓库联系原作者；
- 本项目未对 LiveAvatar 的模型与素材主张任何额外权利，相关权利与限制以原项目说明为准。

## 主要特性

- **透明桌面数字人**：Electron 透明无边框悬浮窗，收起态为 9:16 全身小人，双击展开透明无底框面板（输入、聊天气泡、历史），`Esc` 收起。
- **顶部麦克风条**：屏幕顶端居中的 Skydive 风格胶囊，显示聆听/识别/思考/播报状态，并实时滚动显示「你：…」与回答字幕。
- **全局语音热键**：低级键盘钩子监听单独轻按 `Ctrl`（不依赖窗口焦点），切换麦克风开始/结束说话；顶部胶囊也可点击。
- **本地语音识别**：默认使用 `models/faster-whisper-small`（faster-whisper small，CTranslate2 CPU int8），VAD 过滤静音噪声；旧 Paraformer 模型作为兜底；也可配置阿里云 Qwen-Audio-ASR。
- **语音合成**：优先 edge-tts（带词级时间戳），断网自动退到 Windows SAPI 本地语音。
- **本地优先的对话大脑**：
  - L0 规则：打开浏览器 / 网址 / 搜索 / 启动本机已装软件 / 界面操作口令直接分流；
  - L1 局域网快脑：可选 Ollama / OpenAI 兼容接口（默认 `qwen3.5:9b`），判断是否要操作屏幕、选中界面候选控件；
  - L2 WorkBuddy CLI：调用本机 `codebuddy` CLI 处理多步任务，支持流式过程与摘要播报。
- **看屏操作（GUI Agent）**：抓屏 + Windows UIA 候选枚举 + 编号标注图，模型只选候选编号；点击前后校验前台/控件/像素/焦点；操作期间自动把数字人悬浮窗降层，避免挡住目标窗口；任务截图自动遮罩数字人自身形象。
- **本机软件目录**：启动时扫描开始菜单、桌面快捷方式、注册表卸载项与 `Get-StartApps`，说「打开 XX」可直接启动，不依赖盲点桌面图标。
- **隐私与安全**：无云端强依赖、配置与日志默认落在本机；删除/支付/密码等敏感操作直接拒绝；不把 API Key 写入日志。

## 本机运行配置（实测环境）

以下为项目开发与实际运行验证时的硬件环境（不含设备 ID、产品 ID 等个人标识）：

| 项目 | 配置 |
|---|---|
| 处理器 | Intel(R) Core(TM) i5-14400 @ 2.50 GHz |
| 内存 | 32.0 GB RAM（31.7 GB 可用） |
| 显卡 | Intel(R) UHD Graphics 730（128 MB，核显即可，无需独立显卡） |
| 存储 | 932 GB SSD（KINGSTON SNV3S1000G） |
| 系统 | Windows 64 位（基于 x64 的处理器） |
| 触控/手写笔 | 无 |

> 数字人口型推理在浏览器端通过 WebGPU/WASM 完成，因此没有独显也能运行；首次加载会多花几秒编译管线。

## 项目结构

```text
XLDrivers/
├── client/                      # 浏览器端数字人（WebGPU/WASM 推理、口型、抠像合成）
│   ├── app.js / worker.js
│   ├── index.html / style.css
│   └── vendor/ort/              # ONNX Runtime Web 运行时（随包）
├── desktop/                     # Electron 透明桌面壳
│   ├── main.js / preload.js
│   ├── renderer/                # 人物窗 + 双击展开面板
│   ├── bar/                     # 顶部麦克风条与字幕
│   ├── package.json
│   ├── start-desktop.bat        # 正式启动入口（先起 7861 服务再开桌面窗）
│   └── restart-desktop.bat
├── server/                      # Flask 后端（端口 7861）
│   ├── app.py                   # HTTP API / 静态资源 / 健康检查
│   ├── asr.py                   # 语音识别（faster-whisper / Paraformer / 云端）
│   ├── chat.py / workbuddy_cli.py / local_llm.py / brain_router.py
│   ├── computer_use.py / ui_candidates.py / desktop_exec.py / desktop_actions.py
│   ├── app_catalog.py / hotkey.py / screen.py / local_tts.py / speech_text.py
│   └── key.py                   # 可选云端凭据（默认空值）
├── config/
│   └── config.json              # 对话大脑配置（已清空密钥，需自行填写）
├── models/                      # 口型模型、视觉模型、语音识别模型
├── assets/                      # 数字人形象素材（LiveAvatar）
├── docs/screenshots/            # README 界面预览截图
├── tools/ffmpeg/                # 随包 ffmpeg（麦克风识别与 TTS 转码）
├── deploy-desktop.bat           # 一键部署/检查
├── start.bat                    # 仅启动浏览器端服务
├── requirements.txt
└── README.md
```

## 快速开始

### 1. 环境准备

- Windows 10/11 64 位；
- Python 3.11 64 位（已加入 PATH）；
- Node.js 18+（含 npm）；
- 首次运行需要联网安装 Python/Node 依赖。

### 2. 一键部署

双击或在终端运行：

```bat
deploy-desktop.bat
```

国内网络可使用清华镜像：

```bat
deploy-desktop.bat mirror
```

脚本会创建 `.venv`、安装 `requirements.txt` 依赖、在 `desktop/` 安装 Electron，并检查必需文件；之后会自动启动桌面端。仅检查环境可运行：

```bat
deploy-desktop.bat check
```

### 3. 填写配置

编辑 `config/config.json`：

```json
{
  "workbuddy_api": {
    "api_key": "",
    "cli_path": "",
    "node_path": "",
    "model": "Hy4 flash",
    "internet_env": "internal",
    "workdir": "",
    "timeout": 600,
    "session_id": ""
  },
  "local_llm": {
    "api_base": "http://127.0.0.1:11434/api/chat",
    "api_key": "",
    "language_model": "qwen3.5:9b",
    "vision_model": "qwen3.5:9b",
    "timeout": 8,
    "keep_alive": "30m"
  }
}
```

- `workbuddy_api.api_key`：使用 WorkBuddy CLI 作为对话/任务大脑时必填；`cli_path`、`node_path` 留空会自动探测本机 WorkBuddy 安装目录。
- `local_llm.api_base`：可选局域网/本机快脑（Ollama 的 `/api/chat` 或兼容接口），默认指向本机 `127.0.0.1:11434`；留空则禁用快脑，走 L0 规则 + WorkBuddy CLI。
- 云端语音（可选）：在 `server/key.py` 或环境变量中配置 `ALIYUN_TTS_API_KEY`、`ALIYUN_TTS_VOICE` 等；不配置时使用本地 faster-whisper 与 edge-tts/SAPI。
- **请勿把填入真实密钥后的 `config/config.json` / `server/key.py` 提交到公开仓库。**

### 4. 启动

```bat
desktop\start-desktop.bat
```

启动脚本会先在 `7861` 端口拉起 Flask 服务，就绪后打开 Electron 透明桌面窗口。单独启动服务可用 `start.bat`，然后浏览器访问 `http://127.0.0.1:7861/`。

## 使用说明

- **说话**：单击顶部胶囊，或在任意窗口下单独轻按一下 `Ctrl`，开始说话；再按一次结束并发送识别。识别结果与回答会显示在顶部字幕条。
- **展开面板**：双击全身小人展开透明无底框面板，可输入文字、查看聊天气泡；`Esc` 或拖拽/收起回到全身小人。
- **拖动位置**：拖动人物窗或面板可移动；程序会记住位置。
- **看屏操作**：直接说「打开浏览器搜索杭州天气」「打开钉钉」「在当前输入框输入你好并发送」「点击百度热搜第九条」等。数字人会：
  1. 理解指令并抓取当前屏幕（自动遮罩自身悬浮窗）；
  2. 枚举 UIA 候选控件并编号标注，由快脑选择目标；
  3. 模拟鼠标键盘执行，并在点击后校验是否生效；
  4. 操作期间自动把悬浮窗降到目标窗口下层，结束后恢复置顶。
- **打断**：说「停 / 停下 / 取消」可中止当前任务。

## 常用环境变量

| 变量 | 默认值 | 说明 |
|---|---|---|
| `XLDRIVERS_WEB_PORT` | `7861` | Flask 服务端口 |
| `XLDRIVERS_WEB_HOST` | `0.0.0.0` | Flask 监听地址 |
| `XLDRIVERS_AVATAR` | `model010-1080-short` | 形象目录名（`assets/<形象>`） |
| `XLDRIVERS_VISUAL` | 同 `AVATAR` | 视觉模型名（`models/<名字>.onnx`） |
| `XLDRIVERS_URL` | `http://127.0.0.1:7861` | Electron 桌面壳访问的后端地址 |
| `XLDRIVERS_WHISPER_DIR` | `models/faster-whisper-small` | faster-whisper 模型目录 |
| `XLDRIVERS_ASR_DIR` | `models/asr/paraformer` | Paraformer 兜底模型目录 |
| `XLDRIVERS_PROGRESS_INTERVAL` | `15` | 长任务过程状态播报间隔（秒） |

## 常见问题

- **第一次启动慢**：首次需要加载口型模型、faster-whisper 模型与 WebGPU/WASM 管线；可在控制台看到 `[asr] warming up local-faster-whisper ... ready`。
- **提示未配置 WorkBuddy API Key**：在 `config/config.json` 的 `workbuddy_api.api_key` 填入密钥并重启 `desktop\start-desktop.bat`。
- **麦克风没反应**：确认已安装/随包的 ffmpeg 存在，`server/key.py` 不影响本地识别；检查 7861 是否被旧进程占用（用 `desktop\restart-desktop.bat` 重启）。
- **想确认后端状态**：访问 `http://127.0.0.1:7861/api/health`，`backends.asr` 应为 `local-faster-whisper`，`backends.tts` 为 `edge-tts`，`local_brain.enabled` 表示快脑是否启用。

## 免责声明

- 本项目用于个人学习、研究与演示，不适用于生产环境；使用风险由使用者自行承担。
- 数字人形象模型与素材来自 [LiveAvatar](https://github.com/TigerHH6866/LiveAvatar)，版权及使用限制归原作者所有，**不可直接商用**。
- 本项目是 [AI-Sphere-Butler](https://github.com/latiaoge/AI-Sphere-Butler) 的桌面端衍生项目，主项目介绍、路线图与社区信息请参见主仓库。
