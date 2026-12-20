# Video_creation 工作流与代理规范

本项目支持按镜头选择制作路线：直接绘制首尾帧交由视频模型生成、使用三维参考辅助绘制后交由视频模型生成，或由三维引擎（Blender / Three.js）整段渲染。导演代理（Claude 或 Codex）负责剧本、分镜、配色、提示词、质量检查与后期处理。整体架构与流程图见 [README.md](README.md#架构与工作流程)，各阶段提示词模板位于 `prompts/`。

**成本控制原则**：将问题拦截在低成本阶段。在文字阶段解决叙事与逻辑漏洞，在静态首尾帧阶段解决构图、角色特征与跨镜连续性问题，全部校验通过后再提交按秒计费的视频生成任务。

## 公开示例与工作文件

- 只收录通用源码、文档、模板、测试与脱敏示例。媒体仅限 `examples/sword-flight/` 中的成片和封面。
- 其他影片、角色设定、真人参考、生成任务、账本、审稿与确认记录都留在本地。禁止上传密钥、带签名的下载链接或内嵌上述资料的文件。
- 新增文件先审查路径、内容与媒体元数据，再更新白名单。逐项暂存并检查 `git diff --cached`，不要使用 `git add -f`。

## 职责分工

| 角色 | 职责范围 |
| --- | --- |
| 用户 | 确定创作方向，确认故事、分镜、画风与三维调镜参数，逐笔批准付费生成任务，验收动态画面与音频听感 |
| 导演（当前代理） | 编写剧本、分镜、配色与全部提示词；调度生图、审稿与视频生成脚本；抽帧放大检查每张图与每段视频；执行代码后期 |
| Codex（生图） | 绘制画风样帧、角色与道具设定图、镜头首尾帧。由导演通过 `scripts/codex_image.py` 调用（若导演自身为 Codex，可直接使用内置生图工具并按目录约定保存） |
| Seedance / Gemini Omni | 基于首尾帧生成视频片段，统一通过 `scripts/video_gen.py` 调用（`--model mini\|2.0\|2.5\|omni`） |
| Three.js（按镜头选用） | 实时交互调镜、着色与动态对照；可导出相机参数同步至 Blender，也可按需直接导出起止参考图或整段渲染帧序列（配套项目 `3D_Modelling` 提供刚体预演，导出和同步需按镜头适配） |
| Blender（按镜头选用） | 在片内冻结资产、布景、灯光与动作约束，承担高精度离线光追、光学景深与卡通矢量描线渲染 |

## 核心约束

1. **故事确认门禁**：用户确认故事前不得绘制片内图像，`codex_image.py` 会校验 `film.json` 中的 `gates.story`。
2. **画风确认门禁**：用户确认画风前不得绘制正式镜头首尾帧（`04_shots/` 下图像），脚本校验 `gates.style`。
3. **付费视频提交四步校验**：向 Seedance 或 Gemini Omni 提交生成前须依次完成：
   1. 独立审核：按 `prompts/07_提交前审核.md` 核对提示词与首尾帧，优先使用 `review.py shot` 跨模型审稿（见[独立审核与交叉审稿](#独立审核与交叉审稿)）。
   2. 登记结论：`review.py shot` 会自动登记；使用子代理审核时通过 `video_gen.py review` 登记。
   3. 输出报价：向用户展示单镜预估费用。
   4. 逐笔批准：按镜头与报价取得用户明确同意后，执行 `submit --approve --approved-by "用户确认原话"`。四线程模式下代理也不得代批；预算为 0 时仅可执行免费步骤；等待确认期间先推进其他已授权工作。
4. **后期优先于重拍**：视频片段存在瑕疵时优先通过 `post.py ingest` 修复（裁剪首尾、尾帧定格、色彩匹配、补推镜）。无法修复时仅重拍该镜，且重拍前须先修改提示词或首尾帧。
5. **版本化保存**：所有修改另存新文件（脚本自动追加 `_v2`、`_v3`），不覆盖、不删除旧图像与历史视频片段，保留各版本供剪辑选版。
6. **盲区声明**：代理未直接检查或无法感知的内容（视频动态流畅度、音频听感）须明确告知用户人工核验。
7. **配额与账单异常（不执行充值或购置额度）**：
   - `video_gen.py` 退出码 `3`（欠费、余额不足、Gemini 未开通付费层或触达消费上限）：立即停止提交，先将已有片段粗剪供用户查看。
   - `video_gen.py` 退出码 `4`（请求频率或日配额限流）：等待配额恢复后再提交，避免连续重试，期间先推进其他已授权工作。
   - `codex_image.py` 退出码 `4`（Codex 额度耗尽）：暂停批量生图，等待额度恢复。
   - `post.py deliver --sr` 退出码 `3`（Colab 计算单元不足）：去掉 `--sr` 改用本地 Lanczos 交付。Colab 未登录时请用户本人在终端运行 `colab usage` 完成授权，授权码不经过对话传输。
8. **密钥安全**：凭证仅存于系统钥匙串或环境变量（Seedance 为 `ark-api-key`，Azure 语音为 `azure-speech-key`，MiniMax 语音为 `minimax-api-key`，Gemini Omni / TTS 通过 `gemini-api auth login` 存入钥匙串）。密钥永不打印、不写入文件，也不要求用户在对话中提供明文。
9. **三维方案确认与版本隔离**：Three.js 或 Blender 的调镜与画面方案须经用户明确确认后，方可落盘至新建镜头版本（`3d/vN/`）执行直接渲染或跨引擎同步，同时记录用户确认原话、镜头号、基准版本与参数。预演通过、导出 JSON 或命令行参数均不能替代确认；调镜确认、付费生成审批与成片选版分别独立处理。含场景的 HTML、轨迹、片内参数与试验工程仅保存在本地。

## 项目初始化

1. 向用户确认立项参数：目标片长、画幅比例、总预算、是否需要配乐与字幕，以及主题构想、参考影片与色彩倾向。
2. 运行 `.venv/bin/python scripts/check_env.py` 检查环境，向用户反馈缺失项。
3. 运行 `.venv/bin/python scripts/film.py new <片名> --length 60 --budget 100 [--model mini|omni]` 初始化目录 `films/<片名>/`。
4. 将用户提出的全部要求持续记录并追加至 `films/<片名>/我的要求.md`。

## 目录结构约定

```text
films/<片名>/
  film.json          影片参数（片长、画幅、预算、默认模型）及 story / style 确认门禁
  我的要求.md         用户提出的创作与制作要求汇总
  审核记录.md         阶段决定、审核结论与费用记录（按时间追加，脚本自动记录部分条目）
  ledger.jsonl       视频生成任务账本明细（由脚本维护）
  01_story/          故事_v1.md、故事审核_v1.md …
  02_storyboard/     分镜表.md  色表.md  sketch.json  sketches/（单镜色块草图、彩色总表、黑白总表）
  03_style/          画风.md  samples/（画风样帧）  characters/（角色与固定道具设定图）
  04_shots/Sxx/      plan.md  first.png  last.png  prompt.txt  review.json  takes/  tasks/  _codex/
    3d/v1/           可选：镜头工程、params.json、choice.json、参考帧、渲染序列与无损片段
  sets/_lib/<id>/<版本>/  可选：从 3D_Modelling 复制的只读资产副本与清单（布景仅链接此处）
  sets/<场景名>/v1/    可选：多镜头共用布景工程、基础灯光与资产清单
  05_post/           单镜无损中间文件 Sxx.mkv（及同期声 .wav）、timeline.json、粗剪.mkv、粗剪.edl.json
  06_delivery/       成片_v1.mp4  复核.md  总结.md

characters/<角色名>/   项目级角色库（跨片复用，不属于单一影片，可在故事确认前建立）
  ref/               参考图像（仅保存在本地）
  _prompts/          设定图提示词
  设定_*.png          多角度与表情设定图（正面 / 3/4 / 侧面 / 背面 + 表情）；选定版本写入 角色说明.md
```

影片引用项目级角色库时，将选定设定图通过 `--ref` 传给 `codex_image.py`，并在 `03_style/画风.md` 中注明所用版本。

## 制作阶段

### 1. 剧情

- 按 `prompts/01_完善剧情.md` 与用户迭代完善故事，定稿后按镜头写入 `01_story/故事_vN.md`，首行写明核心主旨（「一句话：……」）。
- 启动独立审核（仅传入故事文件与 `prompts/02_故事审核.md`，不传入对话记录与主观结论），根据审核意见修订。
- 用户确认故事后执行：`film.py confirm <片名> story --quote "用户确认原话"`。

### 2. 分镜与配色

- 按 `prompts/03_分镜与配色.md` 编写 `02_storyboard/分镜表.md`（每镜一行）与 `色表.md`（按场次定义主色、辅色与强调色）。
- 涉及三维制作（Three.js / Blender）的镜头须标明路线（布景参考、运镜参考或整段渲染）、选用渲染端及共用布景与主光设定。
- 如有参考片，先用 `post.py frames 参考片.mp4 -o … --n 24 --sheet` 抽帧分析机位与画面进出比例。
- 编写 `sketch.json` 并运行 `sketch.py` 输出色块草图、彩色总表与黑白总表；若脚本提示前景与背景明度差不足，先调整配色。
- 提交分镜审核，通过后将总表交用户确认。

### 3. 画风与设定图

- 编写画风提示词，调用 Codex 生成 2–3 张样帧存入 `03_style/samples/`。
- 若分镜包含三维整段渲染镜头（Blender 或 Three.js），需另行输出一张所用渲染端的同风格三维样帧存入 `03_style/samples/`，与二维样帧并排比对轮廓、材质、配色、光影与景深并交用户一并确认；中途切换为整段渲染或更换渲染引擎时须先补做样帧确认，未通过则调整着色/渲染参数、切换渲染端或改走参考图辅助绘制路线。
- 用户选定画风后写入 `03_style/画风.md`，执行：`film.py confirm <片名> style --quote "用户确认原话"`。
- 为角色与固定道具生成多角度及表情设定图，存入 `03_style/characters/`，明确标注固定特征的位置（如「左小臂外侧纹身」）。

### 4. 镜头预演与首尾帧

- 执行 `film.py add-shots <片名> S01-S12` 创建镜头目录。每镜先写 `plan.md` 并经审核通过后再开始绘图或建模。
- **三维镜头流程**（同样受故事、画风门禁及镜头计划审核约束）：
  1. **片内资产冻结与分版**：将 `3D_Modelling` 中通过 `video` 验收的资产整包复制至 `sets/_lib/<id>/<版本>/`（保留 `asset.blend` 与 `manifest.json` 并复算 SHA-256，只读不覆盖）。布景（`sets/<场景名>/vN/set.blend`）通过片内相对路径链接冻结副本的 `export` 集合（不直接外链外部仓库），通过追加（Append）将布局、灯组、机位关键帧与对焦对象保存在片内；改全场灯光/共用道具新建布景版本，改单镜机位/补光新建镜头 `3d/vN/` 版本。
  2. **预演与时长设定**：`plan.md` 须分开写明**生成时长**（含剪辑余量，对齐目标视频模型的时长范围与帧率）与**片中时长**。优先使用 Three.js 实时调镜与动态对照（涉及未适配形变或特殊约束时使用 Blender 原生预演），向用户展示起中末帧与完整运动。
  3. **确认与版本落盘**：用户明确选定方案后，在 `plan.md` 与 `审核记录.md` 记录所选参数、渲染端与确认原话，校验镜头号、基准版本、依赖哈希与参数范围（变更影响画面时须重新预演确认）。在新建的 `04_shots/Sxx/3d/vN/` 下保存 `params.json`（资产/布景版本、脚本校验值、起止帧、帧率与尺寸）与 `choice.json`（用户确认原话、基准版本与源哈希）：Three.js 直接出图时核验画幅、帧率、留边与遮挡；同步至 Blender 离线渲染时仅更新新副本的确认参数，保留原有动作、约束与相对链接并回读核验低清预演；失败则保留旧版退回修正。
  4. **分路径交接**：三维辅助路线导出同尺寸起止参考图（`ref-first.png`、`ref-last.png`，保存在 `3d/vN/` 内，不覆盖镜头根目录正式帧），辅助绘制正式首尾帧后进入第 5、6 阶段；整段渲染路线输出连续 PNG 序列并验收无损片段后直接进入第 7、8 阶段。
- **首尾帧绘制与处理规范**：
  - 绘图顺序：固定机位优先绘制信息量较大的一帧（通常为尾帧），再以其为 `--ref` 派生另一帧，保持构图一致；同机位相邻镜头直接基于上一镜图像修改；纯放大推镜可用 `frames.py pushin` 生成，带视差运镜则从同一三维轨迹（Three.js 或 Blender）取起止参考图分别配合 `--ref` 绘制。
  - 尺寸统一：按 `film.json` 画幅执行 `frames.py fit --ratio … --size …`（720p 横屏 `16:9` 为 `1280x720`，竖屏 `9:16` 为 `720x1280`）。
  - 局部贴回：Codex 局部重绘会重算整图，修改后须使用 `frames.py paste` 将变动区域贴回原图。建议配合 `--auto 18–22` 按像素差异沿轮廓贴回（头部、面部整体替换可设 `--close 40`），并加 `--match-color` 消除重绘色偏；`paste` 会先自动对齐，若对齐后全图平均差仍大于 12，说明构图已变，需先用 `diff` 排查。
  - 独立运动道具：飞行小道具（如信封）可在纯品红底上单独绘制，经 `frames.py key --edge` 抠图后用 `overlay` 合成至首尾帧，确保道具形态一致且背景不被重绘。
  - 背景擦除：渐变天空或平涂墙面移除道具时，可用 `frames.py clean` 按行插值修补。
  - 细节与持久物：重点放大核对视线方向（眼珠位置偏移时单独重绘眼部再贴回）；雨滴、帽子、纹身等细小特征须同时绘制在首帧与尾帧中，不能仅靠文本描述维持。
  - 逐项核验：按 `prompts/04_首尾帧检查.md` 检查，配合 `frames.py tiles`（切块放大）、`phone`（小屏可视性）、`diff`（叠图查错位）与 `gray`（明暗层次）。

### 5. 视频提示词与提交前审核

- 按 `prompts/05_七段式视频提示词.md` 编写 `prompt.txt`，并对照 `prompts/06_模型易错对照表.md` 排查高风险描述。
- 提交前独立审核材料包含：`prompt.txt`、`first.png`、`last.png`、相关设定图、分镜表对应行、色表与 `prompts/07_提交前审核.md`（三维辅助镜头另附 `plan.md` 与起止参考图）。审稿方只读不改。
- **交叉审稿**：运行 `review.py shot <镜头目录> --director claude|codex --model <模型> --duration N --file 分镜表.md --file 色表.md --image 设定图.png`（省略 `--model` 时取影片默认模型）。脚本自动附带 `prompt.txt`、首尾帧、`plan.md` 与易错对照表（`omni` 模式下同时附上脚本自动追加英文约束句后的实际发送全文），并自动登记结论。
- **子代理审稿登记**：自行使用子代理审核时，执行 `video_gen.py review <镜头目录> --verdict 通过|不通过 --note "结论摘要" --reviewer "审稿方" --model <模型>`。两种方式均会记录 `prompt.txt`、`first.png`、`last.png` 的哈希，任一文件变更后须重审。
- **跨服务商重审**：`review.json` 记录送审目标模型及服务商。同一服务商内切换模型（如 `mini` 换 `2.5`）可直接提交；跨服务商切换（如 `mini` 换 `omni`）因约束不同，脚本会要求按新模型重审。模型列表由 `config/seedance.json` 与 `config/omni.json` 定义。
- 执行 `video_gen.py submit <镜头目录> --duration N` 获取正式报价，交用户逐笔确认后再附加 `--approve --approved-by "用户确认原话"` 提交。

### 6. 视频生成

- 默认使用 `mini` 或 `omni` 的 720p 规格生成，后期统一放大至 1080p；`2.5` 单价约为 `mini` / `omni` 的 3 倍（720p 下约 ¥1.51/秒 对 ¥0.50/秒），仅用于复杂动作或超长镜头。同一影片可混用不同模型，统一按 `budget_yuan` 控费。
- 不单独制作测试废片，直接从正式镜头开始；尝试新手法时先选 1–2 个高难度镜头验证，确认可行后再批量推进。
- 时长取整数秒，建议按片中时长向上取整并预留 0.5 秒以上剪辑余量：
  - Seedance 2.0 系列（`mini` / `2.0`）：4–15 秒；Seedance `2.5`：4–30 秒；输出宽高比随首帧（`ratio=adaptive`）。
  - Gemini `omni` 首尾帧模式：3–10 秒，画幅仅限 `16:9` 与 `9:16`。
- **异常占位处理**：`omni` 提交未拿到任务 ID 或超时时，账本会写入 `unknown-omni-…` 预估记录冻结对应预算。需先在 Google AI Studio 核实：若任务已创建则执行 `video_gen.py wait <镜头目录> <任务ID>` 并用 `video_gen.py void <镜头目录> <占位ID> --note "核实依据"` 作废占位；确认未建任务也用 `void` 释放预算；已产生扣费则保留记录。
- 视频下载后立即运行 `post.py frames takes/take1.mp4 -o … --n 8 --sheet` 抽帧检查，并提醒用户核验动态与声音。
- **同期声策略**：`mini` 与 `omni` 自带音效通常可择优保留（`omni` 无独立静音参数，不需人声或配乐时在提示词写明 `No dialogue. No background music.` 并在后期忽略同期声）；`2.5` 易混入非预期背景乐，建议舍弃同期声并在后期另配。

### 7. 代码后期

- **三维序列导入**：按 `05_post/timeline.json` 的 `size` 与 `fps` 核对 `0001.png` 起连续编号的 PNG 序列（首尾帧均计入总帧数），在镜头版本目录合成为 8 位 RGB 无损片段（`ffmpeg -n -framerate "$fps" -start_number 1 -i frames/%04d.png -c:v ffv1 -pix_fmt bgr0 clip.mkv`；透明分层与高位深母版另存）。使用 `post.py probe` 校验参数后经 `post.py ingest` 导入（不叠加 `--push`，无裁剪时复核导入前后帧数与 RGB 像素一致），在 `plan.md`、`审核记录.md` 与 `timeline.json` 的 `clips[].file` 中指向实际选用版本。
- **单镜修复**：`post.py ingest` 执行首尾修剪、丢弃过锐首帧（`--drop-first`）、结尾突跳定格（`--freeze-from`）、变速（`--speed`）、按首帧校正色偏（`--match-color`，常用于修正 `mini` 尾段变暗偏冷）及补推镜（`--push`）。
- **分段调色**：`post.py grade` 仅调整饱和度与亮度，启用肤色（`--protect-skin`）与强调色（`--protect`）保护，不添加颗粒、柔光或暗角。
- **转场拼接与节拍**：编写 `05_post/timeline.json` 并运行 `post.py assemble`；配乐卡点先在原曲上测出 BPM 与首拍偏移，再用 `post.py bars --bpm 96 --offset 0.42` 计算小节时间（数值按实测替换）。
- **混音与交付**：`post.py deliver` 默认执行本地 Lanczos 1080p 放大、轻微锐化、BT.709 转换与多轨混音。旁白与对白可选用 `minimax-tts`（支持 `<#0.5#>` 停顿与语气标签）、`azure-tts`（支持 SSML）或 `gemini-api tts`（支持 `--multi-speaker` 双人对话）。
  - **AI 超分（`--sr`）**：调用 Colab GPU 运行 Real-ESRGAN 动画视频模型并自动跳过额外锐化，适合 2D 平涂画风（30 秒短片在 T4 上约消耗 0.1 CCU）。运行前须先告知预计积分消耗并取得用户同意，花费自动记入 `审核记录.md`。
  - 超分缓存 `05_post/<输入名>_sr1920x1080.mkv` 按输入哈希复用，仅调整混音时无需重复开机；超分完成后需与本地 Lanczos 版抽帧对比（`post.py frames … --sheet`），动态交用户确认。
- **切点核验**：执行 `post.py frames 成片.mp4 -o 切点检查 --edl 粗剪.edl.json --sheet`，抽查每个切点前后各 3 帧。

### 8. 复核与归档

- 启动独立复核，仅提供成片、对应剪辑表与 `prompts/09_成片复核.md`，不附带主观结论。
- 编写 `06_delivery/总结.md`，归档画风描述、定稿提示词、问题排查与处理办法，供后续影片参考。

## 独立审核与交叉审稿

- **上下文隔离**：审核方仅接收待审文件路径与对应的审核模板，不传入主对话记录或导演的预设结论。审核方只读不改，不确定项标注「可能」；审核结论原样记入 `审核记录.md`。
- 用户要求时可启用四线程协作模式（主做、审核、监督、代理），见 `prompts/10_四线程.md`。

### `scripts/review.py` 跨模型审稿机制

故事审核（`02`）、提交前审核（`07`）与成片复核（`09`）优先调用另一模型交叉审稿，降低同模型自审盲区：

- **调用方式**：
  - 提交前审核：`review.py shot <镜头目录> --director claude|codex`
  - 通用模板审核：`review.py run --template 02 --file 01_story/故事_vN.md --director … -o 01_story/故事审核_vN.md`（成片复核先用 `post.py frames … --sheet` 导出总表并通过 `--image` 传入；同名报告自动递增版本保存）。
- **回退策略**：默认 `--by auto` 先调用导演之外的另一模型；当对方配额耗尽、未登录、超时或报错时，自动回退至导演同侧的全新隔离只读会话（自审兜底），并将实际审稿方与回退原因写入报告。仅 `shot` 登记时会同步写入 `review.json`。指定 `--by codex|claude` 时不回退。若双方均不可用（至少一方配额耗尽时退出码为 `4`），改用内置子代理按模板审核。仅提交前审核使用 `video_gen.py review --reviewer … --model …` 登记，故事和成片复核保存独立报告并追加审核记录。
- **沙箱隔离**：Codex 在空临时目录中以 `read-only` 沙箱运行；Claude 以 `--restricted` 受限模式运行，仅能读取复制到临时目录中的送审图像，无法访问原目录历史审核记录，且不加载 MCP。Codex 的只读工作目录不等于禁用全部连接器，审稿提示词要求只读指定材料。`shot` 自动检查审核前后 `prompt.txt`、`first.png`、`last.png` 的哈希，变更时拒绝登记。附加设定图、分镜、计划、色表等由导演核对版本，影响结论时重新送审。
- **权限边界**：无论由哪个模型完成审稿，均不能替代用户确认故事、画风或批准付费任务。

## 命令速查

`py` 代表 `.venv/bin/python`，各脚本均支持 `-h` 查看完整选项。

| 用途 | 命令 |
| --- | --- |
| 环境自检 | `py scripts/check_env.py` |
| 建片 / 加镜头 / 查进度 | `py scripts/film.py new …` / `add-shots …` / `status <片名>` |
| 登记用户阶段确认 | `py scripts/film.py confirm <片名> story\|style --quote "确认原话"` |
| Codex 生图 | `py scripts/codex_image.py --prompt p.txt --out …/last.png [--ref 设定图.png]` |
| 分镜色块草图 | `py scripts/sketch.py …/02_storyboard/sketch.json` |
| 图像校验与处理 | `py scripts/frames.py check\|fit\|pushin\|paste\|clean\|key\|overlay\|diff\|gray\|phone\|tiles\|sheet …` |
| 视频报价 / 审核登记 / 提交 / 等待 / 作废占位 | `py scripts/video_gen.py quote\|review\|submit\|wait\|void …` |
| 交叉审稿 | `py scripts/review.py shot <镜头目录> --director claude\|codex …` / `py scripts/review.py run --template 02\|09 …` |
| 花费汇总 | `py scripts/video_gen.py spend <片名>` |
| 后期处理 | `py scripts/post.py probe\|frames\|ingest\|grade\|assemble\|deliver\|bars …` |
| Colab AI 超分交付 | `py scripts/post.py deliver …/05_post/粗剪.mkv -o …/06_delivery/成片.mp4 --sr [--sr-gpu T4] --add …` |
| 离线单元测试 | `py -m unittest discover -s tests` |
| 旁白配音 | `minimax-tts -f 文案.txt -o films/<片名>/05_post/旁白.mp3` / `azure-tts -f 文案.txt -o …/旁白.mp3` / `gemini-api tts -f 文案.txt --out …/旁白.wav` |
| 代码合成配乐 | `py scripts/music.py render …/05_post/配乐/score_vN.json -o …/配乐_vN.wav --preview …/波形.png`；`py scripts/music.py bars …` |

## 接口与计费参数说明

### 火山方舟 Seedance

- **端点**：创建任务 `POST https://ark.cn-beijing.volces.com/api/v3/contents/generations/tasks`，查询状态 `GET …/tasks/{id}`。
- **首尾帧负载**：`content` 传入两个 `image_url` 对象，`role` 分别为 `first_frame` 与 `last_frame`，支持 Base64 内联（单图 < 30 MB，总请求 ≤ 64 MB）。产物下载链接有效期为 24 小时，`video_gen.py` 完成后立即下载至 `takes/`。
- **模型与计价**：`2.5` 为 `doubao-seedance-2-5-260628`（¥70/百万 token，720p），`2.0` 为 `doubao-seedance-2-0-260128`（¥46/百万 token），`mini` 为 `doubao-seedance-2-0-mini-260615`（¥23/百万 token）。视频 token 估算公式为 $\text{秒数} \times \text{宽} \times \text{高} \times 24 / 1024$（720p 下 `mini` 约 ¥0.50/秒，`2.5` 约 ¥1.51/秒），按返回的 `usage.completion_tokens` 记录用量。开通条件与实际扣费请查服务商控制台。参数维护在 `config/seedance.json`。

### Gemini Omni

- **端点与调用**：模型 ID 为 `gemini-omni-1.2-flash`，底层接口为 `POST https://generativelanguage.googleapis.com/v1beta/interactions`（`background=true` 异步创建，`GET …/interactions/{id}` 查询）。`video_gen.py --model omni` 通过 `gemini-api` CLI 调用，不直接读取明文密钥。
- **首尾帧与规格限制**：`input` 依次传入首帧、尾帧与文本提示词，脚本在提交负载末尾自动补充单镜连续与首尾帧绑定英文说明（不修改磁盘 `prompt.txt`）。双图首尾帧模式仅支持 **3–10 秒**整数时长、**`16:9` 或 `9:16`** 画幅、24 fps，含不可见 SynthID 水印。
- **计价与门槛**：无免费层，须绑定开通 **Paid Tier** 的项目。视频输出 \$12/百万 token（360p 为 1,931 token/秒；720p 为 5,792 token/秒，约 \$0.0695/秒；1080p 为 8,688 token/秒；4k 为 17,376 token/秒），图文输入 \$1.50/百万 token。计价与参考汇率维护在 `config/omni.json`，统一折算人民币计入 `budget_yuan`。
