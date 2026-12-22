# 🎬FilmForge

短片分镜、视频生成与无损后期处理工具集。项目通过 Python 脚本与 FFmpeg 管理从剧本、分镜草图、首尾帧绘制到视频生成与成片交付的流程，支持由 Claude Code、Codex 等读取 AGENTS.md 的编码代理按阶段驱动，也可按镜头灵活选用 Three.js 或 Blender 完成三维预演、参考图导出与整段渲染。

**生图按用途分工**。写实肖像、五官修正和透明素材优先评估 Gemini Nano Banana 3，二维画风与批量镜头优先用 Codex。画师可以逐图切换，视频模型仍由用户在立项时选择。见[生图分工与预算](#生图分工与预算)。

[![《御剑飞行》片中，白鹤飞过群山](examples/sword-flight/cover.jpg)](examples/sword-flight/README.md)

**《御剑飞行》**：[看 26 秒成片](examples/sword-flight/sword-flight.mp4) · [拆解五个镜头、检查切点、合成配乐](examples/sword-flight/README.md)

首次使用可先运行[4 秒离线示例](tests/examples/README.md)，用两张色块草图验证分镜、试算、剪辑、配乐与切点检查。无需登录或配置 API 密钥。

### 媒体与输出规格

- **画幅支持**：Seedance（`mini` / `2.0` / `2.5`）支持 `16:9`、`9:16`、`4:3`、`3:4`、`1:1`、`21:9`（宽高比随首帧自适应）；Gemini `omni` 支持 `16:9` 与 `9:16`。
- **画面与色彩管线**：默认以 `720p`、`24 fps` 生成或渲染单镜 → 后期统一解码为 **FFV1 无损 RGB** 中间件（`.mkv`）执行裁剪、调色与运动模糊转场 → 最终放大（本地 Lanczos 或 Colab Real-ESRGAN `--sr`）交付 **1080p BT.709 H.264 MP4**（横屏 `1920×1080`，竖屏 `1080×1920`）。
- **音频与配乐管线**：`48 kHz` 立体声多轨混音，支持按剪辑表对齐保留原片同期声（`--clip-audio`）、叠加云端 TTS 旁白/双人对白（`minimax-tts`、`azure-tts`、`gemini-api tts`），以及通过 `music.py` 按乐谱 JSON 在本地合成配乐。
- **质量与成本门禁**：内置故事与画风双阶段确认锁、跨模型隔离沙箱审稿（SHA-256 哈希绑定）、单片预算上限（`budget_yuan`）与逐笔审批账本（`ledger.jsonl`）。

## 架构与工作流程

<p align="center">
  <picture>
    <source media="(max-width: 740px)" srcset="docs/workflow-mobile.svg">
    <img src="docs/workflow.svg" alt="三条镜头路线汇入无损后期。直接绘制和三维辅助绘制需要逐镜批准后生成视频，三维整段渲染直接进入后期。">
  </picture>
</p>

[查看完整流程图及各阶段脚本](docs/workflow.md)

### 四阶段推进机制

每部短片独立存放在 `films/<片名>/` 下，关键节点通过 `film.json` 门禁、文件哈希与账本控制：

1. **立项与剧本（`01_story/`）**：确认片长、画幅、视频模型与预算上限并初始化影片目录（`film.py new --model …`）。逐镜故事通过独立审核并由用户确认后，用 `film.py confirm <片名> story --quote "用户确认原话"` 登记。引号内须替换为实际确认内容。
2. **分镜与画风（`02_storyboard/`、`03_style/`）**。编写分镜表、色表与 `sketch.json`，由 `sketch.py` 生成构图与黑白明暗对比总表。项目级角色先对照参考照片交叉审核（`review.py run --template 11 --character-mode A`），通过或连续三轮未通过后交用户确认，在 `角色说明.md` 锁定版本。分镜经审核和用户确认后，绘制画风样帧。涉及角色的样帧和造型图用 `--character-mode B` 对照定稿角色审核，通过后交用户选画风。用 `film.py confirm <片名> style --quote "用户确认原话"` 如实登记，再绘制角色与固定道具设定图和正式镜头。
3. **镜头制作与生成（`04_shots/Sxx/`）**：逐镜编写 `plan.md`，按镜头需求从上图三条路线中选择其一执行。走视频 API 的镜头须经 `review.py shot` 独立审核（绑定 `prompt.txt`、`first.png`、`last.png` 的 SHA-256 哈希），再由 `video_gen.py` 报价并经逐笔确认后提交，结果下载至 `takes/` 并记入 `ledger.jsonl`。生成后的视频不再做 AI 容貌审核，由用户对照抽帧与定稿角色人工确认。
4. **无损后期与交付（`05_post/`、`06_delivery/`）**：各镜头经 `post.py ingest` 转为 FFV1 RGB 无损中间件（支持裁剪、尾帧定格、色彩匹配、变速与补推镜），按需执行分段调色（`grade`）与转场拼接（`assemble`），混入合成配乐（`music.py`）与配音音轨，最终输出 BT.709 1080p 成片（`deliver`）并按剪辑表抽帧检查切点。

由代理驱动制作时，可在项目根目录启动 Claude Code、Codex 等编码代理，参照 [prompts/00_开工.md](prompts/00_开工.md) 传入初始需求；完整代理规范见 [AGENTS.md](AGENTS.md)。

## 生图分工与预算

`film.py new --image-route` 决定生图分工。省略时按 `hybrid` 规划。已有影片缺少该字段也能继续制作，无须迁移。分工写入新片的 `film.json`、`我的要求.md` 和新镜头的 `plan.md`。视频模型仍由必填的 `--model` 单独指定。

| 选择 | 适用场景 | 执行方式 |
| --- | --- | --- |
| `hybrid`（默认） | 角色需要跨镜复用，二维镜头较多 | 写实肖像优先 Gemini，二维角色和批量首尾帧优先 Codex。根据同一份审核意见决定是否局部修图 |
| `codex` | 只用现有 Codex 额度生图 | 片内禁止调用 Gemini 生图。局部重绘用 `frames.py paste --match-color` 贴回 |
| `gemini` | 以写实或精确蒙版编辑为主 | 优先逐张评估 Gemini，可用 Codex 补充二维画面。每张付费图片仍需确认 |

**建立角色**时，先确认有权使用真人参考照，并同意将照片交给 Gemini，再用 `--ref` 指定选定的照片建库或修订设定。立项和报价均不传图。角色审核按 [11 模式 A](prompts/11_角色审核.md) 执行，切换画师不重置三轮上限。用户锁定版本后，片内仅引用定稿特写、多角度图和本片造型。跨工具时核对脸与身体的线宽、光向和色块，具体示例见 [生图与修图模板](prompts/12_生图与修图.md)。

**片内付费图和视频共用预算**，统一使用 `films/<片名>/ledger.jsonl` 与 `budget_yuan`，提交前合计已入账、待核实和本笔预估。跨片复用的角色库在 `characters/<角色>/ledger.jsonl` 单独累计，复用不重复记账。若指定角色累计上限，提交时用 `--budget` 记录，后续沿用。未指定时仅需每次确认单张费用。图片和视频各自逐笔批准。零预算不调用付费接口，额度不足时不自动切换到付费服务。

**Gemini 生图报价**采用 [Google 的图片规格](https://aistudio.google.com/docs/image-generation) 和 [标准费率](https://aistudio.google.com/docs/pricing#gemini-nano-banana-3)。按 `config/omni.json` 的 `image` 配置，1K、2K、4K、8K 的单张图像输出分别约为 0.0336、0.0504、0.1134、0.3402 美元。报价另估输入、文本及思考费用，并按配置汇率折成人民币。实际用量可能超过预估。回执含完整分类用量时按用量换算，否则暂记预估，以服务商最终账单为准。

## Three.js 与 Blender 的职责与选型

三维管线用于解决纯二维生图难以维持的**跨镜头空间一致性**（同场景多机位反打、视差连续运镜）与**帧级精确运动控制**（推镜、横移、环绕、摇摄、跟拍、移焦）。Three.js 与 Blender 既可串联配合（Three.js 实时调镜后同步至 Blender 离线渲染），也可按镜头画质与效率需求独立出图，片内版本与交接细则见 [AGENTS.md](AGENTS.md#4-镜头预演与首尾帧)：

| 模块 | 承担内容与适用场景 | 输入数据 | 产出与落盘位置 | 版本与工程约定 |
| --- | --- | --- | --- | --- |
| **配套库 `FormForge`** | 维护跨片复用的通用三维模型、布景/灯光模板、机位运镜预设，以及 Three.js / Blender 协作工具 | 通用资产源文件与运镜模板 | 通过 `video` 验收的资产发布包 | 影片工程不直接外链该仓库，先整包复制冻结至片内 `sets/_lib/`，保证历史镜头可独立复现 |
| **Three.js（实时三维与渲染）** | 浏览器实时交互调镜与动态切点对照；可配置实时材质/着色/后处理，**直接导出构图/深度/线框参考图，或在实时画面满足画风要求时直接输出整段帧序列**；也可将确认后的相机参数同步给 Blender | 片内冻结的 GLB/场景资产、相机轨迹与着色参数 | 确认记录 `choice.json`、参数 `params.json`；可选直接产出样帧、参考帧（`ref-*.png`）或渲染序列（`frames/` → `clip.mkv`） | 方案确认后写入新建的 `3d/vN/` 版本目录，不覆盖旧版本与镜头根目录正式帧 |
| **Blender（离线场景与高精度渲染）** | 片内 `.blend` 资产相对路径链接、复杂程序化材质/修改器/骨骼约束管理、几何碰撞校验，以及 Cycles 物理光追、光学采样级大光圈移焦（DoF）与 Freestyle / Line Art 矢量描线渲染 | `sets/_lib/` 冻结资产、原生或由 Three.js 同步的相机参数、`film.json` / `timeline.json` 规格 | 画风样帧（`03_style/samples/`）、布景与镜头工程（`sets/`、`04_shots/Sxx/3d/vN/`）、参考图或整帧序列 | 每次调参新建 `v2`、`v3` 版本目录；适合对全局光照、接触阴影、复杂移焦或二维卡通描线要求较高的镜头 |

**现有工具的适用范围**：配套库提供参数化模型、六类 Blender 运镜和 Three.js 刚体镜头预演。实时调镜、深度与线框通道、正式镜头回写或整段渲染需按场景适配。`film.py status` 统计 `takes/*.mp4`，本地三维版本见 `plan.md` 与时间线。

三维产物按以下两种方式接入主流程。

- **三维辅助首尾帧（Three.js / Blender → 二维绘制 → 视频模型）**：适用于含角色、需要严格空间透视或连续运镜的镜头。按正式画幅输出起止参考图（`ref-first.png`、`ref-last.png`，可为白模、实时着色、线框或深度图），作为 `--ref` 传给所选画师绘制二维正式首尾帧，再提交 Seedance 或 Gemini Omni 生成动态视频。
- **三维整段本地渲染（Three.js / Blender → FFV1 → 后期时间线）**：适用于空镜、环境、机械或道具精确运动镜头。画风阶段先输出所用引擎的同风格样帧与二维样帧并排确认；正式镜头按时间线帧率输出连续 PNG 序列，合成为 FFV1 RGB 无损片段（`clip.mkv`）后直接由 `post.py ingest` 导入后期，不产生视频生成 API 费用。

## 目录结构

```text
FilmForge/
├── AGENTS.md              # 代理工作流规范、阶段约束与三维交接细则
├── CLAUDE.md              # Claude Code 补充说明（引入 AGENTS.md）
├── requirements.txt       # Python 依赖（Pillow、NumPy）
├── config/
│   ├── seedance.json      # 火山方舟 Seedance 模型、分辨率与计价配置
│   └── omni.json          # Gemini 生图与 Omni 视频的分开计价配置、共用汇率
├── prompts/               # 各阶段提示词与独立审核模板（00–12）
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
├── film.json              # 片长、画幅、预算上限（budget_yuan）、视频模型、生图分工（image_route）与 story/style 确认状态
├── 我的要求.md             # 创作要求汇总记录
├── 审核记录.md             # 阶段确认、审稿结论与超分积分记录
├── ledger.jsonl           # 片内付费图片与视频共用账本（按行追加）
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

**外部服务接收哪些内容**：生图与审稿会将提示词、送审材料或参考图交给对应 CLI，审稿自动回退可能把同一批材料发送给另一家审稿服务。生图不会自动切换服务商。若材料仅允许交给指定审稿方，请用 `review.py … --by codex` 或 `--by claude`。付费视频提交会上传首尾帧和提示词，云端配音发送文案，Colab 超分会上传画面。使用前请确认素材可以交给对应服务。

- **绘图与审稿代理**
  - `codex`：用于绘制画风样帧、角色设定图及镜头首尾帧（需登录并开启 `image_generation`），同时可作为交叉审稿方。
  - `gemini-api image`（可选）通过下方 Gemini CLI 和付费层调用 `gemini-nano-banana-3`。可运行 `gemini-api image --help` 检查蒙版、画幅及透明底参数。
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
    - **Three.js 工具链**：依赖（`three`、`vite`、`playwright` 等）由配套仓库 [FormForge](https://github.com/travisoa/FormForge) 的 `package.json` 统一锁定，本项目无需安装 Node 依赖；首次使用时在配套仓库根目录执行 `npm ci`。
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

在仓库根目录启动编码代理（如 `claude`、`codex`），会话会自动加载 [AGENTS.md](AGENTS.md)，Claude Code 另加载 [CLAUDE.md](CLAUDE.md) 中的工具补充说明。可直接参照 [prompts/00_开工.md](prompts/00_开工.md) 发送立项需求，例如：

```text
请担任本片导演，按 AGENTS.md 流程制作一支 30 秒、16:9 的短片：
主题是一盏老台灯每天陪主人加班，今晚它第一次在十点前被关掉。
主色调暖黄与深蓝，本地合成配乐，无对白、无字幕；视频模型选用 mini，总预算 30 元。
先做环境自检并初始化影片目录，每个阶段和每笔付费生成前停下来等我确认。
```

用户确认故事、分镜、画风与适用的三维调镜方案。新角色在交叉审核后单独定稿。每张 Gemini 付费图片、每个付费视频镜头均单独报价和批准。成片由用户核验动态、容貌、衔接与音频听感。

## 脚本与常用命令

以下 Python 命令使用 `.venv/bin/python`。主要命令支持 `-h`。图像、片段及审核报告遇到重名通常会递增版本号，`film.json`、`review.json` 等当前状态文件会更新，账本按行追加。

| 脚本 | 功能说明 |
| --- | --- |
| [scripts/check_env.py](scripts/check_env.py) | 只读检查命令行工具、Python 依赖、密钥配置状态与中文字体 |
| [scripts/film.py](scripts/film.py) | 影片目录初始化（`new`）、批量建镜（`add-shots`）、阶段确认（`confirm`）、进度查询（`status`） |
| [scripts/sketch.py](scripts/sketch.py) | 根据 `sketch.json` 渲染分镜色块草图、彩色总表与黑白明暗总表，检测前景与背景明度差 |
| [scripts/codex_image.py](scripts/codex_image.py) | 在隔离沙箱中调用 Codex 生图，校验故事与画风门禁，保存输出图像与生成日志 |
| [scripts/gemini_image.py](scripts/gemini_image.py) | 单张报价、生图、蒙版编辑、透明底输出、版本管理与账单核对，复用故事及画风门禁 |
| [scripts/frames.py](scripts/frames.py) | 图像检查与处理：尺寸校验（`check`）、裁切缩放（`fit`）、推镜裁剪（`pushin`）、局部对齐贴回（`paste`）、背景擦除（`clean`）、色度抠图与叠图（`key`/`overlay`）、差异与明暗检查（`diff`/`gray`/`phone`/`tiles`/`sheet`） |
| [scripts/review.py](scripts/review.py) | 隔离沙箱交叉审稿（`shot` 提交前审核并自动登记、`run` 通用模板审核）。`--director` 可写任意导演名，审稿方为导演之外的 Codex / Claude，导演本身也是审稿方时最后自审回退 |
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

### 图片报价与局部修图

以下 Gemini 示例只在本地校验并报价。使用实际文件名替换示例路径。建库示例需要已创建角色目录，片内示例需要用户确认对应的故事与画风。

```bash
py=.venv/bin/python

# 建角色。只提交明确指定的参考照。角色预算按累计上限校验
"$py" scripts/gemini_image.py --prompt characters/主角/_prompts/特写.txt \
  --ref characters/主角/ref/照片.jpg --aspect 3:4 --image-size 2K \
  --out characters/主角/设定_脸部特写.png --budget 5

# 修一处眼神。首张是底图，白区允许修改，黑区保留
"$py" scripts/gemini_image.py --prompt 修眼神.txt \
  --ref films/demo/04_shots/S01/last.png --ref characters/主角/设定_脸部特写.png \
  --mask films/demo/04_shots/S01/眼部蒙版.png --out films/demo/04_shots/S01/尾帧候选.png

# 透明道具。使用前仍需检查轮廓和叠加效果
"$py" scripts/gemini_image.py --prompt 道具.txt --background transparent --aspect 1:1 \
  --out films/demo/03_style/characters/道具.png
```

- 确认单张报价后，在对应命令后添加 `--approve --approved-by` 和本笔批准原话。结果以 PNG 分版，提示词存同目录的 `_gemini/`，账本记录输入哈希、输出路径和费用。没有批准时脚本不会调用 CLI。
- 参考图最多 14 张，角色参考控制在 4 张以内。手机拍出的 MPO 照片会自动取主图，转成不带拍摄信息的临时 JPEG 提交，原文件不变。蒙版为无透明度的黑白 PNG，与底图按 EXIF 方向显示后的尺寸相同。返回图与底图同画幅但像素数不同时，先缩放到底图尺寸再合成。画幅不同则保留候选图待人工处理。脚本会检查蒙版外像素，若发生变化就从底图还原。蒙版编辑默认 2K，其他默认 1K。正式帧统一用 `frames.py check` 和 `fit` 核对尺寸。
- 超时或回执异常时，`unknown` 会占用预估预算。相同输出路径、提示词、参考图、蒙版和生成参数的未决任务会拦截重复付费，不影响本地试算。先核实 Google 账单，再用 `gemini_image.py settle <影片目录或角色目录> <图片任务ID> --cost-yuan <核实金额> --note "依据"` 登记。未扣费填 0，有扣费按核实的人民币金额填。已生成但用量不全的记录也能据实更正。
- 批量二维镜头优先用 `codex_image.py --prompt ... --ref ... --out ...`，画幅默认跟随影片。将入选的首尾帧按项目约定保存，任何正式帧变动都须在视频提交前重审。
- `codex_image.py` 优先读取本次会话目录和回执中的输出路径，排除输入参考图。CLI 成功但未提供会话 ID 或输出路径时，只在新增图片来自同一目录时按时间查找。遇到多个候选会话时，请先核对 `_codex/` 日志。遇到额度限制（退出码 4）时暂停生图。

### 草图与正式帧尺寸

`sketch.py` 读取分镜文件所属影片的画幅。`frames.py fit` 优先读取输出目录所属影片，其次读取输入图片所属影片。`frames.py check` 逐图核对所属影片的画幅，片外只报告实测尺寸与比例。三个命令均可用 `--ratio` 显式指定目标画幅。

| 画幅 | 首尾帧默认尺寸（720p） | 草图和交付默认尺寸（1080p） |
| --- | --- | --- |
| 16:9 | 1280×720 | 1920×1080 |
| 9:16 | 720×1280 | 1080×1920 |
| 4:3 | 1112×834 | 1664×1248 |
| 3:4 | 834×1112 | 1248×1664 |
| 1:1 | 960×960 | 1440×1440 |
| 21:9 | 1470×630 | 2206×946 |

片外草图可在 `sketch.json` 中设置 `ratio`。片外 `fit` 可以只给 `--size`，按该尺寸裁剪缩放。两者缺少画幅信息时沿用 16:9。用 `fit --size ''` 可只裁剪、不缩放。

### 角色与镜头审核

角色审核使用[模板 11](prompts/11_角色审核.md)。只有模式 A 允许用 `--image` 传入 `characters/<角色名>/ref/` 下的参考照片。模式 B 和镜头审核都以 `角色说明.md` 锁定的版本为基准。两种模式的报告均保留十项外观比对结果及依据。请按实际情况替换导演、路径和造型要求。`--director` 写当前代理的模型系列名，不限于 `claude`、`codex`（如 Antigravity 写 `gemini`），脚本会把材料交给导演之外的审稿方。

```bash
# 建角色，报告归入项目角色库
.venv/bin/python scripts/review.py run --template 11 --character-mode A --director codex \
  --image characters/主角/ref/照片.jpg --image characters/主角/设定_脸部特写.png \
  --image characters/主角/设定_多角度.png -o characters/主角/审核/角色审核_v1.md

# 用户锁定角色后，审核本片样帧
.venv/bin/python scripts/review.py run --template 11 --character-mode B --director codex \
  --image characters/主角/设定_脸部特写.png --image characters/主角/设定_多角度.png \
  --image films/demo/03_style/samples/样帧.png --context "允许换装，保持定稿头身比"
```

`run` 根据全部图文材料确定影片，默认将报告写入片内 `reviews/`。用 `-o` 另存报告也会追加片内审核记录。材料来自多部影片时用 `--film` 指定归属，材料全部在片外时用 `-o` 指定报告文件。

建镜只会创建目录和计划模板。完成故事、分镜与画风确认、单镜计划审核及首尾帧检查后，再执行镜头审核。人脸较小时追加 `frames.py tiles` 切出的脸部放大图，相邻镜头已绘制时追加上一镜尾帧与下一镜首帧。三维辅助镜头通过额外的 `--image` 传入两张选定参考图。每张图以所在目录和文件名标注，审稿方可据此区分镜头与角色，用途仍可用 `--context` 补充。

```bash
.venv/bin/python scripts/review.py shot films/demo/04_shots/S01 --director codex --model mini --duration 6 \
  --file films/demo/02_storyboard/分镜表.md --file films/demo/02_storyboard/色表.md \
  --image characters/主角/设定_脸部特写.png --image characters/主角/设定_多角度.png \
  --image films/demo/03_style/characters/本片造型.png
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

# 本地 Lanczos 按粗剪画幅放大至 1080p BT.709 并混入音轨（文件@起始秒:增益dB）
"$py" scripts/post.py deliver films/demo/05_post/粗剪.mkv \
  -o films/demo/06_delivery/成片.mp4 \
  --add films/demo/05_post/配乐.wav@0:-6 \
  --add films/demo/05_post/旁白.mp3@1.5:-3

# 按剪辑表抽查各切点前后 3 帧
"$py" scripts/post.py frames films/demo/06_delivery/成片.mp4 \
  -o films/demo/06_delivery/切点检查 --edl films/demo/05_post/粗剪.edl.json --sheet
```

保留同期声时，`ingest` 会按帧位置裁剪 48 kHz 立体声 WAV。`--hold-start` 在开头补静音，`--freeze-from` 仅定格画面，原声继续播放，短音轨末尾补静音。变速时仍跳过同期声导出。`assemble` 按同名 WAV 生成剪辑表，试听确认后可在 `deliver` 加 `--clip-audio`，也可同时使用 `--add`。

如需 Colab GPU 超分，先告知预计积分消耗，取得用户同意后再给上面的 `deliver` 命令追加 `--sr --sr-gpu T4`，保留所需的 `--add` 音轨。首次计算会上传画面，缓存命中时可在本地复用。

Colab 安装 [spandrel 0.4.2](https://pypi.org/project/spandrel/0.4.2/)。[远程脚本](scripts/remote/colab_sr_job.py) 固定了 [animevideov3](https://github.com/xinntao/Real-ESRGAN/releases/tag/v0.2.5.0) 和 [x4plus_anime](https://github.com/xinntao/Real-ESRGAN/releases/tag/v0.2.2.4) 的发行地址及实测 SHA-256。权重缓存校验失败时会重新下载，下载文件仍不匹配时停止加载。新生成的超分视频旁会记录权重摘要和依赖版本，原有视频缓存沿用既有复用条件。

`assemble` 优先使用时间线的 `size`，省略时沿用首个片段的像素尺寸。`deliver` 根据粗剪画幅选择上表的交付尺寸，也可用 `--size 宽x高` 指定偶数宽高。拼接与交付遇到不同画幅时会等比缩放、居中补黑边。需要满屏构图时请先确认裁切范围。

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

项目脚本采用首尾帧双图模式提交生成。立项时通过 `film.py new --model` 指定影片默认模型，同一影片也可按镜头混用不同模型，费用统一记入片内 `ledger.jsonl`（美元账单按配置汇率折算为人民币计入 `budget_yuan`）。

| `--model` | 模型 ID | 服务商 | 单镜时长（整数秒） | 分辨率与画幅支持 | 配置文件 |
| --- | --- | --- | --- | --- | --- |
| `mini` | `doubao-seedance-2-0-mini-260615` | 火山方舟 | 4–15 秒 | 480p / 720p；宽高比随首帧（`adaptive`） | [config/seedance.json](config/seedance.json) |
| `2.0` | `doubao-seedance-2-0-260128` | 火山方舟 | 4–15 秒 | 480p / 720p / 1080p；宽高比随首帧 | [config/seedance.json](config/seedance.json) |
| `2.5` | `doubao-seedance-2-5-260628` | 火山方舟 | 4–30 秒 | 480p / 720p / 1080p；宽高比随首帧 | [config/seedance.json](config/seedance.json) |
| `omni` | `gemini-omni-1.2-flash` | Gemini API | 3–10 秒 | 360p / 720p / 1080p / 4k；仅限 `16:9` 与 `9:16` | [config/omni.json](config/omni.json) |

上表列出本项目配置可试算的组合。Seedance `2.0` 的分辨率列表还含 `4k`，但目前缺少对应单价和尺寸，脚本会拒绝报价。价格与汇率为配置快照，实际可用性和费用以服务商为准。

## 测试与版本控制

运行离线单元测试（Mock 外部 CLI 与网络请求，不消耗 API 额度）：

```bash
.venv/bin/python -m unittest discover -s tests
```

视频读写测试在临时目录中使用本机的 `ffmpeg` 和 `ffprobe`。缺少任一命令时会跳过这些测试，仍可运行其余测试以及 `post.py -h` 和 `post.py bars`。

仓库使用文件白名单。除文档流程图外，公开示例中的媒体仅限《御剑飞行》成片与封面。其他影片、角色资料、任务账本和本地输出均应留在 `films/`、`characters/`、`output/` 及生成记录目录 `_codex/`、`_gemini/` 等忽略目录。

排查问题时，请用虚构数据复现。任务响应、签名下载地址、审稿报告、用户确认原话、终端日志和带场景的 HTML 均可能含私人信息或作品内容，不要原样附在 Issue、提交或示例里。

## 常见问题

- **`video_gen.py submit` 提示未通过审核或要求重审**
  提交预检会校验 `prompt.txt`、`first.png`、`last.png` 的 SHA-256 哈希与 `review.json` 完全一致。若审稿通过后修改过任一文件，或跨服务商切换了目标模型（如从火山方舟 `mini` 切换至 Gemini `omni`），须重新执行 `review.py shot`（或子代理审核后用 `video_gen.py review` 登记）再报价提交。
- **视频提交超时或提示重复提交**
  Seedance 和 Omni 在发送付费请求前先登记占位。拿到真实 ID 后转入该任务，明确拒绝时释放预算，超时、断线或回执异常时保留预估。同一镜头、同一组首尾帧和提示词、相同生成参数的未决任务会拦截重复付费。只报价仍按原流程检查审核和预算。
  - 已有真实任务 ID 时，继续执行 `video_gen.py wait <镜头目录> <任务ID>`。下载中断也用原 ID 继续。
  - 只有占位 ID 时，先在火山方舟控制台（`unknown-ark-*`）或 Google AI Studio（`unknown-omni-*`）核实。找回真实 ID 后，执行 `video_gen.py wait <镜头目录> <任务ID> --placeholder <占位ID>`。同一镜头、同一服务商只有一笔待核实占位时可省略 `--placeholder`。查询回执有效后，真实任务承接原预估和批准依据，用量缺失时暂按预估入账。旧流程后续的 `void` 只归档已关联的占位，费用仍归真实任务。
  - 只有确认未建单且未扣费时才执行 `video_gen.py void <镜头目录> <占位ID> --note "核实依据"` 释放冻结预算。已有扣费但尚未找到任务时，保留占位并继续核账。
  - 如果 `wait` 期间同一任务被作废，迟到的回执会触发核账提示，账本保留作废记录。此时请核对服务商账单和本地回执，避免直接重提。
- **局部贴回时背景单一，无法判断错位**
  `frames.py paste` 在选框覆盖全图、框外为纯色或多个位移同分时保持原位。用 `frames.py diff` 复查叠图，需要手动控制时可加 `--no-align`。同名输出按现有最高版本号递增，保留编号空缺。
- **Colab `--sr` 超分返回退出码 `3` 或进程意外中断**
  当检测到 Colab 余额低于 `2 CCU` 时脚本拒绝新开实例并返回退出码 `3`，去掉 `--sr` 即可回退至本地 Lanczos 1080p 交付。正常结束或报错时脚本会自动关机；若本地进程被强行终止（如 `SIGKILL`），请立即在终端执行 `colab stop -s <会话名>` 停止云端实例，避免继续扣减计算单元。
- **`gemini-api tts --multi-speaker` 报错 `the text has no speaker label`**
  多角色对话文本中的说话人名称必须与 `--multi-speaker "甲=Kore,乙=Puck"` 中的键名一致，且名称后须使用**英文半角冒号**（`甲: 台词`）；使用中文全角冒号（`甲：`）会触发该错误。

## 许可

本项目采用 [MIT 许可证](LICENSE)。许可中的“软件”（Software）包括本仓库内的代码、配置、文档、提示词、测试和示例作品，也包括《御剑飞行》的成片、封面、片中角色美术、剪辑表及《乘风过金顶》的配乐、乐谱与合成脚本。

允许使用、修改、再分发和商业使用。复制全部或实质性部分时，请随副本保留版权声明和 MIT 许可声明。

许可范围限于项目作者有权授予的部分。第三方软件和服务沿用各自的许可与条款。人物肖像等第三方权利不在本许可范围内。
