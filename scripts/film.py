#!/usr/bin/env python3
"""片子管理：新建片子、添加镜头、记录用户确认、查看进度。

用法：
  film.py new <片名> --length 60 --ratio 16:9 --budget 100 --model mini|2.0|2.5|omni [--image-route hybrid|codex|gemini]
  film.py add-shots <片名> S01-S12            # 或 S01 S02 S05
  film.py confirm <片名> story|style --quote "用户确认时的原话"
  film.py status <片名>
"""
from __future__ import annotations

import argparse
import math
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (FILMS, account_io_lock, die, ledger_tasks, load_film, load_json, log_decision,  # noqa: E402
                    now, omni_config, pad, parse_ratio, rel, resolve_film, save_json, sha256,
                    task_totals, video_models)

DIRS = [
    "01_story",
    "02_storyboard/sketches",
    "03_style/characters",
    "03_style/samples",
    "04_shots",
    "05_post",
    "06_delivery",
]

IMAGE_ROUTES = {
    "hybrid": "混用（二维批量用 Codex，写实肖像、角色偏差与局部修图优先评估 Gemini）",
    "codex": "仅 Codex 生图",
    "gemini": "优先 Gemini 生图",
}

REQ_TEMPLATE = """# 我的要求（监督 agent 据此核对，有新要求随时追加）

- 片长：{length} 秒
- 画幅：{ratio}
- 视频模型：{model}
- 生图分工：{image_plan}（付费逐张批准）
- 总预算：¥{budget}
- 配乐：{music}
- 字幕：{subtitles}
- 想法 / 初步剧情：
- 参考片：
- 配色喜好：
- 其他要求：
"""

LOG_TEMPLATE = """# 审核记录

所有决定、审核结论和花费都记在这里，按时间往下追加。用户回来可以推翻任何一条。

"""

PLAN_TEMPLATE = """# {shot} 首尾帧计划（先写这个，审核通过再画）

- 分镜：（从 02_storyboard/分镜表.md 抄这一镜那一行）
- 生成秒数：
- 机位 / 景别 / 运镜：
- 首帧画什么：（人在哪、朝哪、表情、手放在哪、哪些道具必须出现）
- 尾帧画什么：
- 中间发生什么：（只写一两个主要动作，写清谁先谁后、往画面哪边）
- 画法：先画哪张（一般先画内容多的尾帧，再改出首帧）；推近镜头的尾帧可用 frames.py pushin 从首帧裁出
- 生图分工：{image_plan}。本镜首帧 / 尾帧 / 局部修改分别选用：
- 参考版本：锁定的角色脸部特写、多角度设定图、本片造型、画风样帧（不附原始照片）：
- 可复用的图：（同地点同机位的上一张图）
- 风险点：（对照 prompts/06_模型易错对照表.md）
"""


def parse_shots(specs: list[str]) -> list[str]:
    out: list[str] = []
    for s in specs:
        m = re.fullmatch(r"S(\d+)-S?(\d+)", s, re.I)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            width = max(2, len(m.group(1)))
            out += [f"S{n:0{width}d}" for n in range(a, b + 1)]
        elif re.fullmatch(r"S\d+[A-Za-z]?", s, re.I):
            out.append(s.upper())
        else:
            die(f"镜头编号写成 S01、S01-S12 这种：{s}")
    return out


def cmd_new(a):
    if not math.isfinite(a.budget) or a.budget < 0:
        die("预算必须是非负有限金额，0 表示不允许花费", 2)
    models = video_models()
    model = getattr(a, "model", None)
    if not model or model not in models:
        die(f"立项必须通过 --model 指定视频模型（可选：{', '.join(models)}）", 2)
    ratio = getattr(a, "ratio", "16:9")
    parse_ratio(ratio)
    omni_models = (omni_config() or {}).get("models", {})
    if model in omni_models:
        allowed_ratios = omni_models[model].get("ratios", ["16:9", "9:16"])
        if ratio not in allowed_ratios:
            die(f"模型 {model} 只支持画幅 {' / '.join(allowed_ratios)}，当前是 {ratio}", 2)
    d = FILMS / a.name
    route = getattr(a, "image_route", "hybrid")
    if route not in IMAGE_ROUTES:
        die(f"未知生图分工 {route}，可选 {', '.join(IMAGE_ROUTES)}", 2)
    if d.exists():
        die(f"已存在：{rel(d)}（不会覆盖）")
    for sub in DIRS:
        (d / sub).mkdir(parents=True, exist_ok=True)
    film = {
        "title": a.name,
        "created": now(),
        "length_sec": a.length,
        "ratio": a.ratio,
        "budget_yuan": a.budget,
        "music": a.music,
        "subtitles": a.subtitles,
        "default_model": a.model,
        "image_route": route,
        "resolution": "720p",
        "gates": {"story": None, "style": None},
    }
    with account_io_lock(d, exclusive=True):
        save_json(d / "film.json", film)
    (d / "我的要求.md").write_text(REQ_TEMPLATE.format(image_plan=IMAGE_ROUTES[route], **vars(a)), encoding="utf-8")
    (d / "审核记录.md").write_text(LOG_TEMPLATE, encoding="utf-8")
    (d / "ledger.jsonl").touch()
    log_decision(d, f"新建片子：片长 {a.length}s，画幅 {a.ratio}，预算 ¥{a.budget}，视频模型 {a.model}，生图 {route}")
    print(f"✓ 已建好 {rel(d)}")
    for sub in DIRS:
        print(f"  {sub}/")


