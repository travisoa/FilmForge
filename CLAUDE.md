@AGENTS.md

## Claude Code 补充说明

- **子代理调用**：使用 `Agent` 工具（`general-purpose`）启动审核、监督或代理会话。审核提示词须指明只读、仅排查问题不修改文件，并仅列出待审文件路径与对应的 `prompts/` 模板，不传入主对话中的既有结论。
- **交叉审稿**：故事审核（`02`）、角色审核（`11`）、提交前审核（`07`）与成片复核（`09`）优先运行 `review.py … --director claude`（默认先调用 Codex 审稿，配额耗尽或不可用时自动回退至隔离的 Claude 只读无头会话）。双方均不可用时，改用 `Agent` 工具启动子代理审核。故事、角色与成片复核保存独立报告，只有提交前审核执行 `video_gen.py review --reviewer "claude 子 agent" --model <目标模型>` 登记。
- **图像与视频检查**：使用 `Read` 工具直接查看图像；检查局部细节前先用 `frames.py tiles` 切块放大，检查视频片段前先用 `post.py frames … --sheet` 抽帧生成总表。
