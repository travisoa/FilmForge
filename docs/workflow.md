# 短片制作完整流程

[返回流程概览](../README.md#架构与工作流程)

```mermaid
flowchart TD
  subgraph Prep["1. 前期策划与门禁"]
    Story["立项与逐镜剧本 (film.py / 01_story)"] --> StoryGate{"独立审稿 + 故事确认"}
    StoryGate --> Board["分镜表、色表与色块草图 (sketch.py / 02_storyboard)"]
    Board --> BoardGate{"独立审核 + 分镜确认"}
    BoardGate --> Style["二维样帧优先 Codex，角色造型按模式 B 审核"]
    Style --> StyleGate{"画风确认 (含可选三维渲染样帧)"}
  end

  CharDraw["项目角色库：写实优先 Gemini，二维优先 Codex"] --> CharLock["模式 A 对照照片审核，用户锁定角色"]
  CharLock -.->|定稿图| Style
  CharLock -.->|容貌基准| Designs
  PaidImage["Gemini 生图逐张报价、批准与记账"] -.-> CharDraw
  PaidImage -.-> Style
  StyleGate --> Designs["角色与固定道具设定 (对照定稿角色审核)"] --> ShotPlan["逐镜计划审核 (04_shots/Sxx/plan.md)"]

  subgraph Routes["2. 逐镜制作（三条路线可按镜混用）"]
    ShotPlan -->|直接绘制路线| Draw2D["二维首尾帧优先 Codex，可用 Gemini 蒙版局部修改"]
    PaidImage -.-> Draw2D
    Draw2D --> Check2D["核对容貌、线条、背景和尺寸 (frames.py → first/last.png)"]

    ShotPlan -->|三维路线| Freeze["片内冻结资产与三维场景准备 (sets/_lib & 布景/轨迹)"]
    AssetLib["配套库 FormForge (通用模型 / 模板 / 三维工具)"] -.->|整包复制与哈希校验| Freeze
    Freeze --> Previs["Three.js 实时调镜与着色 / Blender 预演"]
    Previs --> CamConfirm{"确认机位与画面方案 (3d/vN/choice.json)"}
    CamConfirm -->|直接导出或同步至 Blender 渲染| Render3D["Three.js 或 Blender 新版本出图 (3d/vN/)"]

    Render3D -->|三维辅助路线| RefOut["导出起止参考图 (ref-first/last.png)"]
    RefOut -->|作为 --ref 传入| Draw2D

    Render3D -->|整段渲染路线| FullRender["逐帧 PNG → FFV1 无损片段 (clip.mkv)"]
  end

  subgraph GenGate["3. 视频生成网关"]
    Check2D --> PromptReview["编写 prompt.txt + 跨模型审稿哈希绑定 (review.py shot)"]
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
