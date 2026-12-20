# Video_creation

短片分镜、视频生成与无损后期处理工具集。项目通过 Python 脚本与 FFmpeg 管理从剧本、分镜草图、首尾帧绘制到视频生成与成片交付的流程，支持由 Claude Code 或 Codex 按阶段驱动，也可按镜头灵活选用 Three.js 或 Blender 完成三维预演、参考图导出与整段渲染。

[![《御剑飞行》片中，白鹤飞过群山](examples/sword-flight/cover.jpg)](examples/sword-flight/README.md)

**《御剑飞行》**：[看 26 秒成片](examples/sword-flight/sword-flight.mp4) · [拆解五个镜头、检查切点、合成配乐](examples/sword-flight/README.md)

首次使用可先运行[4 秒离线示例](tests/examples/README.md)，用两张色块草图验证分镜、试算、剪辑、配乐与切点检查。无需登录或配置 API 密钥。

### 媒体与输出规格

- **画幅支持**：Seedance（`mini` / `2.0` / `2.5`）支持 `16:9`、`9:16`、`4:3`、`3:4`、`1:1`、`21:9`（宽高比随首帧自适应）；Gemini `omni` 支持 `16:9` 与 `9:16`。
- **画面与色彩管线**：默认以 `720p`、`24 fps` 生成或渲染单镜 → 后期统一解码为 **FFV1 无损 RGB** 中间件（`.mkv`）执行裁剪、调色与运动模糊转场 → 最终放大（本地 Lanczos 或 Colab Real-ESRGAN `--sr`）交付 **1080p BT.709 H.264 MP4**（横屏 `1920×1080`，竖屏 `1080×1920`）。
- **音频与配乐管线**：`48 kHz` 立体声多轨混音，支持按剪辑表对齐保留原片同期声（`--clip-audio`）、叠加云端 TTS 旁白/双人对白（`minimax-tts`、`azure-tts`、`gemini-api tts`），以及通过 `music.py` 按乐谱 JSON 在本地合成配乐。
- **质量与成本门禁**：内置故事与画风双阶段确认锁、跨模型隔离沙箱审稿（SHA-256 哈希绑定）、单片预算上限（`budget_yuan`）与逐笔审批账本（`ledger.jsonl`）。

## 架构与工作流程

```mermaid
flowchart TD
  subgraph Prep["1. 前期策划与门禁"]
    Story["立项与逐镜剧本 (film.py / 01_story)"] --> StoryGate{"独立审稿 + 故事确认"}
    StoryGate --> Board["分镜表、色表与色块草图 (sketch.py / 02_storyboard)"]
    Board --> BoardGate{"独立审核 + 分镜确认"}
    BoardGate --> Style["画风样帧 (codex_image.py / 03_style)"]
    Style --> StyleGate{"画风确认 (含可选三维渲染样帧)"}
  end

  StyleGate --> Designs["角色与固定道具设定"] --> ShotPlan["逐镜计划审核 (04_shots/Sxx/plan.md)"]

  subgraph Routes["2. 逐镜制作（三条路线可按镜混用）"]
    ShotPlan -->|直接绘制路线| Draw2D["Codex 绘制与图像校验 (frames.py → first/last.png)"]

    ShotPlan -->|三维路线| Freeze["片内冻结资产与三维场景准备 (sets/_lib & 布景/轨迹)"]
    AssetLib["配套库 3D_Modelling (通用模型 / 模板 / 三维工具)"] -.->|整包复制与哈希校验| Freeze
    Freeze --> Previs["Three.js 实时调镜与着色 / Blender 预演"]
    Previs --> CamConfirm{"确认机位与画面方案 (3d/vN/choice.json)"}
    CamConfirm -->|直接导出或同步至 Blender 渲染| Render3D["Three.js 或 Blender 新版本出图 (3d/vN/)"]

    Render3D -->|三维辅助路线| RefOut["导出起止参考图 (ref-first/last.png)"]
    RefOut -->|作为 --ref 传入| Draw2D

    Render3D -->|整段渲染路线| FullRender["逐帧 PNG → FFV1 无损片段 (clip.mkv)"]
  end

  subgraph GenGate["3. 视频生成网关"]
    Draw2D --> PromptReview["编写 prompt.txt + 跨模型审稿哈希绑定 (review.py shot)"]
    PromptReview --> QuoteApprove{"单镜报价与逐笔批准 (video_gen.py)"}
    QuoteApprove --> VideoAPI["Seedance / Gemini Omni 生成片段 (takes/ & ledger.jsonl)"]
  end

  subgraph Post["4. 无损后期与交付"]
    VideoAPI --> Ingest["单镜修复与 FFV1 RGB 无损导入 (post.py ingest)"]
    FullRender --> Ingest
    Ingest --> Edit["分段调色与时间线转场拼接 (grade / assemble → 粗剪.mkv)"]
    Audio["本地合成配乐 (music.py) + TTS 旁白 / 同期声"] --> Deliver
    Edit --> Deliver["1080p BT.709 放大混音交付 (deliver 本地 Lanczos 或 Colab --sr)"]
    Deliver --> FinalCheck["EDL 切点前后帧抽检 + 独立成片复核 (06_delivery/)"]
  end
```

