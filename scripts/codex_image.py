#!/usr/bin/env python3
"""调用 Codex（画师）出一张图，并把图拷回项目。

  codex_image.py --prompt 提示词.txt --out films/片名/04_shots/S03/last.png [--ref 设定图.png ...]
  echo "..." | codex_image.py --prompt - --out ...

做的事：
1. 在提示词前加固定开头（只画一张、不跑命令），默认再加一句横版构图说明。
2. 在一个空的临时目录里运行 `codex exec --skip-git-repo-check -s read-only --json`，
   这样 Codex 不会读到本项目的 AGENTS.md（那是给导演看的）。
3. 从日志里找到 session id，去 ~/.codex/generated_images/<id>/ 取图，按版本号存到 --out（不覆盖）。
4. 提示词和日志存到 --out 同目录的 _codex/ 下。

关卡：图要存进某部片子时，故事没确认不画；存进 04_shots/ 时，画风没确认也不画。
额度：发现 Codex 额度用完就退出（退出码 4），等它恢复，不买额度。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import die, find_film_dir, load_film, log_decision, rel, versioned  # noqa: E402

HEADER = ("Use your image generation tool to create exactly ONE image. Do not run shell commands. "
          "Do not call any other tools (no MCP tools, no memory lookups).")
ASPECT_HINT = {
    "16:9": ("Landscape orientation. Compose for a 16:9 frame: keep all important content inside the "
             "central 16:9 band, because the top and bottom edges will be cropped."),
    "9:16": ("Portrait orientation. Compose for a 9:16 frame: keep all important content inside the "
             "central 9:16 band, because the left and right edges will be cropped."),
}
GEN_DIR = Path.home() / ".codex" / "generated_images"
IMG_EXT = {".png", ".jpg", ".jpeg", ".webp"}
QUOTA_MARKERS = ("usage limit", "rate limit", "quota", "Rate limit", "Usage limit", "额度")


def gate_check(out: Path) -> None:
    film_dir = find_film_dir(out.parent)
    if film_dir is None:
        # 不在任何片子目录里（比如试画），不设关卡
        return
    gates = load_film(film_dir).get("gates", {})
    if not gates.get("story"):
        die("规矩 1：用户确认故事前不画任何图。先让用户确认，再运行 film.py confirm <片名> story --quote …", 2)
    if "04_shots" in out.parts and not gates.get("style"):
        die("规矩 2：用户确认画风前不画正式镜头。先让用户确认画风，再运行 film.py confirm <片名> style --quote …", 2)


def find_images(events: list[dict], thread_id: str | None, started: float) -> list[Path]:
    found: list[Path] = []
    if thread_id and (GEN_DIR / thread_id).is_dir():
        found = sorted(p for p in (GEN_DIR / thread_id).iterdir() if p.suffix.lower() in IMG_EXT)
    if not found:
        # 日志里直接写了路径的情况
        def walk(x):
            if isinstance(x, dict):
                for v in x.values():
                    yield from walk(v)
            elif isinstance(x, list):
                for v in x:
                    yield from walk(v)
            elif isinstance(x, str) and Path(x).suffix.lower() in IMG_EXT:
                yield x
        for ev in events:
            for s in walk(ev):
                p = Path(s).expanduser()
                if p.is_file() and p.stat().st_mtime >= started - 5 and p not in found:
                    found.append(p)
    if not found and GEN_DIR.is_dir():
        # 兜底：本次运行开始之后新出现的图
        found = sorted((p for p in GEN_DIR.rglob("*") if p.suffix.lower() in IMG_EXT
                        and p.stat().st_mtime >= started - 5), key=lambda p: p.stat().st_mtime)
    return found


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--prompt", required=True, help="提示词文件，- 表示从标准输入读")
    ap.add_argument("--out", required=True, help="图存到哪里（存在就自动加 _v2…）")
    ap.add_argument("--ref", action="append", default=[], help="参考图，可多次给")
    ap.add_argument("--aspect", default="16:9", choices=["16:9", "9:16", "none"], help="构图提示，默认 16:9")
    ap.add_argument("--effort", default="medium", help="Codex 推理强度，默认 medium（省额度）")
    ap.add_argument("--timeout", type=int, default=900)
    a = ap.parse_args()

    if not shutil.which("codex"):
        die("找不到 codex 命令")
    text = sys.stdin.read() if a.prompt == "-" else Path(a.prompt).read_text(encoding="utf-8")
    if not text.strip():
        die("提示词是空的")
    refs = [Path(r).resolve() for r in a.ref]
    for r in refs:
        if not r.is_file():
            die(f"参考图不存在：{r}")
    out = Path(a.out).resolve()
    gate_check(out)
    out.parent.mkdir(parents=True, exist_ok=True)

    parts = [HEADER]
    if a.aspect != "none":
        parts.append(ASPECT_HINT[a.aspect])
    if refs:
        parts.append(f"{len(refs)} reference image(s) are attached; follow them for character design, "
                     "colors and style unless the text says otherwise.")
    full_prompt = "\n".join(parts) + "\n\n" + text.strip() + "\n"

    stamp = time.strftime("%Y%m%d-%H%M%S")
    logdir = out.parent / "_codex"
    logdir.mkdir(exist_ok=True)
    (logdir / f"{out.stem}_{stamp}.prompt.txt").write_text(full_prompt, encoding="utf-8")

    workdir = Path(tempfile.mkdtemp(prefix="codex-painter-"))
    cmd = ["codex", "exec", "--skip-git-repo-check", "-s", "read-only", "--json",
           "-C", str(workdir), "-c", f'model_reasoning_effort="{a.effort}"']
    for r in refs:
        cmd += ["-i", str(r)]
    cmd.append("-")
    print(f"→ Codex 出图中（参考图 {len(refs)} 张），通常要 1–3 分钟……", flush=True)
    started = time.time()
    try:
        proc = subprocess.run(cmd, input=full_prompt, capture_output=True, text=True,
                              timeout=a.timeout, cwd=workdir)
    except subprocess.TimeoutExpired:
        die(f"Codex 超过 {a.timeout} 秒没结束", 3)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    (logdir / f"{out.stem}_{stamp}.jsonl").write_text(proc.stdout + "\n--- stderr ---\n" + proc.stderr,
                                                      encoding="utf-8")
    events, thread_id = [], None
    for line in proc.stdout.splitlines():
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        events.append(ev)
        thread_id = thread_id or ev.get("thread_id") or ev.get("session_id")

    imgs = find_images(events, thread_id, started)
    if not imgs:
        blob = proc.stdout + proc.stderr
        if any(m in blob for m in QUOTA_MARKERS):
            die("Codex 额度看起来用完了：等它恢复再画，不要买额度，也不要一次画太多张。"
                f"日志：{rel(logdir)}", 4)
        die(f"没找到生成的图（退出码 {proc.returncode}）。日志：{rel(logdir / f'{out.stem}_{stamp}.jsonl')}", 3)

    saved = []
    for i, src in enumerate(imgs):
        dst = out if i == 0 else out.with_name(f"{out.stem}_extra{i}{src.suffix}")
        if dst.suffix.lower() != src.suffix.lower():
            dst = dst.with_suffix(src.suffix)
        dst = versioned(dst)
        shutil.copy2(src, dst)
        saved.append(dst)

    try:
        from PIL import Image
        info = []
        for p in saved:
            with Image.open(p) as im:
                w, h = im.size
            info.append(f"{rel(p)}  {w}×{h}  比例 {w / h:.3f}{'（不是 16:9，提交前要裁）' if abs(w / h - 16 / 9) > 0.01 else ''}")
    except ImportError:
        info = [rel(p) for p in saved]
    print("✓ 已保存：")
    for line in info:
        print("  " + line)
    if len(saved) > 1:
        print(f"! Codex 画了 {len(saved)} 张（要求只画一张），多出来的也存了，挑一张用")
    film_dir = find_film_dir(out.parent)
    if film_dir:
        log_decision(film_dir, f"Codex 出图：{', '.join(rel(p) for p in saved)}")


if __name__ == "__main__":
    main()
