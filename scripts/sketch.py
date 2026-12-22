#!/usr/bin/env python3
"""分镜色块草图：按影片画幅绘制 1080p 单镜草图，标出 38% / 62% 构图线，拼成总表和黑白总表。

  sketch.py films/片名/02_storyboard/sketch.json [-o films/片名/02_storyboard/sketches]

sketch.json 格式（坐标、尺寸都是画面百分比，左上角为 0,0）：
{
  "shots": [
    {
      "id": "S01",
      "title": "清晨巷口",
      "note": "全景，低机位，慢推",
      "bg": ["#1d3557", "#457b9d"],                 // 一个颜色或上→下渐变的两个颜色
      "bands": [{"y": [72, 100], "color": "#2b2d42", "label": "地面"}],
      "items": [
        {"label": "女孩", "box": [58, 30, 9, 52], "color": "#e63946", "shape": "ellipse"},
        {"label": "信封", "box": [20, 44, 4, 4], "color": "#ffd166"}
      ],
      "arrows": [{"from": [22, 46], "to": [55, 40], "label": "信飞过去"}]
    }
  ]
}
草图只表达构图、明暗和配色，不追求像。人和主要道具的颜色要和色表一致。
脚本会按 CIE L* 比较每个物件和它身后背景的明暗差，太接近就提示（转黑白后会分不开）。
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageOps

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import cjk_font, die, film_ratio, frame_size, parse_ratio, rel, versioned  # noqa: E402


def hex_rgb(s: str) -> tuple[int, int, int]:
    s = s.lstrip("#")
    if len(s) != 6:
        die(f"颜色要写成 #RRGGBB：{s}")
    return tuple(int(s[i:i + 2], 16) for i in (0, 2, 4))


def lstar(rgb) -> float:
    def lin(c):
        c /= 255
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = (lin(float(c)) for c in rgb)
    y = 0.2126 * r + 0.7152 * g + 0.0722 * b
    return 116 * (y ** (1 / 3) if y > 0.008856 else 7.787 * y + 16 / 116) - 16


def pct(v, full):
    return v / 100 * full


def draw_shot(shot: dict, size=(1920, 1080)) -> tuple[Image.Image, list[str]]:
    W, H = size
    im = Image.new("RGB", (W, H))
    d = ImageDraw.Draw(im)
    bg = shot.get("bg", "#808080")
    if isinstance(bg, str):
        bg = [bg, bg]
    c0, c1 = hex_rgb(bg[0]), hex_rgb(bg[-1])
    for y in range(H):
        t = y / (H - 1)
        d.line([(0, y), (W, y)], fill=tuple(round(c0[i] + (c1[i] - c0[i]) * t) for i in range(3)))
    font = cjk_font(34)
    small = cjk_font(28)
    for band in shot.get("bands", []):
        y0, y1 = band["y"]
        d.rectangle((0, pct(y0, H), W, pct(y1, H)), fill=hex_rgb(band["color"]))
        if band.get("label"):
            d.text((20, pct(y0, H) + 10), band["label"], fill=(255, 255, 255), font=small,
                   stroke_width=2, stroke_fill=(0, 0, 0))
    warnings = []
    for it in shot.get("items", []):
        x, y, w, h = it["box"]
        box = (pct(x, W), pct(y, H), pct(x + w, W), pct(y + h, H))
        col = hex_rgb(it["color"])
        # 物件身后的背景颜色（取框中心在没画物件之前的像素）
        cx, cy = int((box[0] + box[2]) / 2), int((box[1] + box[3]) / 2)
        behind = im.getpixel((min(max(cx, 0), W - 1), min(max(cy, 0), H - 1)))
        dl = abs(lstar(col) - lstar(behind))
        if dl < 20:
            warnings.append(f"{shot.get('id')} 「{it.get('label', '?')}」和背景明暗差只有 L*{dl:.0f}（建议 ≥20）")
        if it.get("shape") == "ellipse":
            d.ellipse(box, fill=col, outline=(0, 0, 0), width=3)
        else:
            d.rectangle(box, fill=col, outline=(0, 0, 0), width=3)
        if it.get("label"):
            d.text((box[0], box[1] - 40), it["label"], fill=(255, 255, 255), font=font,
                   stroke_width=3, stroke_fill=(0, 0, 0))
    for ar in shot.get("arrows", []):
        (x0, y0), (x1, y1) = ar["from"], ar["to"]
        p0, p1 = (pct(x0, W), pct(y0, H)), (pct(x1, W), pct(y1, H))
        d.line([p0, p1], fill=(255, 255, 255), width=6)
        ang = math.atan2(p1[1] - p0[1], p1[0] - p0[0])
        for s in (2.6, -2.6):
            d.line([p1, (p1[0] + 30 * math.cos(ang + s), p1[1] + 30 * math.sin(ang + s))], fill=(255, 255, 255), width=6)
        if ar.get("label"):
            d.text(((p0[0] + p1[0]) / 2, (p0[1] + p1[1]) / 2 + 12), ar["label"], fill=(255, 255, 255),
                   font=small, stroke_width=2, stroke_fill=(0, 0, 0))
    # 构图线：竖线 38% / 62%（实线），横线 38% / 62%（虚线）
    for fx in (0.38, 0.62):
        d.line([(W * fx, 0), (W * fx, H)], fill=(0, 255, 255), width=3)
        d.text((W * fx + 8, 8), f"{int(fx * 100)}%", fill=(0, 255, 255), font=small)
    for fy in (0.38, 0.62):
        for x in range(0, W, 40):
            d.line([(x, H * fy), (x + 20, H * fy)], fill=(0, 200, 200), width=2)
    head = f"{shot.get('id', '')}  {shot.get('title', '')}"
    d.rectangle((0, H - 70, W, H), fill=(0, 0, 0))
    caption = f"{head}　|　{shot.get('note', '')}"
    width = d.textbbox((0, 0), caption, font=font)[2]
    if width > W - 40:
        font = cjk_font(max(1, int(34 * (W - 40) / width)))
    d.text((20, H - 60), caption, fill=(255, 255, 255), font=font)
    return im, warnings


def contact(images: list[tuple[str, Image.Image]], cols=3, tw=640) -> Image.Image:
    im = images[0][1]
    th = max(1, round(im.height * tw / im.width))
    rows = (len(images) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * (tw + 10) + 10, rows * (th + 10) + 10), "white")
    for i, (_, im) in enumerate(images):
        sheet.paste(im.resize((tw, th), Image.LANCZOS), (10 + (i % cols) * (tw + 10), 10 + (i // cols) * (th + 10)))
    return sheet


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("spec")
    ap.add_argument("-o", "--out", help="默认放在 spec 同目录的 sketches/")
    ap.add_argument("--cols", type=int, default=3)
    ap.add_argument("--ratio", help="默认沿用影片画幅，片外取 sketch.json 的 ratio 或 16:9")
    a = ap.parse_args()
    spec_path = Path(a.spec)
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    shots = spec.get("shots") or die("sketch.json 里没有 shots")
    if a.cols < 1:
        die("--cols 必须为正整数", 2)
    ratio = a.ratio or film_ratio(spec_path) or spec.get("ratio") or "16:9"
    size = frame_size(parse_ratio(ratio), "1080p")
    out = Path(a.out) if a.out else spec_path.parent / "sketches"
    out.mkdir(parents=True, exist_ok=True)
    rendered, warns = [], []
    for s in shots:
        im, w = draw_shot(s, size)
        warns += w
        p = versioned(out / f"{s.get('id', 'shot')}.png")
        im.save(p)
        rendered.append((s.get("id", ""), im))
    sheet = contact(rendered, a.cols)
    p1 = versioned(out / "总表.png")
    sheet.save(p1)
    p2 = versioned(out / "总表_黑白.png")
    ImageOps.grayscale(sheet).save(p2)
    print(f"✓ {len(rendered)} 张草图 → {rel(out)}/")
    print(f"✓ 总表 {rel(p1)}")
    print(f"✓ 黑白总表 {rel(p2)}（人和背景要分得开）")
    if warns:
        print("! 明暗对比偏弱：")
        for w in warns:
            print("  - " + w)


if __name__ == "__main__":
    main()