### 四阶段推进机制

每部短片独立存放在 `films/<片名>/` 下，关键节点通过 `film.json` 门禁、文件哈希与账本控制：

1. **立项与剧本（`01_story/`）**：初始化影片目录、画幅与预算上限（`film.py new`）。逐镜故事通过独立审核并由用户确认后，用 `film.py confirm <片名> story --quote "用户确认原话"` 登记。引号内须替换为实际确认内容。
2. **分镜与画风（`02_storyboard/`、`03_style/`）**：编写分镜表、色表与 `sketch.json`，由 `sketch.py` 生成构图与黑白明暗对比总表。分镜通过审核并由用户确认后绘制画风样帧。用户选定画风后，用 `film.py confirm <片名> style --quote "用户确认原话"` 如实登记，再绘制角色与固定道具设定图和正式镜头。
3. **镜头制作与生成（`04_shots/Sxx/`）**：逐镜编写 `plan.md`，按镜头需求从上图三条路线中选择其一执行。走视频 API 的镜头须经 `review.py shot` 独立审核（绑定 `prompt.txt`、`first.png`、`last.png` 的 SHA-256 哈希），再由 `video_gen.py` 报价并经逐笔确认后提交，结果下载至 `takes/` 并记入 `ledger.jsonl`。
4. **无损后期与交付（`05_post/`、`06_delivery/`）**：各镜头经 `post.py ingest` 转为 FFV1 RGB 无损中间件（支持裁剪、尾帧定格、色彩匹配、变速与补推镜），按需执行分段调色（`grade`）与转场拼接（`assemble`），混入合成配乐（`music.py`）与配音音轨，最终输出 BT.709 1080p 成片（`deliver`）并按剪辑表抽帧检查切点。

由代理驱动制作时，可在项目根目录启动 Claude Code 或 Codex，参照 [prompts/00_开工.md](prompts/00_开工.md) 传入初始需求；完整代理规范见 [AGENTS.md](AGENTS.md)。

### Three.js 与 Blender 的职责与选型

