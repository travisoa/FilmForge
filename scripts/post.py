#!/usr/bin/env python3
"""后期：抽帧检查、单镜修复、调色、拼接转场、放大交付、卡点。全部用代码做，中间文件无损。

色彩约定（按原文经验）：视频自带 bt709 色彩标记时按 BT.709 解码，未标记或标 BT.601（如 Seedance / Omni 720p）
按 BT.601 解码；中间文件是 RGB 无损（FFV1 .mkv）；交付文件转 BT.709 并打上 BT.709 标签。

  post.py probe   <视频>
  post.py frames  <视频> -o 目录 [--n 8 | --times 0,1.5,3 | --edl 粗剪.edl.json] [--sheet]
                  抽全分辨率帧给 Claude 看（--edl：每个切点前后各 3 帧）
  post.py ingest  <片段.mp4> -o 05_post/S01.mkv [--start 0.2] [--end 4.8] [--drop-first 1]
                  [--freeze-from 4.6] [--speed 1.1] [--match-color [--ref 首帧.png]] [--push 1.06 --push-center 50%,45%]
                  单镜修复：剪头尾、去掉过锐的第一帧、结尾突跳就定格、变速、按首帧把颜色调回来、补推镜
  post.py grade   <in.mkv> -o out.mkv --sat 1.05 --bright 0.02 [--protect-skin] [--protect "#e63946" …]
                  只调饱和度和亮度，不动色相；肤色和强调色受保护；不加颗粒/柔光/暗角
  post.py assemble <timeline.json> -o 05_post/粗剪.mkv          拼接 + 转场（运动模糊 8–16 份、半帧快门）
  post.py deliver <粗剪.mkv> -o 06_delivery/成片.mp4 [--size 1920x1080] [--clip-audio] [--add 音乐.mp3@0:-6] …
                  [--sr [--sr-model animevideov3] [--sr-gpu T4]]
                  lanczos 放大 + 轻微锐化 + BT.709 + 混音；加 --sr 改用 Colab GPU 做 AI 超分（不再锐化），
                  超分结果存成 粗剪_sr1920x1080.mkv，输入不变时下次直接复用
  post.py bars    --bpm 96 --offset 0.42 [--bars 16] [--beats-per-bar 4]   按小节算卡点时间（拍点只从原曲测）

timeline.json：
{"fps": 24, "size": [1280, 720], "clips": [
  {"file": "S01.mkv"},
  {"file": "S02.mkv", "in": {"type": "dissolve", "frames": 8}},
  {"file": "S03.mkv", "in": {"type": "push-left", "frames": 10, "blur": 12}},
  {"file": "S04.mkv", "in": {"type": "wipe", "frames": 12, "color": "#1d3557", "blur": 12}}
]}
转场类型：cut（默认）、dissolve、push-left、push-right、wipe（色块盖屏，从左往右扫过）。
"""
from __future__ import annotations

import argparse
import json
import math
import subprocess
import sys
import tempfile
from fractions import Fraction
from pathlib import Path

import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import cjk_font, die, frame_size, need, parse_size, rel, versioned  # noqa: E402

MARK_LOSSLESS = "vc-lossless-rgb"
MARK_DELIVERY = "vc-bt709"
AUDIO_RATE = 48000


# ---------- 探测与读写 ----------

