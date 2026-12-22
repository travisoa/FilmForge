"""在 Colab GPU 上跑的超分任务。由 scripts/colab_sr.py 上传到 Colab 执行，不在本机运行。

读 RGB 无损输入 → Real-ESRGAN（x4）→ 缩到目标尺寸 → 低频颜色校正 → 写 RGB 无损 mkv（libx264rgb -qp 0）。
颜色矩阵在本机已经处理好（上传的是 RGB），这里不做矩阵转换。

低频颜色校正：animevideov3 会把中间调和亮部提亮 2～4 个色阶（2026-12-13 实测）。把结果缩回原尺寸，
和原图相减，差值做高斯模糊（--color-fix 是 σ，单位为原图像素）后放大加回去：大面积的明暗和颜色回到原片，
线条和细节保留超分的结果。

  python colab_sr_job.py 输入.mkv 输出.mkv --size 1920x1080 --frames 624 [--model animevideov3]
"""
import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import NamedTuple


class ModelSpec(NamedTuple):
    url: str
    sha256: str
    batch: int


MODELS = {
    # 按上游发行文件固定校验值，更新权重时连同版本地址一起核对。
    "animevideov3": ModelSpec(
        "https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.5.0/realesr-animevideov3.pth",
        "b8a8376811077954d82ca3fcf476f1ac3da3e8a68a4f4d71363008000a18b75d", 4),
    "x4plus_anime": ModelSpec(
        "https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.2.4/RealESRGAN_x4plus_anime_6B.pth",
        "f872d837d3c90ed2e05227bed711af5671a6fd1c9f7d7e91c911a61f155e99da", 2),
}
MARK_LOSSLESS = "vc-lossless-rgb"


def verified_weights(name: str, folder=Path("/content")) -> Path:
    """远程脚本独立运行。缓存与新下载文件都在交给模型加载器之前核验。"""
    spec = MODELS[name]
    target = folder / f"{name}.pth"

    def matches(path):
        with path.open("rb") as f:
            return hashlib.file_digest(f, "sha256").hexdigest() == spec.sha256

    if target.is_file() and matches(target):
        return target
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        part = Path(tmp) / target.name
        with urllib.request.urlopen(spec.url, timeout=60) as response, part.open("wb") as out:
            shutil.copyfileobj(response, out)
        if not matches(part):
            sys.exit(f"{name} 权重 SHA-256 校验失败，已停止加载，请核对官方发行文件")
        part.replace(target)
    return target


def probe(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                          "stream=width,height,r_frame_rate", "-of", "json", path],
                         check=True, capture_output=True, text=True).stdout
    s = json.loads(out)["streams"][0]
    return int(s["width"]), int(s["height"]), s["r_frame_rate"]


def gaussian(sigma: float, channels: int, device):
    import torch
    r = int(3 * sigma)
    t = torch.arange(-r, r + 1, device=device, dtype=torch.float32)
    k = torch.exp(-0.5 * (t / sigma) ** 2)
    return (k / k.sum()).view(1, 1, 1, -1).repeat(channels, 1, 1, 1), r


def blur(a, k, r):
    """可分离高斯模糊，边缘反射。a 为 N×C×H×W。"""
    import torch.nn.functional as F
    c = a.shape[1]
    a = F.conv2d(F.pad(a, (r, r, 0, 0), mode="reflect"), k, groups=c)
    return F.conv2d(F.pad(a, (0, 0, r, r), mode="reflect"), k.transpose(2, 3).contiguous(), groups=c)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("input")
    ap.add_argument("output")
    ap.add_argument("--size", required=True, help="目标尺寸，如 1920x1080")
    ap.add_argument("--frames", type=int, required=True, help="输入帧数，写完核对")
    ap.add_argument("--model", default="animevideov3", choices=sorted(MODELS))
    ap.add_argument("--color-fix", type=float, default=4.0, help="低频颜色校正的 σ（原图像素），0 为不校正")
    a = ap.parse_args()

    t0 = time.time()
    wpath = verified_weights(a.model)
    import torch
    import torch.nn.functional as F
    from spandrel import ModelLoader

    batch = MODELS[a.model].batch
    model = ModelLoader().load_from_file(str(wpath)).cuda().eval()
    half = model.supports_half
    if half:
        model.model.half()
    print(f"GPU {torch.cuda.get_device_name(0)}；模型 {a.model}（{model.architecture.name} x{model.scale}，fp16={half}）",
          flush=True)

    w, h, rate = probe(a.input)
    tw, th = (int(x) for x in a.size.lower().split("x"))
    dec = subprocess.Popen(["ffmpeg", "-v", "error", "-i", a.input, "-map", "0:v:0", "-vf", "format=rgb24",
                            "-fps_mode", "passthrough", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                           stdout=subprocess.PIPE)
    enc = subprocess.Popen(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24",
                            "-s", f"{tw}x{th}", "-r", rate, "-i", "-",
                            "-c:v", "libx264rgb", "-qp", "0", "-preset", "fast", "-pix_fmt", "rgb24",
                            "-metadata", f"comment={MARK_LOSSLESS}", a.output],
                           stdin=subprocess.PIPE)

    fsize = w * h * 3
    kern = gaussian(a.color_fix, 3, "cuda") if a.color_fix > 0 else None
    done, t_model, step = 0, 0.0, max(a.frames // 10, 1)
    with torch.inference_mode():
        while True:
            buf = []
            for _ in range(batch):
                raw = dec.stdout.read(fsize)
                if len(raw) < fsize:
                    break
                buf.append(torch.frombuffer(bytearray(raw), dtype=torch.uint8).view(h, w, 3))
            if not buf:
                break
            torch.cuda.synchronize()
            t1 = time.time()
            x = torch.stack(buf).cuda().permute(0, 3, 1, 2).float().div_(255)
            y = model(x.half() if half else x).float()
            if y.shape[-2:] != (th, tw):
                y = F.interpolate(y, size=(th, tw), mode="bicubic", antialias=True)
            if kern is not None:
                d = blur(x - F.interpolate(y, size=(h, w), mode="area"), *kern)
                y = y + F.interpolate(d, size=(th, tw), mode="bilinear", align_corners=False)
            out = y.clamp_(0, 1).mul_(255).round_().byte().permute(0, 2, 3, 1).contiguous().cpu().numpy()
            torch.cuda.synchronize()
            t_model += time.time() - t1
            enc.stdin.write(out.tobytes())
            before, done = done, done + len(buf)
            if done // step != before // step:
                print(f"  {done}/{a.frames} 帧", flush=True)
    enc.stdin.close()
    if enc.wait() or dec.wait():
        sys.exit("ffmpeg 出错")
    if done != a.frames:
        sys.exit(f"帧数不对：读到 {done} 帧，应为 {a.frames} 帧")
    print(f"超分完成：{done} 帧，模型 {t_model:.1f}s（{done / max(t_model, 1e-6):.1f} 帧/秒），"
          f"任务共 {time.time() - t0:.1f}s", flush=True)


if __name__ == "__main__":
    main()
