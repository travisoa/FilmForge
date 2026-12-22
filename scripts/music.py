#!/usr/bin/env python3
"""用代码作曲：按乐谱 JSON 合成一段原创配乐，输出 wav（48 kHz 立体声）和波形预览图。

音色全部用加法合成：八音盒（旋律）、柔和铺底（和弦）、拨弦琶音、低音、弦乐（副歌加厚）、闪光音效。
完全原创，没有版权问题；速度和小节固定，拍点可以精确卡到镜头。

  music.py render <score.json> -o 配乐.wav [--preview 波形.png]
  music.py bars   <score.json>                      列出每小节的起始时间和标记点

注意：导演听不到声音，渲染出来的曲子必须让用户亲自试听。

score.json 示例：
{
  "bpm": 96, "beats_per_bar": 4, "length_sec": 26.6, "fade_out": [25.4, 26.6],
  "chords": ["C", "G", "Am", "F", "Em Am", "F G", "C"],      // 每小节一个；空格分开表示一小节内均分
  "melody": ["r:1 E5:.5 G5:.5 C6:1 B5:.5 G5:.5", "…", "C6+E6+G6:4"],   // 每小节一串，音名:拍数，r 是休止，+ 是同时发声
  "layers": {"musicbox": [0, 11], "pad": [0, 11], "bass": [2, 11], "arp": [2, 10], "strings": [6, 11]},   // 小节范围 [起, 止)
  "sparkles": [2.5, 15.0],                                   // 闪光音效的时间（秒）
  "dynamics": {"0": -5, "2": -2.5, "6": 0, "10": -2},       // 分段音量：小节号（从 0 起）→ dB
  "mix": {"musicbox": 0.5, "pad": 0.2, "bass": 0.3, "arp": 0.16, "strings": 0.16, "sparkle": 0.12, "reverb": 0.22},
  "markers": {"信飞起": 2.5, "副歌": 15}
}
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
import wave
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import cjk_font, die, rel, versioned  # noqa: E402

SR = 48000
NOTE_RE = re.compile(r"^([A-Ga-g])([#b]?)(-?\d)$")
PC = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}
QUAL = {"": [0, 4, 7], "m": [0, 3, 7], "7": [0, 4, 7, 10], "maj7": [0, 4, 7, 11], "m7": [0, 3, 7, 10],
        "sus2": [0, 2, 7], "sus4": [0, 5, 7], "add9": [0, 4, 7, 14], "madd9": [0, 3, 7, 14]}


def note_midi(name: str) -> int:
    m = NOTE_RE.match(name.strip())
    if not m:
        die(f"音名写错了：{name}（应为 C4、F#5、Bb3 这种）")
    letter, acc, octv = m.groups()
    return 12 * (int(octv) + 1) + PC[letter.upper()] + {"#": 1, "b": -1, "": 0}[acc]


def freq(midi: float) -> float:
    return 440.0 * 2 ** ((midi - 69) / 12)


def parse_chord(s: str) -> tuple[int, list[int]]:
    m = re.match(r"^([A-G])([#b]?)(.*)$", s.strip())
    if not m:
        die(f"和弦写错了：{s}")
    root = PC[m.group(1)] + {"#": 1, "b": -1, "": 0}[m.group(2)]
    q = m.group(3)
    if q not in QUAL:
        die(f"不认识的和弦类型：{s}（支持 {', '.join(k or '大三' for k in QUAL)}）")
    return root, QUAL[q]


# ---------- 音色 ----------

def _t(sec: float) -> np.ndarray:
    return np.arange(int(sec * SR)) / SR


def musicbox(f: float, ring: float) -> np.ndarray:
    t = _t(ring)
    out = np.zeros_like(t)
    for ratio, amp, ds in ((1.0, 1.0, 1.0), (2.0, 0.32, 0.6), (3.0, 0.10, 0.45), (4.2, 0.06, 0.3), (5.4, 0.03, 0.2)):
        if f * ratio > 16000:
            continue
        out += amp * np.sin(2 * np.pi * f * ratio * t) * np.exp(-t / (0.95 * ds))
    out *= 1 - np.exp(-t / 0.002)
    out[-int(0.02 * SR):] *= np.linspace(1, 0, int(0.02 * SR))
    return out


def pluck(f: float, ring: float) -> np.ndarray:
    t = _t(ring)
    out = np.zeros_like(t)
    for n in range(1, 13):
        if f * n > 12000:
            break
        out += (1 / n ** 1.3) * np.sin(2 * np.pi * f * n * t) * np.exp(-t / (0.8 / n ** 0.6))
    out *= 1 - np.exp(-t / 0.003)
    out[-int(0.02 * SR):] *= np.linspace(1, 0, int(0.02 * SR))
    return out


def bass(f: float, ring: float) -> np.ndarray:
    t = _t(ring)
    out = (np.sin(2 * np.pi * f * t) + 0.25 * np.sin(4 * np.pi * f * t)) * np.exp(-t / 0.8)
    out *= 1 - np.exp(-t / 0.005)
    out[-int(0.03 * SR):] *= np.linspace(1, 0, int(0.03 * SR))
    return out


_RNG = np.random.default_rng(11)


def flute(f: float, dur: float) -> np.ndarray:
    """像笛子 / 箫的长音：慢起音、延迟颤音、带一点气声，适合唱抒情旋律。"""
    n = int((dur + 0.25) * SR)
    t = np.arange(n) / SR
    vib = 0.15 * np.clip((t - 0.35) / 0.3, 0, 1) * np.sin(2 * np.pi * 5.0 * t)        # 半音的 0.15
    phase = 2 * np.pi * np.cumsum(f * 2 ** (vib / 12)) / SR
    tone = np.sin(phase) + 0.18 * np.sin(2 * phase) + 0.06 * np.sin(3 * phase)
    breath = _RNG.standard_normal(n) * (0.12 * np.exp(-t / 0.08) + 0.015)
    k = max(1, int(SR / (f * 2)))                     # 粗略低通，让气声不刺耳
    breath = np.convolve(breath, np.ones(k) / k, mode="same")
    env = adsr(n, 0.08, 0.22) * (0.85 + 0.15 * np.clip(t / max(dur, 0.1), 0, 1))
    return (tone + breath) * env


def adsr(n: int, attack: float, release: float) -> np.ndarray:
    t = np.arange(n) / SR
    env = np.minimum(1.0, t / attack)
    rel_n = int(release * SR)
    if rel_n < n:
        env[-rel_n:] *= np.linspace(1, 0, rel_n)
    return env


def pad(f: float, dur: float) -> np.ndarray:
    n = int((dur + 0.8) * SR)
    t = np.arange(n) / SR
    env = adsr(n, 0.35, 0.8)
    out = np.zeros((n, 2))
    for ch, cents in ((0, -4), (1, 4)):
        ff = f * 2 ** (cents / 1200)
        out[:, ch] = (np.sin(2 * np.pi * ff * t) + 0.25 * np.sin(4 * np.pi * ff * t)
                      + 0.08 * np.sin(6 * np.pi * ff * t)) * env * (1 + 0.05 * np.sin(2 * np.pi * 0.2 * t))
    return out


def strings(f: float, dur: float) -> np.ndarray:
    n = int((dur + 0.7) * SR)
    t = np.arange(n) / SR
    env = adsr(n, 0.45, 0.7)
    vib = 0.12 * np.minimum(1, np.maximum(0, (t - 0.3) / 0.4)) * np.sin(2 * np.pi * 5.2 * t)   # 半音的 0.12
    out = np.zeros((n, 2))
    for ch, cents in ((0, -6), (1, 6)):
        base = f * 2 ** (cents / 1200)
        phase = 2 * np.pi * np.cumsum(base * 2 ** (vib / 12)) / SR
        k = 1
        while base * k < 6000 and k <= 24:
            out[:, ch] += np.sin(k * phase) / k
            k += 1
    return out * env[:, None] * 0.5


def lowpass(x: np.ndarray, fc: float) -> np.ndarray:
    X = np.fft.rfft(x, axis=0)
    fr = np.fft.rfftfreq(x.shape[0], 1 / SR)
    H = 1 / np.sqrt(1 + (fr / fc) ** 4)
    return np.fft.irfft(X * H[:, None], n=x.shape[0], axis=0)


def reverb(x: np.ndarray, seconds=2.2, decay=0.5, seed=7) -> np.ndarray:
    rng = np.random.default_rng(seed)
    n = int(seconds * SR)
    t = np.arange(n) / SR
    ir = rng.standard_normal((n, 2)) * np.exp(-t / decay)[:, None]
    ir[: int(0.012 * SR)] = 0                       # 12 ms 预延迟
    ir = lowpass(ir, 6000)
    ir /= np.sqrt((ir ** 2).sum(axis=0, keepdims=True))
    N = 1 << int(math.ceil(math.log2(x.shape[0] + n)))
    y = np.fft.irfft(np.fft.rfft(x, N, axis=0) * np.fft.rfft(ir, N, axis=0), N, axis=0)[: x.shape[0]]
    return y


# ---------- 排谱 ----------

class Track:
    def __init__(self, seconds: float):
        self.buf = np.zeros((int(seconds * SR), 2))

    def add(self, start: float, sig: np.ndarray, gain=1.0, pan=0.0):
        i0 = int(round(start * SR))
        if i0 >= self.buf.shape[0]:
            return
        if sig.ndim == 1:
            a = (pan + 1) * math.pi / 4
            sig = np.stack([sig * math.cos(a), sig * math.sin(a)], axis=1) * math.sqrt(2)
        n = min(sig.shape[0], self.buf.shape[0] - i0)
        self.buf[i0:i0 + n] += sig[:n] * gain


def in_layer(score, name, bar) -> bool:
    rng = score.get("layers", {}).get(name)
    return bool(rng) and rng[0] <= bar < rng[1]


def timing(score: dict) -> tuple[float, float]:
    bpm = score.get("bpm")
    bpb = score.get("beats_per_bar", 4)
    for key, value in (("bpm", bpm), ("beats_per_bar", bpb)):
        if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
            die(f"{key} 须为正的有限数", 2)
    return 60 / bpm, bpb


def render(score: dict) -> tuple[np.ndarray, dict]:
    beat, bpb = timing(score)
    bar_s = beat * bpb
    length = score.get("length_sec")
    if type(length) not in (int, float) or not math.isfinite(length) or length * SR < 1:
        die("length_sec 须为有限正数，且至少包含一个采样点", 2)
    mix = {"musicbox": 0.5, "lead": 0.42, "pad": 0.2, "bass": 0.3, "arp": 0.16, "strings": 0.16, "sparkle": 0.12,
           "reverb": 0.22, **score.get("mix", {})}
    total = length + 3
    layers = {k: Track(total) for k in ("musicbox", "lead", "pad", "bass", "arp", "strings", "sparkle")}
    # 琶音疏密：{"0": 1, "2": 2} 表示从第 0 小节起每拍 1 个音、第 2 小节起每拍 2 个音
    arp_rate = sorted((int(k), float(v)) for k, v in score.get("arp_rate", {"0": 2}).items())

    def rate_at(bar):
        r = arp_rate[0][1]
        for b, v in arp_rate:
            if bar >= b:
                r = v
        return r

    # 和弦（含一小节内均分）
    chord_events = []          # (起始秒, 时长秒, root, intervals, bar)
    for bi, cell in enumerate(score["chords"]):
        parts = cell.split()
        for k, c in enumerate(parts):
            root, iv = parse_chord(c)
            d = bar_s / len(parts)
            chord_events.append((bi * bar_s + k * d, d, root, iv, bi))

    for (st, d, root, iv, bi) in chord_events:
        if in_layer(score, "pad", bi):
            for k, semi in enumerate(iv[:4]):
                m = 48 + root + semi if k == 0 else 60 + (root + semi) % 12 - (12 if (root + semi) % 12 > 7 else 0)
                layers["pad"].add(st, pad(freq(m), d), 0.25)
        if in_layer(score, "strings", bi):
            for semi in iv[:3]:
                m = 67 + ((root + semi - 7) % 12)          # G4–F#5 之间的密集排列
                layers["strings"].add(st, strings(freq(m), d), 0.3)
        if in_layer(score, "bass", bi):
            nb = max(1, round(d / beat / 2))               # 每两拍一个低音
            for k in range(nb):
                layers["bass"].add(st + k * 2 * beat, bass(freq(36 + root), min(2 * beat, d) * 0.95 + 0.4), 0.8)
        if in_layer(score, "arp", bi):
            base = 48 if root > 4 else 60                  # 根音在 F 以上的放低一个八度，琶音落在 F3–E5 一带
            tones = [base + root + iv[0], base + root + iv[1], base + root + iv[2], base + 12 + root + iv[0]]
            pattern = [0, 1, 2, 3, 2, 1, 2, 1]
            rate = rate_at(bi)
            step = beat / rate
            steps = int(round(d / step))
            for k in range(steps):
                m = tones[pattern[k % len(pattern)]]
                layers["arp"].add(st + k * step, pluck(freq(m), 1.2 if rate <= 1 else 0.9),
                                  0.5 * (1.0 if k % 2 == 0 else 0.75), pan=-0.35)

    # 旋律：melody 用八音盒，lead 用笛子（长音、连贯）
    for key, layer in (("melody", "musicbox"), ("lead", "lead")):
        for bi, line in enumerate(score.get(key, [])):
            if not line.strip() or not in_layer(score, layer, bi):
                continue
            pos = 0.0
            for tok in line.split():
                name, _, dur = tok.partition(":")
                dur = float(dur or 1)
                if name.lower() != "r":
                    for nn in name.split("+"):
                        f0 = freq(note_midi(nn))
                        if layer == "musicbox":
                            layers[layer].add(bi * bar_s + pos * beat, musicbox(f0, max(dur * beat * 1.6, 1.3)),
                                              0.6, pan=0.2)
                        else:
                            layers[layer].add(bi * bar_s + pos * beat, flute(f0, dur * beat), 0.6, pan=0.1)
                pos += dur
            if abs(pos - bpb) > 1e-6:
                print(f"! {key} 第 {bi + 1} 小节是 {pos} 拍（应为 {bpb} 拍）")

    # 闪光音效：快速上行的八音盒琶音
    for s in score.get("sparkles", []):
        for k, nn in enumerate(("C6", "E6", "G6", "C7", "E7", "G7")):
            layers["sparkle"].add(s + k * 0.035, musicbox(freq(note_midi(nn)), 1.2), 0.35 * (0.85 ** k),
                                  pan=-0.4 + 0.16 * k)

    layers["pad"].buf = lowpass(layers["pad"].buf, 1800)
    layers["strings"].buf = lowpass(layers["strings"].buf, 3500)
    dry = sum(layers[k].buf * mix[k] for k in layers)
    # 分段音量："dynamics": {"0": -4, "2": -2, "6": 0}，键是小节号（从 0 起），值是 dB，换段前 0.4 秒渐变
    dyn = score.get("dynamics")
    if dyn:
        pts = sorted((int(k), float(v)) for k, v in dyn.items())
        ts, dbs = [0.0], [pts[0][1]]
        for k, (bar, db) in enumerate(pts):
            t = bar * bar_s
            if k > 0:
                ts += [max(t - 0.4, ts[-1] + 1e-3), t]
                dbs += [dbs[-1], db]
        tt = np.arange(dry.shape[0]) / SR
        dry = dry * (10 ** (np.interp(tt, ts, dbs) / 20))[:, None]
    out = dry + reverb(dry) * mix["reverb"]
    n = round(length * SR)
    out = out[:n]
    fo = score.get("fade_out")
    if fo:
        a, b = int(fo[0] * SR), min(int(fo[1] * SR), n)
        if a < b:
            out[a:b] *= np.cos(np.linspace(0, math.pi / 2, b - a))[:, None]
            out[b:] = 0
    peak = np.abs(out).max() or 1.0
    out = out / peak * 10 ** (-1 / 20)          # 峰值 -1 dBFS
    rms = math.sqrt((out ** 2).mean())
    info = {"bars": len(score["chords"]), "bar_sec": bar_s, "rms_db": 20 * math.log10(rms + 1e-12)}
    return out, info


def write_wav(path: Path, x: np.ndarray):
    pcm = (np.clip(x, -1, 1) * 32767).astype("<i2")
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(pcm.tobytes())


def preview(path: Path, x: np.ndarray, score: dict):
    from PIL import Image, ImageDraw
    W, H = 1600, 420
    im = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(im)
    mono = np.abs(x).mean(axis=1)
    # 覆盖完整音轨，短于画布宽度时让相邻像素共用采样点。
    edges = np.arange(W + 1) * len(mono) // W
    env = np.array([math.sqrt((mono[i:max(i + 1, j)] ** 2).mean()) for i, j in zip(edges, edges[1:])])
    env = env / (env.max() or 1)
    mid = 230
    for i, v in enumerate(env):
        d.line([(i, mid - v * 150), (i, mid + v * 150)], fill=(90, 120, 200))
    length = len(mono) / SR
    font = cjk_font(18)
    beat, bpb = timing(score)
    bar_s = beat * bpb
    b = 0
    while b * bar_s <= length:
        x0 = b * bar_s / length * W
        d.line([(x0, 60), (x0, H - 20)], fill=(210, 210, 210))
        d.text((x0 + 3, H - 22), f"{b + 1}", fill=(150, 150, 150), font=font)
        b += 1
    for k, (name, t) in enumerate(score.get("markers", {}).items()):
        x0 = t / length * W
        d.line([(x0, 30), (x0, H - 30)], fill=(220, 60, 60), width=2)
        d.text((x0 + 4, 8 + (k % 2) * 22), f"{name} {t:.2f}s", fill=(200, 40, 40), font=font)
    im.save(path)


def cmd_render(a):
    score = json.loads(Path(a.score).read_text(encoding="utf-8"))
    x, info = render(score)
    out = versioned(Path(a.out))
    out.parent.mkdir(parents=True, exist_ok=True)
    write_wav(out, x)
    print(f"✓ {rel(out)}  {len(x) / SR:.2f} s  {score['bpm']} BPM  {info['bars']} 小节（每小节 {info['bar_sec']:.3f} s）"
          f"  平均响度约 {info['rms_db']:.1f} dBFS  峰值 -1 dBFS")
    if a.preview:
        p = versioned(Path(a.preview))
        p.parent.mkdir(parents=True, exist_ok=True)
        preview(p, x, score)
        print(f"✓ 波形预览 {rel(p)}")
    print("  提醒：我听不到声音，曲子好不好听要你亲自试听。")


def cmd_bars(a):
    score = json.loads(Path(a.score).read_text(encoding="utf-8"))
    beat, bpb = timing(score)
    bar_s = beat * bpb
    for i, c in enumerate(score["chords"]):
        print(f"  第 {i + 1:>2} 小节  {i * bar_s:6.2f}s  {c}")
    for name, t in score.get("markers", {}).items():
        bar, offset = divmod(round(t / beat, 9), bpb)
        print(f"  标记「{name}」 {t:.2f}s（第 {int(bar) + 1} 小节第 {offset + 1:.2f} 拍）")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("render"); p.add_argument("score"); p.add_argument("-o", "--out", required=True)
    p.add_argument("--preview"); p.set_defaults(func=cmd_render)
    p = sub.add_parser("bars"); p.add_argument("score"); p.set_defaults(func=cmd_bars)
    a = ap.parse_args()
    a.func(a)


if __name__ == "__main__":
    main()