def cmd_add_shots(a):
    d = resolve_film(a.film)
    image_plan = IMAGE_ROUTES[load_film(d).get("image_route", "hybrid")]
    for shot in parse_shots(a.shots):
        sd = d / "04_shots" / shot
        if sd.exists():
            print(f"  跳过 {shot}（已存在）")
            continue
        (sd / "takes").mkdir(parents=True)
        (sd / "plan.md").write_text(PLAN_TEMPLATE.format(shot=shot, image_plan=image_plan), encoding="utf-8")
        print(f"  ✓ {rel(sd)}")


def cmd_confirm(a):
    d = resolve_film(a.film)
    if not a.quote.strip():
        die("--quote 必须写用户确认时的原话")
    name = {"story": "故事", "style": "画风"}[a.gate]
    with account_io_lock(d, exclusive=True):
        film = load_json(d / "film.json")
        film.setdefault("gates", {})[a.gate] = {"time": now(), "quote": a.quote}
        save_json(d / "film.json", film)
        log_decision(d, f"用户确认{name}：「{a.quote}」")
    print(f"✓ 已记录：用户确认{name}")


def review_state(sd: Path) -> str:
    r = load_json(sd / "review.json")
    if not r:
        return "未审"
    if r.get("verdict") != "通过":
        return "不通过"
    for key, fname in (("prompt", "prompt.txt"), ("first", "first.png"), ("last", "last.png")):
        f = sd / fname
        want = r.get("hashes", {}).get(key)
        if want and (not f.exists() or sha256(f) != want):
            return "过期(文件改过)"
    return "通过"


def cmd_status(a):
    d = resolve_film(a.film)
    film = load_film(d)
    gates = film.get("gates", {})
    print(f"《{film.get('title')}》 片长 {film.get('length_sec')}s　画幅 {film.get('ratio')}　"
          f"模型 {film.get('default_model')}　预算 ¥{film.get('budget_yuan')}")
    print(f"  故事确认：{'✓ ' + gates['story']['time'] if gates.get('story') else '✗ 未确认'}")
    print(f"  画风确认：{'✓ ' + gates['style']['time'] if gates.get('style') else '✗ 未确认'}")
    tasks = ledger_tasks(d)
    confirmed, pending = task_totals(tasks)
    print(f"  生图：{IMAGE_ROUTES[film.get('image_route', 'hybrid')]}")
    print(f"  片内生图与视频：已入账 ¥{confirmed}，在途或待核实 ¥{pending}")
    shots = sorted(p for p in (d / "04_shots").iterdir() if p.is_dir()) if (d / "04_shots").exists() else []
    if not shots:
        print("  （还没有镜头，用 film.py add-shots 添加）")
        return
    cols = [("镜头", 7), ("计划", 6), ("首帧", 6), ("尾帧", 6), ("提示词", 8), ("审核", 16), ("片段", 4)]
    print("\n  " + "".join(pad(n, w) for n, w in cols))
    for sd in shots:
        def mark(f):
            return "✓" if (sd / f).exists() else "·"
        takes = len(list((sd / "takes").glob("*.mp4"))) if (sd / "takes").exists() else 0
        row = [sd.name, mark("plan.md"), mark("first.png"), mark("last.png"), mark("prompt.txt"),
               review_state(sd), str(takes)]
        print("  " + "".join(pad(v, w) for v, (_, w) in zip(row, cols)))
    fails = [t for t in tasks.values() if t.get("status") in ("failed", "expired")]
    if fails:
        print(f"\n  失败的任务 {len(fails)} 个，详情见 ledger.jsonl")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("new", help="新建片子目录")
    p.add_argument("name")
    p.add_argument("--length", type=int, required=True, help="片长（秒）")
    p.add_argument("--ratio", default="16:9")
    p.add_argument("--budget", type=float, required=True, help="总预算（元），0 表示不允许花费")
    p.add_argument("--music", default="无")
    p.add_argument("--subtitles", default="无")
    p.add_argument("--model", required=True, choices=video_models(),
                   help="影片默认视频模型（必填，由用户立项时选定；单镜仍可混用）")
    p.add_argument("--image-route", choices=IMAGE_ROUTES, default="hybrid",
                   help="生图分工，默认混用。codex 仅用 Codex，gemini 优先 Gemini。选择分工不批准任何费用")
    p.set_defaults(func=cmd_new)

    p = sub.add_parser("add-shots", help="添加镜头目录")
    p.add_argument("film")
    p.add_argument("shots", nargs="+")
    p.set_defaults(func=cmd_add_shots)

    p = sub.add_parser("confirm", help="记录用户对故事/画风的确认")
    p.add_argument("film")
    p.add_argument("gate", choices=["story", "style"])
    p.add_argument("--quote", required=True)
    p.set_defaults(func=cmd_confirm)

    p = sub.add_parser("status", help="查看进度")
    p.add_argument("film")
    p.set_defaults(func=cmd_status)

    a = ap.parse_args()
    a.func(a)


if __name__ == "__main__":
    main()
