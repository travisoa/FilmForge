#!/usr/bin/env python3
"""图片检查与处理（首尾帧、设定图）。所有输出都存新文件，不覆盖原图。

  frames.py check  <图...> [--ratio 16:9]                   尺寸、比例、两张是否同尺寸，默认核对影片画幅
  frames.py fit    <图> -o 输出.png [--ratio 16:9] [--size 1280x720] [--anchor center|top|bottom|50%,40%]
                                                             裁成目标比例并缩放（提交 Seedance 前用）
  frames.py pushin <首帧> -o 尾帧.png --scale 1.15 [--center 50%,45%]
                                                             推近镜头：从首帧裁一块放大当尾帧
  frames.py paste  <原图> <改过的图> -o 输出.png --box x,y,w,h [--auto 24] [--mask m.png] [--feather 12]
                                                             只把改过的那一块贴回原图（Codex 改局部会重画整张）
                                                             先自动找整体错位并对齐；--auto 只贴框里真正改过的像素
  frames.py clean  <图> -o 输出.png --box x,y,w,h            擦掉框里的东西，按行用左右两侧像素插值补（天空、平涂墙）
  frames.py key    <图> -o 素材.png [--color #FF00FF]        从纯色底上抠出带透明的素材
  frames.py overlay <底图> <素材.png> -o 输出.png --at 70%,10% [--width 10%] [--rotate -8]
                                                             把素材缩放旋转后贴到底图上
  frames.py diff   <首帧> <尾帧> -o 对比.png                 叠图对比：A | B | 半透明叠加 | 差异热图，并按九宫格报差异
  frames.py gray   <图...> -o 输出目录或文件                 转黑白，报明暗对比
  frames.py phone  <图> -o 输出.png [--width 390]            缩到手机大小看远处的人看不看得清
  frames.py tiles  <图> -o 输出目录 [--grid 3x2] [--zoom 2]  切块放大，逐块看有没有多余的东西
  frames.py sheet  <图...> -o 总表.png [--cols 4]            拼成带标签的总表
"""
from __future__ import annotations

import argparse
import math
import re
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageOps

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import cjk_font, die, film_ratio, frame_size, parse_ratio, parse_size, rel, versioned  # noqa: E402


def load(p) -> Image.Image:
    im = Image.open(p)
    im = ImageOps.exif_transpose(im)
    return im.convert("RGB")


def save(im: Image.Image, out, quiet=False) -> Path:
    out = versioned(Path(out))
    out.parent.mkdir(parents=True, exist_ok=True)
    im.save(out)
    if not quiet:
        print(f"✓ {rel(out)}  {im.size[0]}×{im.size[1]}")
    return out


def parse_xy(s: str, w: int, h: int) -> tuple[float, float]:
    """'50%,40%' 或 '640,360' → 像素坐标。"""
    if s in ("center", "top", "bottom"):
        return {"center": (w / 2, h / 2), "top": (w / 2, 0), "bottom": (w / 2, h)}[s]
    xs, ys = s.split(",")

    def one(v, full):
        v = v.strip()
        return float(v[:-1]) / 100 * full if v.endswith("%") else float(v)
    return one(xs, w), one(ys, h)


def parse_box(s: str, w: int, h: int) -> tuple[int, int, int, int]:
    parts = [p.strip() for p in s.split(",")]
    if len(parts) != 4:
        die("--box 写成 x,y,w,h（像素或百分比）")
    full = [w, h, w, h]
    try:
        x, y, bw, bh = (round(float(p[:-1]) / 100 * f if p.endswith("%") else float(p))
                        for p, f in zip(parts, full))
    except (ValueError, OverflowError):
        die("--box 的坐标和尺寸须为有限数字或百分比", 2)
    x0, y0 = max(0, x), max(0, y)
    x1, y1 = min(w, x + bw), min(h, y + bh)
    if x1 <= x0 or y1 <= y0:
        die("--box 宽高须为正数，且至少覆盖画面内一个像素", 2)
    return x0, y0, x1 - x0, y1 - y0