def probe(path) -> dict:
    r = subprocess.run([need("ffprobe"), "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
                       capture_output=True, text=True)
    if r.returncode != 0:
        die(f"ffprobe 读不了 {path}：{r.stderr.strip()[:300]}")
    return json.loads(r.stdout)


def vinfo(path) -> dict:
    p = probe(path)
    vs = next((s for s in p["streams"] if s["codec_type"] == "video"), None)
    if not vs:
        die(f"{path} 没有视频流")
    fps = Fraction(vs.get("r_frame_rate", "24/1"))
    tags = {k.lower(): v for k, v in (p.get("format", {}).get("tags") or {}).items()}
    nb = vs.get("nb_frames")
    if not nb or not str(nb).isdigit():
        r = subprocess.run([need("ffprobe"), "-v", "error", "-count_packets", "-select_streams", "v:0",
                            "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", str(path)],
                           capture_output=True, text=True)
        nb = r.stdout.strip().split(",")[0] or "0"
    return {
        "w": int(vs["width"]), "h": int(vs["height"]), "fps": fps, "frames": int(nb),
        "pix_fmt": vs.get("pix_fmt", ""), "codec": vs.get("codec_name"),
        "color_space": vs.get("color_space"), "color_range": vs.get("color_range"),
        "color_transfer": vs.get("color_transfer"), "color_primaries": vs.get("color_primaries"),
        "duration": float(p.get("format", {}).get("duration") or 0),
        "has_audio": any(s["codec_type"] == "audio" for s in p["streams"]),
        "comment": tags.get("comment", ""),
    }


def to_rgb_filter(info: dict, matrix: str = "auto") -> str:
    """把输入转成 rgb24 的滤镜。RGB 无损中间文件不做矩阵转换。"""
    if info["pix_fmt"] in ("bgr0", "rgb24", "gbrp", "bgra", "rgba", "0rgb") or MARK_LOSSLESS in info["comment"]:
        return "format=rgb24"
    if matrix == "auto":
        matrix = "bt709" if (MARK_DELIVERY in info["comment"] or info.get("color_space") == "bt709") else "bt601"
    rng = "pc" if info.get("color_range") == "pc" else "tv"
    return f"scale=in_color_matrix={matrix}:in_range={rng}:flags=accurate_rnd+full_chroma_int,format=rgb24"


def fit_canvas(info: dict, size: tuple[int, int]) -> tuple[int, int, str]:
    """画幅不同时等比缩放后居中补黑边。超分只处理有效画面。"""
    w, h = size
    ratio = info["w"] / info["h"]
    if abs(w / h - ratio) <= 0.01:
        return w, h, ""
    # yuv420p 编码需要偶数尺寸，RGB 拼接允许奇数画布。
    sw = min(w, max(2, 2 * round(h * ratio / 2)))
    sh = min(h, max(2, 2 * round(w / ratio / 2)))
    print(f"  画幅不同，等比缩放到 {sw}×{sh} 后居中补黑边至 {w}×{h}")
    return sw, sh, f",pad={w}:{h}:(ow-iw)/2:(oh-ih)/2"


def read_frames(path, info: dict, matrix="auto", size: tuple[int, int] | None = None, *, fit=False):
    vf = to_rgb_filter(info, matrix)
    w, h = info["w"], info["h"]
    if size and size != (w, h):
        sw, sh, pad = fit_canvas(info, size) if fit else (*size, "")
        vf += f",scale={sw}:{sh}:flags=lanczos{pad}"
        w, h = size
    cmd = [need("ffmpeg"), "-v", "error", "-i", str(path), "-map", "0:v:0", "-vf", vf,
           "-fps_mode", "passthrough", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    err = tempfile.TemporaryFile()
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=err)
    n = w * h * 3
    finished = False
    try:
        while True:
            buf = proc.stdout.read(n)
            if len(buf) < n:
                finished = True
                break
            yield np.frombuffer(buf, np.uint8).reshape(h, w, 3)
    finally:
        # 提前停读时 ffmpeg 会报 Broken pipe，那是正常的；读完了还报错才显示
        if not finished:
            proc.kill()
        proc.stdout.close()
        rc = proc.wait()
        if finished and rc != 0:
            err.seek(0)
            print(f"! ffmpeg 解码 {rel(path)} 出错：{err.read().decode(errors='replace')[:500]}", file=sys.stderr)
        err.close()


class Writer:
    """RGB 无损写出（FFV1 / mkv）。"""

    def __init__(self, path: Path, w: int, h: int, fps: Fraction):
        self.path = path
        self.count = 0
        self.proc = subprocess.Popen(
            [need("ffmpeg"), "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{w}x{h}",
             "-r", str(fps), "-i", "-", "-c:v", "ffv1", "-level", "3", "-g", "1", "-pix_fmt", "bgr0",
             "-metadata", f"comment={MARK_LOSSLESS}", str(path)], stdin=subprocess.PIPE)

    def write(self, frame: np.ndarray):
        self.proc.stdin.write(np.ascontiguousarray(frame, dtype=np.uint8).tobytes())
        self.count += 1

    def close(self):
        self.proc.stdin.close()
        if self.proc.wait() != 0:
            die(f"写 {self.path} 失败")


def out_path(p) -> Path:
    o = versioned(Path(p))
    o.parent.mkdir(parents=True, exist_ok=True)
    return o


# ---------- probe / frames ----------

def cmd_probe(a):
    i = vinfo(a.video)
    print(f"{rel(a.video)}")
    print(f"  {i['w']}×{i['h']}  {float(i['fps']):.3f} fps  {i['frames']} 帧  {i['duration']:.3f} s  {i['codec']} {i['pix_fmt']}")
    print(f"  色彩标签：matrix={i['color_space']} range={i['color_range']} trc={i['color_transfer']} primaries={i['color_primaries']}")
    print(f"  音频：{'有' if i['has_audio'] else '无'}　备注：{i['comment'] or '-'}")


def extract(video, frames_idx: list[int], outdir: Path, matrix: str, prefix: str) -> list[Path]:
    info = vinfo(video)
    want = sorted(set(f for f in frames_idx if 0 <= f < max(info["frames"], 1)))
    if not want:
        die("没有可抽的帧")
    outdir.mkdir(parents=True, exist_ok=True)
    fps = float(info["fps"])
    saved = []
    wi = 0
    for n, fr in enumerate(read_frames(video, info, matrix)):
        if wi >= len(want):
            break
        if n == want[wi]:
            p = versioned(outdir / f"{prefix}_f{n:05d}_{n / fps:07.3f}s.png")
            Image.fromarray(fr).save(p)
            saved.append(p)
            wi += 1
    return saved


def sheet(paths: list[Path], out: Path, cols=4, tw=480):
    ims = [Image.open(p).convert("RGB") for p in paths]
    th = round(ims[0].height * tw / ims[0].width)
    font = cjk_font(18)
    lab = 28
    rows = (len(ims) + cols - 1) // cols
    sh = Image.new("RGB", (cols * (tw + 6) + 6, rows * (th + lab + 6) + 6), "white")
    from PIL import ImageDraw
    d = ImageDraw.Draw(sh)
    for k, (p, im) in enumerate(zip(paths, ims)):
        x, y = 6 + (k % cols) * (tw + 6), 6 + (k // cols) * (th + lab + 6)
        d.text((x + 2, y + 4), p.stem, fill="black", font=font)
        sh.paste(im.resize((tw, th), Image.LANCZOS), (x, y + lab))
    out = versioned(out)
    sh.save(out)
    return out


def cmd_frames(a):
    info = vinfo(a.video)
    n = info["frames"]
    fps = float(info["fps"])
    outdir = Path(a.out)
    prefix = Path(a.video).stem
    if a.edl:
        edl = json.loads(Path(a.edl).read_text(encoding="utf-8"))
        idx = []
        for c in edl["cuts"]:
            f = c["frame"]
            idx += list(range(f - 3, f + 3))
    elif a.times:
        idx = [round(float(t) * fps) for t in a.times.split(",")]
    else:
        k = a.n
        idx = [round(i * (n - 1) / max(k - 1, 1)) for i in range(k)]
    saved = extract(a.video, idx, outdir, a.matrix, prefix)
    print(f"✓ 抽了 {len(saved)} 帧 → {rel(outdir)}/（{info['w']}×{info['h']}，共 {n} 帧）")
    if a.sheet:
        print(f"✓ 总表 {rel(sheet(saved, outdir / f'{prefix}_总表.png'))}")
    print("  注意：静帧看不出动态手感，也听不到声音，这两样要用户亲自看、听。")


# ---------- ingest ----------

def extract_audio(clip, wav: Path, fps: Fraction, start: int, hold: int, frames: int):
    """按帧换算采样点。片头停留补静音，尾帧定格期间继续播放原声，短音轨补齐。"""
    # MKV 时间戳常为毫秒精度，直接用 -ss 跳到 1/24 秒会错开 16 个采样点。
    first = round(start * AUDIO_RATE / fps)
    total = round(frames * AUDIO_RATE / fps)
    delay = round(hold * AUDIO_RATE / fps)
    af = (f"aresample={AUDIO_RATE}:first_pts=0,aformat=channel_layouts=stereo,"
          f"atrim=start_sample={first}:end_sample={first + total - delay},asetpts=N/SR/TB,"
          f"adelay={delay}S:all=1,apad=whole_len={total}")
    subprocess.run([need("ffmpeg"), "-v", "error", "-n", "-i", str(clip),
                    "-vn", "-af", af, "-c:a", "pcm_s16le", str(wav)], check=True)


def cmd_ingest(a):
    info = vinfo(a.clip)
    fps = info["fps"]
    f = float(fps)
    n = info["frames"]
    start, end = a.start or 0.0, a.end if a.end is not None else 1e9
    kept = [i for i in range(n) if i >= a.drop_first and start - 1e-6 <= i / f < end - 1e-6]
    if not kept:
        die("剪完一帧都不剩了")
    if a.freeze_from is not None:
        fi = next((i for i in kept if i / f >= a.freeze_from - 1e-6), kept[-1])
        kept = [min(i, fi) for i in kept]
    if a.speed and abs(a.speed - 1) > 1e-6:
        m = max(1, round(len(kept) / a.speed))
        kept = [kept[min(int(k * a.speed), len(kept) - 1)] for k in range(m)]
    if a.hold_start is not None and (not math.isfinite(a.hold_start) or a.hold_start < 0):
        die("--hold-start 须为非负有限秒数", 2)
    hold = int(round((a.hold_start or 0) * f))
    if hold > 0:                       # 开头先停在第一帧（比如给转场垫底）
        kept = [kept[0]] * hold + kept

    # 颜色漂移：先低分辨率扫一遍算每帧均值
    gains = None
    if a.match_color:
        small = (320, max(2, round(320 * info["h"] / info["w"] / 2) * 2))
        means = np.array([fr.reshape(-1, 3).mean(axis=0) for fr in read_frames(a.clip, info, a.matrix, small)])
        means = np.maximum(means, 1.0)
        t = np.arange(len(means)) / f
        t0 = kept[0] / f
        if a.ref:
            ref = np.asarray(Image.open(a.ref).convert("RGB").resize(small, Image.LANCZOS), np.float32)
            ref_mean = ref.reshape(-1, 3).mean(axis=0)
        else:
            ref_mean = means[kept[0]]
        logr = np.log(ref_mean[None, :] / means)          # 每帧要乘多少才回到参考
        sel = np.array(sorted(set(kept)))
        tt = t[sel] - t0
        gains = np.zeros((len(means), 3))
        for c in range(3):
            y = logr[sel, c]
            if a.ref:
                A = np.vstack([np.ones_like(tt), tt]).T
                b0, b1 = np.linalg.lstsq(A, y, rcond=None)[0]
            else:
                b0 = 0.0
                b1 = float((tt * y).sum() / max((tt * tt).sum(), 1e-9))
            gains[:, c] = np.exp(np.clip(b0 + b1 * (t - t0), math.log(0.75), math.log(1.33)))
        g_end = gains[kept[-1]]
        print(f"  颜色校正（结尾处）：R×{g_end[0]:.3f} G×{g_end[1]:.3f} B×{g_end[2]:.3f}"
              f"{'（参考 ' + rel(a.ref) + '）' if a.ref else '（参考本片段首帧）'}")

    out = out_path(a.out)
    # assemble 按同名 WAV 找同期声。旧音轨单独留存时也要让开这个版本。
    wav = out.with_suffix(".wav")
    while wav.exists() or wav.is_symlink():
        out = versioned(versioned(wav).with_suffix(out.suffix))
        wav = out.with_suffix(".wav")
    w = Writer(out, info["w"], info["h"], fps)
    total = len(kept)
    want_iter = iter(enumerate(kept))
    k, need_i = next(want_iter)
    cx, cy = (info["w"] / 2, info["h"] / 2)
    if a.push_center:
        xs, ys = a.push_center.split(",")
        cx = float(xs.rstrip("%")) / 100 * info["w"] if xs.endswith("%") else float(xs)
        cy = float(ys.rstrip("%")) / 100 * info["h"] if ys.endswith("%") else float(ys)
    done = False
    for i, fr in enumerate(read_frames(a.clip, info, a.matrix)):
        while need_i == i:
            out_fr = fr
            if gains is not None:
                out_fr = np.clip(out_fr.astype(np.float32) * gains[i][None, None, :], 0, 255).astype(np.uint8)
            if a.push and a.push > 1:
                s = 1 + (a.push - 1) * (k / max(total - 1, 1))
                W, H = info["w"], info["h"]
                cw, ch = W / s, H / s
                x0 = min(max(cx - cw / 2, 0), W - cw)
                y0 = min(max(cy - ch / 2, 0), H - ch)
                out_fr = np.asarray(Image.fromarray(out_fr).resize((W, H), Image.LANCZOS,
                                                                   box=(x0, y0, x0 + cw, y0 + ch)))
            w.write(out_fr)
            try:
                k, need_i = next(want_iter)
            except StopIteration:
                done = True
                break
        if done:
            break
    w.close()
    print(f"✓ {rel(out)}  {w.count} 帧 / {w.count / f:.2f} s（原片段 {n} 帧）")

    if info["has_audio"]:
        if a.speed and abs(a.speed - 1) > 1e-6:
            print("  ! 变过速，同期声没有跟着导出（需要的话后期另配）")
        else:
            extract_audio(a.clip, wav, fps, kept[hold], hold, w.count)
            print(f"  同期声 → {rel(wav)}（用之前要用户先听过）")


# ---------- grade ----------

def rgb_to_hsv(x: np.ndarray):
    r, g, b = x[..., 0], x[..., 1], x[..., 2]
    mx = x.max(axis=-1)
    mn = x.min(axis=-1)
    d = mx - mn + 1e-6
    h = np.where(mx == r, ((g - b) / d) % 6, np.where(mx == g, (b - r) / d + 2, (r - g) / d + 4)) * 60
    s = np.where(mx > 1e-6, (mx - mn) / (mx + 1e-6), 0)
    return h, s, mx


def hue_dist(h, h0):
    d = np.abs(h - h0) % 360
    return np.minimum(d, 360 - d)


def cmd_grade(a):
    info = vinfo(a.input)
    accents = []
    for hx in a.protect or []:
        c = np.array([int(hx.lstrip("#")[i:i + 2], 16) for i in (0, 2, 4)], np.float32)[None, None, :] / 255
        accents.append(float(rgb_to_hsv(c)[0][0, 0]))
    out = out_path(a.out)
    w = Writer(out, info["w"], info["h"], info["fps"])
    for fr in read_frames(a.input, info):
        x = fr.astype(np.float32) / 255
        protect = np.zeros(x.shape[:2], np.float32)
        if a.protect_skin or accents:
            h, s, v = rgb_to_hsv(x)
            if a.protect_skin:
                skin = (np.clip(1 - hue_dist(h, 25) / 25, 0, 1) * (s > 0.12) * (s < 0.7) * (v > 0.2))
                protect = np.maximum(protect, skin)
            for h0 in accents:
                protect = np.maximum(protect, np.clip(1 - hue_dist(h, h0) / 20, 0, 1) * (s > 0.3))
        keep = 1 - protect
        y = (x @ np.array([0.2126, 0.7152, 0.0722], np.float32))[..., None]
        sat = 1 + (a.sat - 1) * keep[..., None]
        x = y + (x - y) * sat + a.bright * keep[..., None]
        w.write(np.clip(x * 255 + 0.5, 0, 255).astype(np.uint8))
    w.close()
    print(f"✓ {rel(out)}  饱和度×{a.sat}  亮度{a.bright:+.3f}"
          f"{'  保护肤色' if a.protect_skin else ''}{'  保护 ' + ' '.join(a.protect) if a.protect else ''}")


# ---------- assemble ----------

def ease(p):
    p = min(max(p, 0.0), 1.0)
    return 4 * p ** 3 if p < 0.5 else 1 - (-2 * p + 2) ** 3 / 2


def hex_color(s):
    s = s.lstrip("#")
    return np.array([int(s[i:i + 2], 16) for i in (0, 2, 4)], np.uint8)


def transition_frame(kind: str, A: np.ndarray, B: np.ndarray, j: int, T: int, opt: dict) -> np.ndarray:
    H, W = A.shape[:2]
    if kind == "dissolve":
        p = (j + 0.5) / T
        return (A.astype(np.float32) * (1 - p) + B.astype(np.float32) * p + 0.5).astype(np.uint8)
    S = int(opt.get("blur", 12))
    S = min(max(S, 1), 32)
    acc = np.zeros_like(A, dtype=np.float32)
    xs = np.arange(W)
    for s in range(S):
        p = (j + 0.5 * (s + 0.5) / S) / T        # 半帧快门：只在一帧时间的前一半里采样
        e = ease(p)
        if kind in ("push-left", "push-right"):
            off = int(round(e * W))
            fr = np.empty_like(A)
            if kind == "push-left":
                fr[:, :W - off] = A[:, off:]
                fr[:, W - off:] = B[:, :off]
            else:
                fr[:, off:] = A[:, :W - off]
                fr[:, :off] = B[:, W - off:]
        elif kind == "wipe":
            px = -W + 2 * W * e
            col = hex_color(opt.get("color", "#000000"))
            fr = np.where((xs < px)[None, :, None], B, np.where((xs < px + W)[None, :, None], col[None, None, :], A))
        else:
            die(f"未知转场 {kind}")
        acc += fr
    return (acc / S + 0.5).astype(np.uint8)


def cmd_assemble(a):
    tl_path = Path(a.timeline)
    tl = json.loads(tl_path.read_text(encoding="utf-8"))
    base = tl_path.parent
    fps = Fraction(str(tl.get("fps", 24)))
    clips = tl.get("clips")
    if not clips:
        die("timeline.json 的 clips 至少需要一个镜头", 2)
    if "size" in tl and (not isinstance(tl["size"], list) or len(tl["size"]) != 2
                         or not all(type(x) is int and x > 0 for x in tl["size"])):
        die("timeline.json 的 size 须为两个正整数，例如 [1280, 720]", 2)
    infos, paths = [], []
    for c in clips:
        p = (base / c["file"]).resolve()
        if not p.exists():
            die(f"找不到 {p}")
        paths.append(p)
        infos.append(vinfo(p))
    size = tuple(tl["size"]) if "size" in tl else (infos[0]["w"], infos[0]["h"])
    T_in = [int((c.get("in") or {}).get("frames", 0)) if (c.get("in") or {}).get("type", "cut") != "cut" else 0
            for c in clips]
    T_in[0] = 0
    for i, info in enumerate(infos):
        t_next = T_in[i + 1] if i + 1 < len(clips) else 0
        if T_in[i] + t_next > info["frames"]:
            die(f"{clips[i]['file']} 只有 {info['frames']} 帧，不够前后转场用（{T_in[i]}+{t_next}）")
    out = out_path(a.out)
    w = Writer(out, size[0], size[1], fps)
    edl = {"fps": float(fps), "size": list(size), "clips": [], "cuts": []}
    tail: list[np.ndarray] = []
    for i, (p, info) in enumerate(zip(paths, infos)):
        t_in = T_in[i]
        t_next = T_in[i + 1] if i + 1 < len(clips) else 0
        n = info["frames"]
        start_out = w.count
        opt = clips[i].get("in") or {}
        for j, fr in enumerate(read_frames(p, info, size=size, fit=True)):
            if j < t_in:
                w.write(transition_frame(opt.get("type"), tail[j], fr, j, t_in, opt))
            elif j >= n - t_next:
                tail.append(fr.copy())
            else:
                w.write(fr)
            if j == t_in - 1:
                tail = []          # 上一镜的尾帧已经用完，开始收这一镜的尾帧
        cut = start_out + t_in // 2
        audio = p.with_suffix(".wav")
        edl["clips"].append({"file": rel(p), "out_start": start_out, "frames": n,
                             "audio": rel(audio) if audio.exists() else None})
        if i > 0:
            edl["cuts"].append({"frame": cut, "time": round(cut / float(fps), 3),
                                "type": opt.get("type", "cut"), "between": [clips[i - 1]["file"], clips[i]["file"]]})
    w.close()
    edl_path = out.with_suffix(".edl.json")
    edl_path.write_text(json.dumps(edl, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"✓ {rel(out)}  {w.count} 帧 / {w.count / float(fps):.2f} s，{len(clips)} 个镜头，{len(edl['cuts'])} 个切点")
    print(f"✓ 剪辑表 {rel(edl_path)}（frames --edl 用它抽切点前后 3 帧；deliver --clip-audio 用它放同期声）")


# ---------- deliver ----------

def cmd_deliver(a):
    info = vinfo(a.input)
    size = parse_size(a.size) if a.size is not None else frame_size(info["w"] / info["h"], "1080p")
    if any(x % 2 for x in size):
        die("H.264 交付的 --size 宽、高均须为偶数", 2)
    tw, th, pad = fit_canvas(info, size)
    ffmpeg = need("ffmpeg")
    src = Path(a.input)   # 画面来源；--sr 时换成超分结果。剪辑表（--clip-audio）始终按 a.input 找
    if a.sr:
        if info["w"] >= tw and info["h"] >= th:
            die(f"输入已经是 {info['w']}×{info['h']}，不需要超分到 {tw}×{th}")
        import colab_sr
        src = colab_sr.upscale(a.input, to_rgb_filter(info), info["frames"], (tw, th), a.sr_model, a.sr_gpu)
        info = vinfo(src)
    sharpen = a.sharpen if a.sharpen is not None else (0.0 if a.sr else 0.35)   # AI 超分已经够锐，不再锐化
    fps = float(info["fps"])
    dur = info["frames"] / fps if info["frames"] else info["duration"]
    vf = (f"scale={tw}:{th}:flags=lanczos+accurate_rnd+full_chroma_int:out_color_matrix=bt709:out_range=tv,"
          f"format=yuv420p")
    if sharpen > 0:
        vf += f",unsharp=5:5:{sharpen}:5:5:0"
    vf += pad + ",setsar=1,setparams=colorspace=bt709:color_primaries=bt709:color_trc=bt709:range=tv"
    cmd = [ffmpeg, "-v", "error", "-y", "-i", str(src)]
    tracks = []   # (输入序号, 延迟秒, 增益 dB)
    k = 1
    if a.clip_audio:
        edl_path = Path(a.input).with_suffix(".edl.json")
        if not edl_path.exists():
            die(f"--clip-audio 需要 {rel(edl_path)}（assemble 生成的剪辑表）")
        edl = json.loads(edl_path.read_text(encoding="utf-8"))
        from common import ROOT
        for c in edl["clips"]:
            if c.get("audio"):
                cmd += ["-i", str(ROOT / c["audio"])]
                tracks.append((k, c["out_start"] / edl["fps"], a.clip_gain))
                k += 1
    for spec in a.add or []:
        path, _, rest = spec.partition("@")
        off, _, gain = rest.partition(":")
        cmd += ["-i", path]
        tracks.append((k, float(off or 0), float(gain or 0)))
        k += 1
    out = out_path(a.out)
    if tracks:
        parts, labels = [], []
        for n, (idx, off, gain) in enumerate(tracks):
            delay = round(off * AUDIO_RATE)
            parts.append(f"[{idx}:a]aresample={AUDIO_RATE},aformat=channel_layouts=stereo,"
                         f"adelay={delay}S:all=1,volume={gain}dB[a{n}]")
            labels.append(f"[a{n}]")
        samples = round(dur * AUDIO_RATE)
        parts.append(f"{''.join(labels)}amix=inputs={len(labels)}:normalize=0:duration=longest,"
                     f"alimiter=limit=0.95:latency=1,apad=whole_len={samples},atrim=end_sample={samples}[aout]")
        cmd += ["-filter_complex", ";".join(parts), "-map", "0:v:0", "-map", "[aout]",
                "-c:a", "aac", "-b:a", "192k"]
    else:
        cmd += ["-map", "0:v:0"]
    cmd += ["-vf", vf, "-c:v", "libx264", "-preset", "slow", "-crf", str(a.crf),
            "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709", "-color_range", "tv",
            "-metadata", f"comment={MARK_DELIVERY}", "-movflags", "+faststart", "-t", f"{dur:.9f}", str(out)]
    subprocess.run(cmd, check=True)
    i2 = vinfo(out)
    how = f"AI 超分（{a.sr_model}）" if a.sr else f"lanczos 放大 + 锐化 {sharpen}"
    print(f"✓ {rel(out)}  {i2['w']}×{i2['h']}  {i2['duration']:.2f} s  BT.709  {how}  音轨 {len(tracks)} 条")
    print("  记得：抽查切点前后 3 帧（frames --edl），动态和声音请用户亲自看、听。")


# ---------- bars ----------

def cmd_bars(a):
    beat = 60 / a.bpm
    print(f"BPM {a.bpm}，每拍 {beat:.3f}s，每小节 {beat * a.beats_per_bar:.3f}s，第一拍在 {a.offset:.3f}s")
    for b in range(a.bars):
        t = a.offset + b * beat * a.beats_per_bar
        beats = "  ".join(f"{t + k * beat:7.3f}" for k in range(a.beats_per_bar))
        print(f"  第 {b + 1:>2} 小节  {t:7.3f}s  帧 {round(t * a.fps):>5}　拍：{beats}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("probe"); p.add_argument("video"); p.set_defaults(func=cmd_probe)

    p = sub.add_parser("frames"); p.add_argument("video"); p.add_argument("-o", "--out", required=True)
    g = p.add_mutually_exclusive_group()
    g.add_argument("--n", type=int, default=8); g.add_argument("--times"); g.add_argument("--edl")
    p.add_argument("--sheet", action="store_true")
    p.add_argument("--matrix", default="auto", choices=["auto", "bt601", "bt709"])
    p.set_defaults(func=cmd_frames)

    p = sub.add_parser("ingest"); p.add_argument("clip"); p.add_argument("-o", "--out", required=True)
    p.add_argument("--start", type=float); p.add_argument("--end", type=float)
    p.add_argument("--drop-first", type=int, default=0); p.add_argument("--freeze-from", type=float)
    p.add_argument("--speed", type=float); p.add_argument("--match-color", action="store_true")
    p.add_argument("--hold-start", type=float, help="开头先停在第一帧多少秒（给转场垫底）")
    p.add_argument("--ref", help="颜色参考图（默认用片段自己的首帧）")
    p.add_argument("--push", type=float, help="补推镜：结尾放大倍数，如 1.06")
    p.add_argument("--push-center", help="推镜中心，如 50%%,45%%")
    p.add_argument("--matrix", default="auto", choices=["auto", "bt601", "bt709"])
    p.set_defaults(func=cmd_ingest)

    p = sub.add_parser("grade"); p.add_argument("input"); p.add_argument("-o", "--out", required=True)
    p.add_argument("--sat", type=float, default=1.0); p.add_argument("--bright", type=float, default=0.0)
    p.add_argument("--protect-skin", action="store_true"); p.add_argument("--protect", action="append")
    p.set_defaults(func=cmd_grade)

    p = sub.add_parser("assemble"); p.add_argument("timeline"); p.add_argument("-o", "--out", required=True)
    p.set_defaults(func=cmd_assemble)

    p = sub.add_parser("deliver"); p.add_argument("input"); p.add_argument("-o", "--out", required=True)
    p.add_argument("--size", help="宽x高，默认按输入画幅选择 1080p 尺寸，跨画幅时居中补黑边")
    p.add_argument("--sharpen", type=float, default=None, help="锐化强度；默认 0.35，加 --sr 时默认 0")
    p.add_argument("--crf", type=int, default=16)
    p.add_argument("--sr", action="store_true",
                   help="用 Colab GPU 做 AI 超分代替 lanczos 放大（消耗 Colab 计算单元，结果可复用）")
    p.add_argument("--sr-model", default="animevideov3", choices=["animevideov3", "x4plus_anime"])
    p.add_argument("--sr-gpu", default="T4", choices=["T4", "L4", "A100", "G4", "H100"],
                   help="默认 T4：扣费是 L4 的一半，时间主要花在传输上")
    p.add_argument("--clip-audio", action="store_true", help="按剪辑表放各镜同期声")
    p.add_argument("--clip-gain", type=float, default=0.0)
    p.add_argument("--add", action="append", help="额外音轨：文件@起始秒:增益dB，如 bgm.mp3@0:-8")
    p.set_defaults(func=cmd_deliver)

    p = sub.add_parser("bars"); p.add_argument("--bpm", type=float, required=True)
    p.add_argument("--offset", type=float, default=0.0); p.add_argument("--bars", type=int, default=16)
    p.add_argument("--beats-per-bar", type=int, default=4); p.add_argument("--fps", type=float, default=24)
    p.set_defaults(func=cmd_bars)

    a = ap.parse_args()
    a.func(a)


if __name__ == "__main__":
    main()