三维管线用于解决纯二维生图难以维持的**跨镜头空间一致性**（同场景多机位反打、视差连续运镜）与**帧级精确运动控制**（推镜、横移、环绕、摇摄、跟拍、移焦）。Three.js 与 Blender 既可串联配合（Three.js 实时调镜后同步至 Blender 离线渲染），也可按镜头画质与效率需求独立出图，片内版本与交接细则见 [AGENTS.md](AGENTS.md#4-镜头预演与首尾帧)：

| 模块 | 承担内容与适用场景 | 输入数据 | 产出与落盘位置 | 版本与工程约定 |
| --- | --- | --- | --- | --- |
| **配套库 `3D_Modelling`** | 维护跨片复用的通用三维模型、布景/灯光模板、机位运镜预设，以及 Three.js / Blender 协作工具 | 通用资产源文件与运镜模板 | 通过 `video` 验收的资产发布包 | 影片工程不直接外链该仓库，先整包复制冻结至片内 `sets/_lib/`，保证历史镜头可独立复现 |
| **Three.js（实时三维与渲染）** | 浏览器实时交互调镜与动态切点对照；可配置实时材质/着色/后处理，**直接导出构图/深度/线框参考图，或在实时画面满足画风要求时直接输出整段帧序列**；也可将确认后的相机参数同步给 Blender | 片内冻结的 GLB/场景资产、相机轨迹与着色参数 | 确认记录 `choice.json`、参数 `params.json`；可选直接产出样帧、参考帧（`ref-*.png`）或渲染序列（`frames/` → `clip.mkv`） | 方案确认后写入新建的 `3d/vN/` 版本目录，不覆盖旧版本与镜头根目录正式帧 |
| **Blender（离线场景与高精度渲染）** | 片内 `.blend` 资产相对路径链接、复杂程序化材质/修改器/骨骼约束管理、几何碰撞校验，以及 Cycles 物理光追、光学采样级大光圈移焦（DoF）与 Freestyle / Line Art 矢量描线渲染 | `sets/_lib/` 冻结资产、原生或由 Three.js 同步的相机参数、`film.json` / `timeline.json` 规格 | 画风样帧（`03_style/samples/`）、布景与镜头工程（`sets/`、`04_shots/Sxx/3d/vN/`）、参考图或整帧序列 | 每次调参新建 `v2`、`v3` 版本目录；适合对全局光照、接触阴影、复杂移焦或二维卡通描线要求较高的镜头 |

**现有工具的适用范围**：配套库提供参数化模型、六类 Blender 运镜和 Three.js 刚体镜头预演。实时调镜、深度与线框通道、正式镜头回写或整段渲染需按场景适配。`film.py status` 统计 `takes/*.mp4`，本地三维版本见 `plan.md` 与时间线。

三维产物按以下两种方式接入主流程。

- **三维辅助首尾帧（Three.js / Blender → Codex → 视频模型）**：适用于含角色、需要严格空间透视或连续运镜的镜头。按正式画幅输出起止参考图（`ref-first.png`、`ref-last.png`，可为白模、实时着色、线框或深度图），作为 `--ref` 传入 `codex_image.py` 绘制二维正式首尾帧，再提交 Seedance 或 Gemini Omni 生成动态视频。
- **三维整段本地渲染（Three.js / Blender → FFV1 → 后期时间线）**：适用于空镜、环境、机械或道具精确运动镜头。画风阶段先输出所用引擎的同风格样帧与二维样帧并排确认；正式镜头按时间线帧率输出连续 PNG 序列，合成为 FFV1 RGB 无损片段（`clip.mkv`）后直接由 `post.py ingest` 导入后期，不产生视频生成 API 费用。

## 目录结构

```text
Video_creation/
├── AGENTS.md              # 代理工作流规范、阶段约束与三维交接细则
├── CLAUDE.md              # Claude Code 补充说明（引入 AGENTS.md）
├── requirements.txt       # Python 依赖（Pillow、NumPy）
├── config/
│   ├── seedance.json      # 火山方舟 Seedance 模型、分辨率与计价配置
│   └── omni.json          # Gemini Omni 模型、画幅限制与汇率配置
├── prompts/               # 各阶段提示词与独立审核模板（00–10）
├── scripts/               # 环境检查、制片管理、图像处理、审稿、生成与后期脚本
├── examples/sword-flight/ # 26 秒成片、切点与配乐示例
├── tests/                 # 离线单元测试与 4 秒灯塔示例
├── characters/            # [本地] 跨片复用的角色参考与设定图（不入库）
├── films/                 # [本地] 各影片工程目录、素材与花费账本（不入库）
└── output/                # [本地] 临时试听、试验输出与联调产物（不入库）
```

单部短片在 `films/<片名>/` 下的标准工程结构（可复制的最小 JSON 配置见 [tests/examples/](tests/examples/README.md)）：

```text
films/<片名>/
├── film.json              # 片长、画幅、预算上限（budget_yuan）、默认模型与 story/style 确认状态
├── 我的要求.md             # 创作要求汇总记录
├── 审核记录.md             # 阶段确认、审稿结论与超分积分记录
├── ledger.jsonl           # 视频生成任务与费用账本（按行追加）
├── 01_story/              # 逐镜故事与独立故事审核报告（故事_v1.md …）
├── 02_storyboard/         # 分镜表.md、色表.md、sketch.json 及 sketches/ 彩色/黑白总表
├── 03_style/              # 画风.md、samples/ 样帧、characters/ 角色与固定道具设定图
├── 04_shots/Sxx/          # 单镜目录：plan.md、first.png、last.png、prompt.txt、review.json、takes/
│   └── 3d/v1/             # [可选] 三维镜头工程、params.json、choice.json、参考帧或渲染序列
├── sets/                  # [可选] _lib/<id>/<版本>/ 只读冻结资产与 <场景名>/v1/ 共用布景
├── 05_post/               # FFV1 无损单镜 Sxx.mkv、timeline.json、粗剪.mkv、粗剪.edl.json 及音轨
└── 06_delivery/           # 1080p 成片_v1.mp4、切点检查帧表、复核.md 与总结.md
```

## 环境与安装

### 系统与硬件要求

- **操作系统**：优先支持 **macOS**（默认集成 `security` 系统钥匙串读取凭证、系统自带中文字体渲染草图标签、`/Applications/Blender.app` 默认路径）。在 Linux 环境下运行需通过环境变量传入 API 密钥与 `BLENDER` 可执行路径，并安装中文字体以确保 `sketch.py` 标签正常渲染。
- **硬件与 GPU 边界**：
  - **纯二维首尾帧路线**：无需本地独立显卡（4 核 CPU / 8 GB 内存即可完成草图渲染、FFV1 无损剪辑与本地配乐合成；生图、视频生成及可选 `--sr` 超分均在云端执行）。
  - **本地三维预演与渲染路线**：运行 Three.js WebGL 2 实时调镜或 Blender Cycles 离线整段渲染时，建议使用 Apple Silicon 或具备独立显存的 GPU，内存推荐 16 GB+。

### 基础依赖

建议使用 Python 3.11+（离线单元测试用到 [TestCase.enterContext](https://docs.python.org/3/library/unittest.html#unittest.TestCase.enterContext)）。还需要 `ffmpeg`（含 `ffprobe`）以及系统中文字体（用于渲染分镜草图标签）。以下示例基于 macOS：

```bash
brew install ffmpeg
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python tests/examples/run.py
```

### 外部工具与凭证

按制作路线选配工具。凭证只放在环境变量或系统钥匙串，项目不自动加载 `.env`。可查阅[变量清单](.env.example)。[环境配置示例](tests/examples/README.md#环境配置示例)列出了变量名与本机配置方式。

**外部服务接收哪些内容**：生图与审稿会将提示词、送审材料或参考图交给对应 CLI，自动回退可能把同一批材料发送给另一家服务。若材料仅允许交给指定审稿方，请用 `review.py … --by codex` 或 `--by claude`。付费视频提交会上传首尾帧和提示词，云端配音发送文案，Colab 超分会上传画面。使用前请确认素材可以交给对应服务。

- **绘图与审稿代理**
  - `codex`：用于绘制画风样帧、角色设定图及镜头首尾帧（需登录并开启 `image_generation`），同时可作为交叉审稿方。
  - `claude`（可选）：用于驱动制作流程，或由 `review.py` 调用执行独立交叉审稿。
- **视频生成服务（按需配置）**
  - **Seedance（火山方舟）**：开通对应模型后，设置环境变量 `ARK_API_KEY`，或存入 macOS 钥匙串：
    ```bash
    security add-generic-password -a "$USER" -s ark-api-key -U -w
    ```
  - **Gemini Omni**：安装 [gemini-api CLI](https://github.com/google-gemini/gemini-api-cli) 并执行 `gemini-api auth login`（或设置 `GEMINI_API_KEY`），需关联已开通付费层（Paid Tier）的项目。
- **可选组件**
  - **语音合成**：支持 `minimax-tts`（`MINIMAX_API_KEY` 或钥匙串 `minimax-api-key`）、`azure-tts`（`AZURE_SPEECH_KEY` 或钥匙串 `azure-speech-key`）及 `gemini-api tts`。
  - **云端超分**：安装 `google-colab-cli`（`uv tool install google-colab-cli`），首次在终端运行 `colab usage` 完成授权，供 `post.py deliver --sr` 调用 Real-ESRGAN 动画超分模型。
  - **三维制作**（均不写入本项目 `requirements.txt`）：
    - **Blender**：安装 Blender（两件配套模型的完整构建锁定 5.3.1），供命令行无头批处理（macOS 默认读取 `/Applications/Blender.app/Contents/MacOS/Blender`，也可通过 `BLENDER` 指定）及离线渲染。
    - **Three.js 工具链**：依赖（`three`、`vite`、`playwright` 等）由配套仓库 [3D_Modelling](https://github.com/travisoa/3D_Modelling_public) 的 `package.json` 统一锁定，本项目无需安装 Node 依赖；首次使用时在配套仓库根目录执行 `npm ci`。
    - **Blender MCP（可选）**：供编码代理交互式检查 `.blend` 场景与数据块。通过 `uv` 独立安装 Blender Lab 官方服务端（需指定 `subdirectory=mcp`，避免误装 PyPI 同名第三方包），并在 Blender 中安装启用官方 `mcp` 扩展（监听 `127.0.0.1:9876`）后注册至代理的 MCP 配置：
      ```bash
      uv tool install --python 3.13 'git+https://projects.blender.org/lab/blender_mcp.git#subdirectory=mcp'
      ```

配置完成后可运行自检。它面向完整制作环境，缺少 Codex 或 Seedance 凭证可能返回非零状态，仍可单独运行离线示例和单元测试。

```bash
.venv/bin/python scripts/check_env.py
```

## 快速开始

### 方式一：离线零配置体验

不配置任何云端 API 密钥时，可直接跑通包含色块分镜、费用试算、无损叠化拼接、合成配乐与切点抽检的 4 秒样片：

```bash
.venv/bin/python tests/examples/run.py
```

### 方式二：编码代理驱动制作（推荐）

在仓库根目录启动 `claude`（Claude Code）或 `codex`，会话会自动加载 [AGENTS.md](AGENTS.md) / [CLAUDE.md](CLAUDE.md)。可直接参照 [prompts/00_开工.md](prompts/00_开工.md) 发送立项需求，例如：

```text
请担任本片导演，按 AGENTS.md 流程制作一支 30 秒、16:9 的短片：
主题是一盏老台灯每天陪主人加班，今晚它第一次在十点前被关掉。
主色调暖黄与深蓝，本地合成配乐，无对白、无字幕；默认模型用 mini，总预算 30 元。
先做环境自检并初始化影片目录，每个阶段和每笔付费生成前停下来等我确认。
```

代理将按阶段推进，并在以下四个节点暂停等待人工确认：**① 确认逐镜剧本 → ② 确认分镜草图与画风样帧 → ③ 确认三维调镜方案（若启用三维路线）→ ④ 逐镜核对审核结论并批准单镜生成报价**；成片输出后由人工最终核验连续动态与音频听感。

## 脚本与常用命令

以下 Python 命令使用 `.venv/bin/python`。主要命令支持 `-h`。图像、片段及审核报告遇到重名通常会递增版本号，`film.json`、`review.json` 等当前状态文件会更新，账本按行追加。

| 脚本 | 功能说明 |
| --- | --- |
| [scripts/check_env.py](scripts/check_env.py) | 只读检查命令行工具、Python 依赖、密钥配置状态与中文字体 |
| [scripts/film.py](scripts/film.py) | 影片目录初始化（`new`）、批量建镜（`add-shots`）、阶段确认（`confirm`）、进度查询（`status`） |
| [scripts/sketch.py](scripts/sketch.py) | 根据 `sketch.json` 渲染分镜色块草图、彩色总表与黑白明暗总表，检测前景与背景明度差 |
| [scripts/codex_image.py](scripts/codex_image.py) | 在隔离沙箱中调用 Codex 生图，校验故事与画风门禁，保存输出图像与生成日志 |
| [scripts/frames.py](scripts/frames.py) | 图像检查与处理：尺寸校验（`check`）、裁切缩放（`fit`）、推镜裁剪（`pushin`）、局部对齐贴回（`paste`）、背景擦除（`clean`）、色度抠图与叠图（`key`/`overlay`）、差异与明暗检查（`diff`/`gray`/`phone`/`tiles`/`sheet`） |
| [scripts/review.py](scripts/review.py) | 隔离沙箱交叉审稿（`shot` 提交前审核并自动登记、`run` 通用模板审核），支持跨模型审稿与自审回退 |
| [scripts/video_gen.py](scripts/video_gen.py) | 视频任务报价（`quote`）、审核登记（`review`）、预算与审批校验后提交（`submit`）、轮询下载（`wait`）、异常占位作废（`void`）及账本汇总（`spend`） |
| [scripts/music.py](scripts/music.py) | 按 `score.json` 本地加法合成 48 kHz WAV 配乐与波形图（`render`），计算小节与标记点时间（`bars`） |
| [scripts/post.py](scripts/post.py) | 媒体信息探测（`probe`）、抽帧与切点表（`frames`）、单镜修复导入（`ingest`）、色彩保护调色（`grade`）、时间线转场拼接（`assemble`）、根据已知 BPM 和首拍偏移计算小节时间（`bars`）与混音放大交付（`deliver`） |
| [scripts/colab_sr.py](scripts/colab_sr.py) | Colab GPU 远程超分调度模块（分块传输、SHA-256 校验、Real-ESRGAN 推理与自动关机），由 `post.py deliver --sr` 调用 |

### 制片、审稿与生成示例

```bash
py=.venv/bin/python

# 初始化影片与镜头目录
"$py" scripts/film.py new demo --length 30 --ratio 16:9 --budget 50 --model mini
"$py" scripts/film.py add-shots demo S01-S05
"$py" scripts/film.py status demo

# 单镜费用试算与汇总，不联网，不提交
"$py" scripts/video_gen.py quote films/demo/04_shots/S01 --duration 6 --model mini --resolution 720p
"$py" scripts/video_gen.py spend demo
```

建镜只会创建目录和计划模板。完成故事、分镜与画风确认、单镜计划审核及首尾帧检查后，再执行下面的审稿示例。请按实际导演设置 `--director`，替换设定图路径。三维辅助镜头通过额外的 `--image` 传入两张选定参考图。

```bash
.venv/bin/python scripts/review.py shot films/demo/04_shots/S01 --director codex --model mini --duration 6 \
  --file films/demo/02_storyboard/分镜表.md --file films/demo/02_storyboard/色表.md \
  --image films/demo/03_style/characters/设定图.png
```

`review.py shot` 会读取镜头目录里的 `prompt.txt`、`first.png`、`last.png` 和已有的 `plan.md`。审核通过后，用不带批准参数的 `video_gen.py submit` 检查预算并出正式报价。逐镜获得用户明确批准后才可提交，详见[生成前审核](AGENTS.md#5-视频提示词与提交前审核)。

### 后期、配音与交付示例

以下命令按需选用。先备齐时间线中引用的所有镜头，音轨路径按实际文件调整。配音与云端超分可能产生费用或消耗积分，需另行确认。重复交付时，按脚本输出的实际版本名抽帧。

```bash
py=.venv/bin/python

# 单镜修复转为 FFV1 RGB 无损中间件，并按 timeline.json 组装粗剪
"$py" scripts/post.py ingest films/demo/04_shots/S01/takes/take1.mp4 -o films/demo/05_post/S01.mkv --match-color
"$py" scripts/post.py assemble films/demo/05_post/timeline.json -o films/demo/05_post/粗剪.mkv

# 生成旁白（按已配置的 TTS 工具任选）
minimax-tts -f 文案.txt -o films/demo/05_post/旁白.mp3 -v "Chinese (Mandarin)_Reliable_Executive"
azure-tts -f 文案.txt -o films/demo/05_post/旁白.mp3 -v zh-CN-YunxiNeural --rate +10%
gemini-api tts "甲: 准备好了吗？ 乙: 出发吧！" --multi-speaker "甲=Kore,乙=Puck" --out output/对话.wav

# 本地 Lanczos 放大至 1080p BT.709 并混入音轨（格式：文件@起始秒:增益dB，竖屏加 --size 1080x1920）
"$py" scripts/post.py deliver films/demo/05_post/粗剪.mkv \
  -o films/demo/06_delivery/成片.mp4 \
  --add films/demo/05_post/配乐.wav@0:-6 \
  --add films/demo/05_post/旁白.mp3@1.5:-3

# 按剪辑表抽查各切点前后 3 帧
"$py" scripts/post.py frames films/demo/06_delivery/成片.mp4 \
  -o films/demo/06_delivery/切点检查 --edl films/demo/05_post/粗剪.edl.json --sheet
```

如需 Colab GPU 超分，先告知预计积分消耗，取得用户同意后再给上面的 `deliver` 命令追加 `--sr --sr-gpu T4`，保留所需的 `--add` 音轨。首次计算会上传画面，缓存命中时可在本地复用。

`05_post/timeline.json` 转场配置示例（未指定 `in` 时默认为硬切 `cut`；`push-left`、`push-right` 与 `wipe` 默认启用半帧快门运动模糊 `blur: 12`）：

```json
{
  "fps": 24,
  "size": [1280, 720],
  "clips": [
    { "file": "S01.mkv" },
    { "file": "S02.mkv", "in": { "type": "dissolve", "frames": 8 } },
    { "file": "S03.mkv", "in": { "type": "push-left", "frames": 10, "blur": 12 } },
    { "file": "S04.mkv", "in": { "type": "wipe", "frames": 12, "color": "#1d3557", "blur": 12 } }
  ]
}
```

## 视频模型参数

项目脚本默认采用首尾帧双图模式提交生成，同一影片可按镜头混用不同模型，费用统一记入片内 `ledger.jsonl`（美元账单按配置汇率折算为人民币计入 `budget_yuan`）。

| `--model` | 模型 ID | 服务商 | 单镜时长（整数秒） | 分辨率与画幅支持 | 配置文件 |
| --- | --- | --- | --- | --- | --- |
| `mini`（默认） | `doubao-seedance-2-0-mini-260615` | 火山方舟 | 4–15 秒 | 480p / 720p；宽高比随首帧（`adaptive`） | [config/seedance.json](config/seedance.json) |
| `2.0` | `doubao-seedance-2-0-260128` | 火山方舟 | 4–15 秒 | 480p / 720p / 1080p；宽高比随首帧 | [config/seedance.json](config/seedance.json) |
| `2.5` | `doubao-seedance-2-5-260628` | 火山方舟 | 4–30 秒 | 480p / 720p / 1080p；宽高比随首帧 | [config/seedance.json](config/seedance.json) |
| `omni` | `gemini-omni-1.2-flash` | Gemini API | 3–10 秒 | 360p / 720p / 1080p / 4k；仅限 `16:9` 与 `9:16` | [config/omni.json](config/omni.json) |

上表列出本项目配置可试算的组合。Seedance `2.0` 的分辨率列表还含 `4k`，但目前缺少对应单价和尺寸，脚本会拒绝报价。价格与汇率为配置快照，实际可用性和费用以服务商为准。

## 测试与版本控制

运行离线单元测试（Mock 外部 CLI 与网络请求，不消耗 API 额度）：

```bash
.venv/bin/python -m unittest discover -s tests
```

仓库使用文件白名单。公开示例中的媒体仅限《御剑飞行》成片与封面。其他影片、角色资料、任务账本和本地输出均应留在 `films/`、`characters/` 与 `output/` 等忽略目录。

排查问题时，请用虚构数据复现。任务响应、签名下载地址、审稿报告、用户确认原话、终端日志和带场景的 HTML 均可能含私人信息或作品内容，不要原样附在 Issue、提交或示例里。

## 常见问题

- **`video_gen.py submit` 提示未通过审核或要求重审**
  提交预检会校验 `prompt.txt`、`first.png`、`last.png` 的 SHA-256 哈希与 `review.json` 完全一致。若审稿通过后修改过任一文件，或跨服务商切换了目标模型（如从火山方舟 `mini` 切换至 Gemini `omni`），须重新执行 `review.py shot`（或子代理审核后用 `video_gen.py review` 登记）再报价提交。
- **Omni 提交超时，账本出现 `unknown-omni-*` 预估记录**
  提交超时或未收到任务 ID 时，脚本会写入 `unknown` 状态占位记录冻结对应预算，防止盲目重提导致超支。请先在 Google AI Studio 核查实际请求记录：若任务已创建，执行 `video_gen.py wait <镜头目录> <任务ID>` 恢复轮询，并用 `video_gen.py void <镜头目录> <占位ID> --note "核实依据"` 作废占位；若确认未创建任务且未产生扣费，直接执行 `void` 释放冻结预算。
- **Colab `--sr` 超分返回退出码 `3` 或进程意外中断**
  当检测到 Colab 余额低于 `2 CCU` 时脚本拒绝新开实例并返回退出码 `3`，去掉 `--sr` 即可回退至本地 Lanczos 1080p 交付。正常结束或报错时脚本会自动关机；若本地进程被强行终止（如 `SIGKILL`），请立即在终端执行 `colab stop -s <会话名>` 停止云端实例，避免继续扣减计算单元。
- **`gemini-api tts --multi-speaker` 报错 `the text has no speaker label`**
  多角色对话文本中的说话人名称必须与 `--multi-speaker "甲=Kore,乙=Puck"` 中的键名一致，且名称后须使用**英文半角冒号**（`甲: 台词`）；使用中文全角冒号（`甲：`）会触发该错误。

## 许可

本项目采用 [MIT 许可证](LICENSE)。许可中的“软件”（Software）包括本仓库内的代码、配置、文档、提示词、测试和示例作品，也包括《御剑飞行》的成片、封面、片中角色美术、剪辑表及《乘风过金顶》的配乐、乐谱与合成脚本。

允许使用、修改、再分发和商业使用。复制全部或实质性部分时，请随副本保留版权声明和 MIT 许可声明。

许可范围限于项目作者有权授予的部分。第三方软件和服务沿用各自的许可与条款。人物肖像等第三方权利不在本许可范围内。