def crop_to_ratio(im: Image.Image, ratio: float, anchor: str) -> Image.Image:
    w, h = im.size
    if abs(w / h - ratio) < 1e-3:
        return im
    if w / h > ratio:      # 太宽，裁左右
        nw, nh = max(1, round(h * ratio)), h
    else:                  # 太高，裁上下
        nw, nh = w, max(1, round(w / ratio))
    cx, cy = parse_xy(anchor, w, h)
    x0 = int(round(min(max(cx - nw / 2, 0), w - nw)))
    y0 = int(round(min(max(cy - nh / 2, 0), h - nh)))
    return im.crop((x0, y0, x0 + nw, y0 + nh))


# ---------- 子命令 ----------

def cmd_check(a):
    sizes = []
    for p in a.images:
        with Image.open(p) as im:
            w, h = im.size
            mode = im.mode
        sizes.append((w, h))
        r = w / h
        target = a.ratio or film_ratio(p)
        flag = f"　← 不是 {target}" if target and abs(r - parse_ratio(target)) > 0.01 else ""
        print(f"{rel(p)}  {w}×{h}  比例 {r:.4f}  {mode}{flag}")
    if len(sizes) == 2:
        print("两张尺寸一致 ✓" if sizes[0] == sizes[1] else f"✗ 两张尺寸不一致：{sizes[0]} vs {sizes[1]}")


def cmd_fit(a):
    target = a.ratio or film_ratio(a.out) or film_ratio(a.image)
    size = parse_size(a.size) if a.size else None
    ratio = parse_ratio(target) if target else (size[0] / size[1] if size else 16 / 9)
    if a.size is None:  # 显式 --size '' 仍表示只裁剪
        size = frame_size(ratio, "720p")
    if size and abs(size[0] / size[1] - ratio) > 0.01:
        die(f"--size {a.size} 和画幅 {target} 对不上", 2)
    im = crop_to_ratio(load(a.image), ratio, a.anchor)
    if size:
        im = im.resize(size, Image.LANCZOS)
    save(im, a.out)


def cmd_pushin(a):
    im = load(a.image)
    w, h = im.size
    if a.scale <= 1:
        die("--scale 要大于 1（1.15 表示放大 15%）")
    cw, ch = w / a.scale, h / a.scale
    cx, cy = parse_xy(a.center, w, h)
    x0 = min(max(cx - cw / 2, 0), w - cw)
    y0 = min(max(cy - ch / 2, 0), h - ch)
    out = im.resize((w, h), Image.LANCZOS, box=(x0, y0, x0 + cw, y0 + ch))
    save(out, a.out)
    print(f"  裁取区域：x={x0:.0f} y={y0:.0f} w={cw:.0f} h={ch:.0f}（原图 {w}×{h}）")


