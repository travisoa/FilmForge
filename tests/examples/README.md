# 4 秒离线示例

从两张灯塔构图草图开始，按乐谱合成音轨，最后检查叠化位置。只需项目 Python 依赖、中文字体和带 FFV1、libx264、AAC 的 FFmpeg。无需登录、影片素材或 API 密钥。

在仓库根目录运行一次即可。每次写入新的 `output/offline-*/`，终端会打印实际路径。

```sh
.venv/bin/python tests/examples/run.py
```

| 可复制的示例 | 用途 |
| --- | --- |
| [film.example.json](film.example.json) | 测试片参数。预算为零，故事、画风均未确认。正式工程用 `film.py new` 建立 |
| [sketch.json](sketch.json) | 按百分比定位灯塔和灯罩，生成彩色与黑白总表 |
| [timeline.json](timeline.json) | 两镜各 52 帧，叠化重叠 8 帧。素材路径相对时间线所在目录 |
| [score.json](score.json) | 120 BPM，两小节，第二小节首拍对齐 2 秒处的叠化中心 |

[run.py](run.py) 会运行一次本地 `quote` 试算。它不送审、不发起视频任务，也不替任何阶段登记确认。画面来自 `sketch.py` 的测试图，保留构图线与标注。试算的 4 秒是模型输入参数，与后期镜头的帧数独立。

运行后打开 `demo.mp4`，可在 `cuts/demo_总表.png` 复查切点附近 6 帧。程序检查 96 帧、24 fps、BT.709 与 48 kHz 音频。继续试改时，单独在本地副本中修改乐谱或草图。更改时长或帧率还需同步调整脚本里的帧数和期望值。

## 环境配置示例

脚本从进程环境或系统钥匙串读凭证，不自动加载 `.env`。以下命令只演示非敏感设置与配置状态检查，离线示例可完全跳过。

```sh
# 仅在另一个测试目录建片时设置，不影响已有影片
export VC_FILMS_DIR="$PWD/output/test-films"
# Blender 安装在其他位置时修改这一行
export BLENDER=/Applications/Blender.app/Contents/MacOS/Blender
.venv/bin/python scripts/check_env.py
```

| 服务 | 环境变量名 | 可选的本机配置方式 |
| --- | --- | --- |
| Seedance | `ARK_API_KEY` | macOS 钥匙串条目 `ark-api-key` |
| Gemini Omni 与配音 | `GEMINI_API_KEY` | 终端执行 `gemini-api auth login` |
| MiniMax 配音 | `MINIMAX_API_KEY` | macOS 钥匙串条目 `minimax-api-key` |
| Azure 配音 | `AZURE_SPEECH_KEY` | macOS 钥匙串条目 `azure-speech-key` |

密钥只在本人终端或系统钥匙串中配置。不要填入示例、计价配置、命令历史、问题报告或截图。环境自检输出也可能含本机路径、登录状态、服务地址和余额，分享前只摘录必要的报错。