def estimate_shift(base: Image.Image, edit: Image.Image, exclude=None, radius=12) -> tuple[int, int, float, float]:
    """在半分辨率灰度图上找让两张图最贴合的整体平移（dx, dy）。exclude 区域（改动的地方）不参与比较。
    返回 (dx, dy, 平移后平均差, 不平移平均差)，差值是 0–255 灰度。"""
    def search(s, cands):
        A = np.asarray(base.convert("L").reduce(s) if s > 1 else base.convert("L"), dtype=np.float32)
        B = np.asarray(edit.convert("L").reduce(s) if s > 1 else edit.convert("L"), dtype=np.float32)
        valid = np.ones_like(A, dtype=bool)
        if exclude:
            x, y, w, h = exclude
            valid[max(y // s, 0):max(0, (y + h + s - 1) // s),
                  max(x // s, 0):max(0, (x + w + s - 1) // s)] = False
        H, W = A.shape
        if not valid.any():
            return (0, 0), 0.0, 0.0
        err0 = float(np.abs(A - B)[valid].mean())
        if err0 == 0 or np.ptp(A[valid]) == 0 or np.ptp(B[valid]) == 0:
            return (0, 0), err0, err0
        res = {(0, 0): err0}
        for dx, dy in cands:
            if abs(dx) >= W or abs(dy) >= H or (dx, dy) == (0, 0):
                continue
            # edit 平移 (dx,dy) 后和 base 比较：base[y,x] 对 edit[y-dy, x-dx]
            ya, yb = max(dy, 0), H + min(dy, 0)
            xa, xb = max(dx, 0), W + min(dx, 0)
            v = valid[ya:yb, xa:xb]
            if not v.any():
                continue
            res[(dx, dy)] = float(np.abs(A[ya:yb, xa:xb] - B[ya - dy:yb - dy, xa - dx:xb - dx])[v].mean())
        # 重复纹理或平涂背景可能让多个位移同分，不能用枚举顺序猜位置。
        best = min(res.values())
        winners = [offset for offset, err in res.items() if err == best]
        if len(winners) != 1 or best >= err0:
            return (0, 0), err0, err0
        return winners[0], best, err0

    r = max(0, radius // 2)
    (cx, cy), _, _ = search(2, ((dx, dy) for dy in range(-r, r + 1) for dx in range(-r, r + 1)))
    (dx, dy), err, err0 = search(1, ((x, y) for y in range(2 * cy - 2, 2 * cy + 3)
                                     for x in range(2 * cx - 2, 2 * cx + 3)
                                     if max(abs(x), abs(y)) <= radius))
    return dx, dy, err, err0


def shift_image(im: Image.Image, dx: int, dy: int) -> Image.Image:
    """整体平移，露出的边用原图边缘像素补。"""
    arr = np.asarray(im)
    out = np.roll(arr, (dy, dx), axis=(0, 1))
    if dy > 0: out[:dy] = out[dy]
    if dy < 0: out[dy:] = out[dy - 1]
    if dx > 0: out[:, :dx] = out[:, dx:dx + 1]
    if dx < 0: out[:, dx:] = out[:, dx - 1:dx]
    return Image.fromarray(out)


def _box_blur(arr: np.ndarray, r: int) -> np.ndarray:
    """沿前两维做 (2r+1) 宽的均值模糊（用累加和，速度和半径无关）。"""
    out = arr.astype(np.float64)
    for ax in (0, 1):
        n = out.shape[ax]
        c = np.cumsum(np.pad(out, [(r + 1, r) if i == ax else (0, 0) for i in range(out.ndim)], mode="edge"), axis=ax)
        hi = np.take(c, np.arange(2 * r + 1, 2 * r + 1 + n), axis=ax)
        lo = np.take(c, np.arange(0, n), axis=ax)
        out = (hi - lo) / (2 * r + 1)
    return out


def match_color_near(base: Image.Image, edit: Image.Image, mask: Image.Image, ring=40, radius=30) -> Image.Image:
    """Codex 重画后整体偏色（常见：偏亮偏暖几个色阶，各处不一样）。
    在贴回区域周围一圈、两张图本来就差不多的像素上，估一张平滑的偏色图，从改过的图里减掉，贴回处就不会出现亮边。"""
    s = 4
    B = np.asarray(base.reduce(s), dtype=np.float32)
    E = np.asarray(edit.reduce(s), dtype=np.float32)
    m = np.asarray(mask.reduce(s), dtype=np.float32) / 255
    near = _box_blur((m > 0.02).astype(np.float32), max(1, ring // s)) > 0
    diff = E - B
    sim = (near & (np.abs(diff).max(axis=2) < 30)).astype(np.float32)
    r = max(1, radius // s)
    num = _box_blur(_box_blur(diff * sim[..., None], r), r)
    den = _box_blur(_box_blur(sim, r), r)[..., None]
    field = np.where(den > 0.02, num / np.maximum(den, 1e-6), 0)
    up = np.stack([np.asarray(Image.fromarray(field[..., c].astype(np.float32), mode="F").resize(base.size, Image.BILINEAR))
                   for c in range(3)], axis=2)
    used = sim.sum()
    mean = (diff * sim[..., None]).reshape(-1, 3).sum(0) / max(used, 1)
    print(f"  偏色校正：参照像素 {int(used) * s * s}，平均偏差 R{mean[0]:+.1f} G{mean[1]:+.1f} B{mean[2]:+.1f}，已从改过的图里减掉")
    out = np.asarray(edit, dtype=np.float32) - up
    return Image.fromarray(np.clip(out + 0.5, 0, 255).astype(np.uint8))


def cmd_paste(a):
    base = load(a.original)
    edit = load(a.edited)
    if edit.size != base.size:
        print(f"  改过的图 {edit.size} 和原图 {base.size} 尺寸不同，先缩放对齐")
        edit = edit.resize(base.size, Image.LANCZOS)
    W, H = base.size
    box = parse_box(a.box, W, H) if a.box else None
    if not box and not a.mask:
        die("要给 --box 或 --mask（或两者都给）")

    # 1. 整体错位检查：Codex 重画后常常整体偏几个像素，不对齐就贴会出现双边
    dx, dy, err, err0 = estimate_shift(base, edit, exclude=box, radius=a.align_radius)
    if box and box[0] <= 0 and box[1] <= 0 and box[0] + box[2] >= W and box[1] + box[3] >= H:
        print("  选框覆盖全图，框外没有可供对齐的像素，保持原位")
    else:
        print(f"  整体错位：dx={dx} dy={dy}（不平移时平均差 {err0:.1f}，平移后 {err:.1f}）")
    if (dx or dy) and not a.no_align:
        edit = shift_image(edit, dx, dy)
        print(f"  已把改过的图平移 ({dx},{dy}) 再贴")
    elif dx or dy:
        print("  ⚠ 有错位但用了 --no-align，贴回处可能出现双边")
    if err > 12:
        print(f"  ⚠ 对齐后整体平均差仍有 {err:.1f}，Codex 可能改了构图或比例，先用 diff 看清楚再决定")

    # 2. 蒙版：矩形 / 外部蒙版 / 自动按改动轮廓
    if a.mask:
        mask = Image.open(a.mask).convert("L").resize(base.size, Image.LANCZOS)
        if box:
            rect = Image.new("L", base.size, 0)
            x, y, w, h = box
            rect.paste(255, (x, y, x + w, y + h))
            mask = Image.fromarray(np.minimum(np.asarray(mask), np.asarray(rect)))
    elif a.auto is not None:
        d = np.abs(np.asarray(base, dtype=np.int16) - np.asarray(edit, dtype=np.int16)).max(axis=2).astype(np.uint8)
        d = np.asarray(Image.fromarray(d).filter(ImageFilter.GaussianBlur(1.5)))
        m = np.zeros((H, W), np.uint8)
        x, y, w, h = box
        sub = d[y:y + h, x:x + w] > a.auto
        m[y:y + h, x:x + w] = np.where(sub, 255, 0)
        mk = Image.fromarray(m)
        k = 2 * max(1, a.close // 2) + 1
        mk = mk.filter(ImageFilter.MaxFilter(k)).filter(ImageFilter.MinFilter(k))   # 闭运算：补洞、连成片
        g = 2 * max(0, a.grow) + 1
        if g > 1:
            mk = mk.filter(ImageFilter.MaxFilter(g))
        mask = mk
        frac = (np.asarray(mask) > 127)[y:y + h, x:x + w].mean()
        print(f"  自动蒙版：框内 {frac:.0%} 的像素有改动（阈值 {a.auto}）")
    else:
        mask = Image.new("L", base.size, 0)
        x, y, w, h = box
        mask.paste(255, (x, y, x + w, y + h))
    if a.feather > 0:
        mask = mask.filter(ImageFilter.GaussianBlur(a.feather))
    if a.match_color:
        edit = match_color_near(base, edit, mask)
    out = Image.composite(edit, base, mask)
    p = save(out, a.out)
    mp = versioned(p.with_name(p.stem + "_mask.png"))
    mask.save(mp)
    print(f"  蒙版存为 {rel(mp)}（白色 = 用改过的图）")


def cmd_clean(a):
    """把框里的东西擦掉：每一行用框左右两侧的像素线性插值补上。适合竖直渐变的天空、平涂的墙和窗台。"""
    im = load(a.image)
    arr = np.asarray(im, dtype=np.float32).copy()
    H, W = arr.shape[:2]
    x0, y0, w, h = parse_box(a.box, W, H)
    x1, y1 = x0 + w, y0 + h
    n = a.sample
    if n < 1:
        die("--sample 必须为正整数", 2)
    if w == W:
        die("--box 横跨整行，两侧都没有可用于修补的像素，请缩小选框", 2)
    if (a.side == "left" and x0 == 0) or (a.side == "right" and x1 == W):
        die("指定侧没有可用于修补的像素，请调整选框或使用 --side both", 2)
    t = np.linspace(0, 1, w, dtype=np.float32)[:, None]
    for yy in range(y0, y1):
        left = arr[yy, max(x0 - n, 0):x0].mean(axis=0) if x0 > 0 else None
        right = arr[yy, x1:min(x1 + n, W)].mean(axis=0) if x1 < W else None
        if a.side == "left" or right is None:
            right = left
        if a.side == "right" or left is None:
            left = right
        arr[yy, x0:x1] = left * (1 - t) + right * t
    out = Image.fromarray(np.clip(arr + 0.5, 0, 255).astype(np.uint8))
    if a.feather > 0:   # 边缘羽化，避免出现硬边
        mask = Image.new("L", im.size, 0)
        ImageDraw.Draw(mask).rectangle((x0, y0, x1 - 1, y1 - 1), fill=255)
        mask = mask.filter(ImageFilter.GaussianBlur(a.feather))
        out = Image.composite(out, im, mask)
    save(out, a.out)


def cmd_key(a):
    """从纯色底上抠出素材，存成带透明通道的 PNG（裁到素材边界）。底色默认品红 #FF00FF。"""
    if not math.isfinite(a.tol) or a.tol <= 0 or a.shrink < 0:
        die("--tol 须为正的有限数，--shrink 不能为负数", 2)
    for color in (a.color, a.match):
        if color is not None and not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
            die("--color 和 --match 请写成 #RRGGBB", 2)
    im = load(a.image)
    arr = np.asarray(im, dtype=np.float32)
    key = np.array([int(a.color[i:i + 2], 16) for i in (1, 3, 5)], np.float32)
    dist = np.sqrt(((arr - key) ** 2).sum(axis=2))
    lo, hi = a.tol, a.tol * 2.5
    alpha = np.clip((dist - lo) / (hi - lo), 0, 1)
    # 去掉边缘的底色溢出：c = (pix - (1-α)·key) / α
    with np.errstate(divide="ignore", invalid="ignore"):
        rgb = (arr - (1 - alpha[..., None]) * key) / np.maximum(alpha[..., None], 1e-3)
    rgb = np.clip(rgb, 0, 255)
    if a.edge:
        # 有描边的素材：半透明的那一圈直接用描边色（取紧贴边界、完全不透明的像素的中位色），不会发紫也不会丢描边
        solid = alpha > 0.98
        near = np.asarray(Image.fromarray((~solid * 255).astype(np.uint8)).filter(ImageFilter.MaxFilter(7))) > 0
        ring = solid & near
        semi = (alpha > 0) & ~solid
        if ring.any():
            edge_col = np.median(rgb[ring], axis=0)
            rgb[semi] = edge_col
            print(f"  描边色 #{''.join(f'{int(v):02X}' for v in edge_col)}，用在 {int(semi.sum())} 个边缘像素上")
        elif semi.any():
            print("  没有不透明描边可供取色，跳过 --edge，保留去底色后的边缘")
    if a.shrink > 0:
        # 边缘再往里收几个像素，丢掉混了底色的那一圈，再轻微羽化
        m = Image.fromarray(((alpha > 0.5) * 255).astype(np.uint8))
        m = m.filter(ImageFilter.MinFilter(2 * a.shrink + 1)).filter(ImageFilter.GaussianBlur(0.8))
        alpha = np.asarray(m, dtype=np.float32) / 255
    if a.match:
        # 把素材主体的中位色调到指定颜色（按通道等比缩放）
        tgt = np.array([int(a.match[i:i + 2], 16) for i in (1, 3, 5)], np.float32)
        solid = alpha > 0.98
        if not solid.any():
            die("没有不透明主体可供 --match 取色，请调整 --tol、--shrink 或去掉 --match", 2)
        med = np.median(rgb[solid], axis=0)
        rgb = np.clip(rgb * (tgt / np.maximum(med, 1)), 0, 255)
        print(f"  主体中位色 #{''.join(f'{int(v):02X}' for v in med)} → {a.match.upper()}")
    rgba = np.dstack([rgb, alpha * 255]).round().astype(np.uint8)
    img = Image.fromarray(rgba)
    bbox = img.getchannel("A").point(lambda v: 255 if v > 8 else 0).getbbox()
    if not bbox:
        die("抠完什么都不剩：底色或 --tol 不对")
    pad = 4
    bbox = (max(bbox[0] - pad, 0), max(bbox[1] - pad, 0), min(bbox[2] + pad, im.width), min(bbox[3] + pad, im.height))
    outp = versioned(Path(a.out))
    outp.parent.mkdir(parents=True, exist_ok=True)
    img.crop(bbox).save(outp)
    print(f"✓ {rel(outp)}  {bbox[2] - bbox[0]}×{bbox[3] - bbox[1]}（原图里的位置 x={bbox[0]} y={bbox[1]}）")


def cmd_overlay(a):
    """把带透明的素材（比如信封）缩放、旋转后贴到底图上。--at 是素材中心的位置。"""
    base = load(a.image).convert("RGBA")
    asset = Image.open(a.asset).convert("RGBA")
    W, H = base.size
    if a.width:
        tw = parse_xy(f"{a.width},0", W, H)[0]
        sc = tw / asset.width
    else:
        sc = a.scale
    if abs(sc - 1) > 1e-6:
        asset = asset.resize((max(1, round(asset.width * sc)), max(1, round(asset.height * sc))), Image.LANCZOS)
    if a.rotate:
        asset = asset.rotate(a.rotate, resample=Image.BICUBIC, expand=True)
    cx, cy = parse_xy(a.at, W, H)
    x0, y0 = round(cx - asset.width / 2), round(cy - asset.height / 2)
    layer = Image.new("RGBA", base.size, (0, 0, 0, 0))
    layer.paste(asset, (x0, y0), asset)
    out = Image.alpha_composite(base, layer).convert("RGB")
    save(out, a.out)
    print(f"  素材 {asset.width}×{asset.height}，左上角 ({x0},{y0})，占画宽 {asset.width / W:.1%}")


def grid_report(diff: np.ndarray, n=3) -> list[str]:
    h, w = diff.shape
    rows = []
    names = [["左上", "上", "右上"], ["左", "中", "右"], ["左下", "下", "右下"]]
    for i in range(n):
        cells = []
        for j in range(n):
            blk = diff[i * h // n:(i + 1) * h // n, j * w // n:(j + 1) * w // n]
            cells.append(f"{names[i][j]} {blk.mean():5.1f}")
        rows.append("　".join(cells))
    return rows


def cmd_diff(a):
    A, B = load(a.a), load(a.b)
    if A.size != B.size:
        print(f"! 尺寸不同 {A.size} vs {B.size}，按 A 的尺寸缩放 B 再比")
        B = B.resize(A.size, Image.LANCZOS)
    an = np.asarray(A, dtype=np.float32)
    bn = np.asarray(B, dtype=np.float32)
    d = np.abs(an - bn).mean(axis=2)
    heat = np.clip(d * 4, 0, 255).astype(np.uint8)
    heat_im = ImageOps.colorize(Image.fromarray(heat), black="black", white="red", mid="yellow")
    blend = Image.blend(A, B, 0.5)
    w, h = A.size
    tw = 960
    th = round(h * tw / w)
    font = cjk_font(28)
    panel = Image.new("RGB", (tw * 2, (th + 44) * 2), "white")
    for k, (im, label) in enumerate([(A, "首帧 A"), (B, "尾帧 B"), (blend, "50% 叠加：不该变的地方应该清晰无重影"),
                                     (heat_im, "差异热图（越红差越多）")]):
        cx, cy = (k % 2) * tw, (k // 2) * (th + 44)
        panel.paste(im.resize((tw, th), Image.LANCZOS), (cx, cy + 44))
        ImageDraw.Draw(panel).text((cx + 10, cy + 6), label, fill="black", font=font)
    save(panel, a.out)
    # 平均颜色差（看墙、背景有没有整体变色）
    mean_shift = (bn.mean(axis=(0, 1)) - an.mean(axis=(0, 1)))
    print(f"  整体平均差异 {d.mean():.1f}（0–255）；平均颜色变化 R{mean_shift[0]:+.1f} G{mean_shift[1]:+.1f} B{mean_shift[2]:+.1f}")
    print("  九宫格平均差异（人物动作区域高是正常的，背景区域高要查）：")
    for row in grid_report(d):
        print("    " + row)


def cmd_gray(a):
    outs = []
    for p in a.images:
        im = load(p)
        g = ImageOps.grayscale(im)
        arr = np.asarray(g, dtype=np.float32)
        p5, p50, p95 = np.percentile(arr, [5, 50, 95])
        out = Path(a.out)
        if len(a.images) > 1 or out.is_dir() or not out.suffix:
            out.mkdir(parents=True, exist_ok=True)
            out = out / f"{Path(p).stem}_gray.png"
        outs.append(save(g.convert("RGB"), out, quiet=True))
        flag = "　← 明暗范围窄，人和背景可能分不开" if (p95 - p5) < 90 else ""
        print(f"{rel(p)}：亮度 5%={p5:.0f} 中位={p50:.0f} 95%={p95:.0f}，范围 {p95 - p5:.0f}{flag}")
    print("✓ 黑白图：" + ", ".join(rel(o) for o in outs))


def cmd_phone(a):
    im = load(a.image)
    w, h = im.size
    save(im.resize((a.width, round(h * a.width / w)), Image.LANCZOS), a.out)


def cmd_tiles(a):
    im = load(a.image)
    w, h = im.size
    cols, rows = (int(x) for x in a.grid.lower().split("x"))
    outdir = Path(a.out)
    outdir.mkdir(parents=True, exist_ok=True)
    for r in range(rows):
        for c in range(cols):
            box = (c * w // cols, r * h // rows, (c + 1) * w // cols, (r + 1) * h // rows)
            tile = im.crop(box)
            tile = tile.resize((tile.width * a.zoom, tile.height * a.zoom), Image.LANCZOS)
            save(tile, outdir / f"{Path(a.image).stem}_r{r + 1}c{c + 1}.png", quiet=True)
    print(f"✓ {rows * cols} 块已存到 {rel(outdir)}/")


def cmd_sheet(a):
    ims = [load(p) for p in a.images]
    tw = a.width
    font = cjk_font(max(14, tw // 22))
    cells = []
    for p, im in zip(a.images, ims):
        th = round(im.height * tw / im.width)
        cells.append((Path(p).stem if not a.full_names else rel(p), im.resize((tw, th), Image.LANCZOS)))
    cols = a.cols
    rows = (len(cells) + cols - 1) // cols
    lab = font.size + 12
    ch = max(c[1].height for c in cells) + lab
    sheet = Image.new("RGB", (cols * (tw + 8) + 8, rows * (ch + 8) + 8), "white")
    d = ImageDraw.Draw(sheet)
    for i, (name, im) in enumerate(cells):
        x = 8 + (i % cols) * (tw + 8)
        y = 8 + (i // cols) * (ch + 8)
        d.text((x + 2, y + 2), name, fill="black", font=font)
        sheet.paste(im, (x, y + lab))
    save(sheet, a.out)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("check"); p.add_argument("images", nargs="+"); p.set_defaults(func=cmd_check)
    p.add_argument("--ratio", help="核对指定画幅，省略时读取各图片所在影片的画幅")

    p = sub.add_parser("fit"); p.add_argument("image"); p.add_argument("-o", "--out", required=True)
    p.add_argument("--ratio", help="默认沿用影片画幅，片外按指定尺寸或 16:9")
    p.add_argument("--size", help="默认按画幅选择 720p 数值，传空字符串只裁剪")
    p.add_argument("--anchor", default="center"); p.set_defaults(func=cmd_fit)

    p = sub.add_parser("pushin"); p.add_argument("image"); p.add_argument("-o", "--out", required=True)
    p.add_argument("--scale", type=float, required=True); p.add_argument("--center", default="center")
    p.set_defaults(func=cmd_pushin)

    p = sub.add_parser("paste"); p.add_argument("original"); p.add_argument("edited")
    p.add_argument("-o", "--out", required=True); p.add_argument("--box")
    p.add_argument("--feather", type=int, default=12)
    p.add_argument("--mask", help="外部蒙版图，白色 = 用改过的图")
    p.add_argument("--auto", type=int, help="只贴框里真正改过的像素（沿轮廓走，不切矩形）；值是差异阈值，常用 18–30")
    p.add_argument("--grow", type=int, default=4, help="自动蒙版外扩像素")
    p.add_argument("--close", type=int, default=9, help="自动蒙版补洞的尺寸")
    p.add_argument("--align-radius", type=int, default=12, help="整体错位搜索半径（像素）")
    p.add_argument("--no-align", action="store_true", help="只报错位，不自动平移")
    p.add_argument("--match-color", action="store_true", help="按贴回区域周围的像素校正改过的图的偏色，避免亮边")
    p.set_defaults(func=cmd_paste)

    p = sub.add_parser("clean"); p.add_argument("image"); p.add_argument("-o", "--out", required=True)
    p.add_argument("--box", required=True); p.add_argument("--sample", type=int, default=6)
    p.add_argument("--side", choices=["both", "left", "right"], default="both")
    p.add_argument("--feather", type=int, default=0); p.set_defaults(func=cmd_clean)

    p = sub.add_parser("key"); p.add_argument("image"); p.add_argument("-o", "--out", required=True)
    p.add_argument("--color", default="#FF00FF"); p.add_argument("--tol", type=float, default=60)
    p.add_argument("--shrink", type=int, default=0, help="边缘往里收几个像素，去掉底色溢出的那一圈")
    p.add_argument("--edge", action="store_true", help="素材有深色描边时用：边缘一圈直接填描边色")
    p.add_argument("--match", help="把素材主体颜色调到这个颜色，如 #E8962B")
    p.set_defaults(func=cmd_key)

    p = sub.add_parser("overlay"); p.add_argument("image"); p.add_argument("asset")
    p.add_argument("-o", "--out", required=True); p.add_argument("--at", required=True, help="素材中心，如 70%%,10%%")
    p.add_argument("--scale", type=float, default=1.0); p.add_argument("--width", help="素材宽度，如 10%% 或 160")
    p.add_argument("--rotate", type=float, default=0, help="逆时针旋转角度")
    p.set_defaults(func=cmd_overlay)

    p = sub.add_parser("diff"); p.add_argument("a"); p.add_argument("b")
    p.add_argument("-o", "--out", required=True); p.set_defaults(func=cmd_diff)

    p = sub.add_parser("gray"); p.add_argument("images", nargs="+"); p.add_argument("-o", "--out", required=True)
    p.set_defaults(func=cmd_gray)

    p = sub.add_parser("phone"); p.add_argument("image"); p.add_argument("-o", "--out", required=True)
    p.add_argument("--width", type=int, default=390); p.set_defaults(func=cmd_phone)

    p = sub.add_parser("tiles"); p.add_argument("image"); p.add_argument("-o", "--out", required=True)
    p.add_argument("--grid", default="3x2"); p.add_argument("--zoom", type=int, default=2)
    p.set_defaults(func=cmd_tiles)

    p = sub.add_parser("sheet"); p.add_argument("images", nargs="+"); p.add_argument("-o", "--out", required=True)
    p.add_argument("--cols", type=int, default=4); p.add_argument("--width", type=int, default=480)
    p.add_argument("--full-names", action="store_true"); p.set_defaults(func=cmd_sheet)

    a = ap.parse_args()
    a.func(a)


if __name__ == "__main__":
    main()
