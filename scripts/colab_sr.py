"""在 Google Colab 的 GPU 上做 AI 超分（Real-ESRGAN），给 `post.py deliver --sr` 用。

流程：本机把输入解成 RGB，存成无损小文件 → 开一台 Colab GPU 机器 → 分块上传（16 MB 一块，sha256 核对），装 spandrel，
在 Colab 后台跑 remote/colab_sr_job.py，本机每 10 秒查一次进度（连接断了任务照跑，下次再查）→
分块下载 RGB 无损结果 → 不论成败都关掉机器。每一步都有超时，colab 命令卡住也不会一直扣积分。

结果存在输入旁边：<输入名>_sr<宽>x<高>.mkv，另有同名 .json 记来源哈希、模型和花费。
同一个输入、模型和尺寸再交付时直接复用，不再花积分。

消耗当前账号的 Colab 计算单元，费用按账号方案结算。余额不足时退出码 3，不充值。
需要官方 Colab CLI（uv tool install google-colab-cli），并由用户本人在终端运行
`colab usage` 登录过一次。
"""
from __future__ import annotations

import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import die, find_film_dir, load_json, log_decision, need, now, rel, save_json, sha256, versioned  # noqa: E402
from remote.colab_sr_job import MODELS  # noqa: E402

SPANDREL_VERSION = "0.4.2"
GPUS = ("T4", "L4", "A100", "G4", "H100")
MIN_BALANCE = 2.0                            # 余额低于这个数就不开机
EXIT_NO_CREDIT = 3
SR_VERSION = 2           # 超分处理方式变了就加一，旧的超分结果不再复用（2：加了低频颜色校正）
REMOTE_JOB = Path(__file__).resolve().parent / "remote" / "colab_sr_job.py"

POLL_EVERY = 10          # 秒，查一次 Colab 上任务的进度
POLL_FAILS = 6           # 连续查不到这么多次就放弃（网络断了）
NEW_TIMEOUT = 300        # 秒，申请一台 GPU 机器最多等多久，等不到换下一种卡
MARK = "@@VC-SR@@"

# 在 Colab 内核里执行：后台启动任务（和内核连接脱钩，连接断了任务照跑），输出写 job.log，结束写 job.rc
LAUNCH = """import subprocess, sys
log = open("/content/job.log", "w")
subprocess.Popen(["bash", "-c", '"$0" "$@"; echo $? > /content/job.rc.tmp && mv /content/job.rc.tmp /content/job.rc',
                  sys.executable, *{args}], stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
print("started")
"""
# 查进度：打印 job.log 从 offset 起的新内容，最后一行是 标记 + 新 offset + 退出码（没结束时为空）
POLL = """import os
rc = open("/content/job.rc").read().strip() if os.path.exists("/content/job.rc") else ""
s = open("/content/job.log", encoding="utf-8", errors="replace").read()   # 先读 rc 再读日志，结束时不漏最后几行
print(s[{offset}:], end="")
print("\\n{mark}", len(s), rc)
"""
# colab upload/download 一次把整个文件编成 base64 用一个请求发，几百 MB 会超时（2026-12-13 实测 264 MB 连续失败），
# 所以大文件切成 PART 字节一块逐块传，到另一头拼回去，再用 sha256 核对
PART = 16 * 1024 * 1024
# Colab 上把 {dst}.partNNNN 按顺序拼成 {dst}
CONCAT = """import glob, hashlib
parts = sorted(glob.glob({dst!r} + ".part*"))
h, size = hashlib.sha256(), 0
with open({dst!r}, "wb") as o:
    for p in parts:
        b = open(p, "rb").read()
        h.update(b)
        o.write(b)
        size += len(b)
print("{mark}", len(parts), size, h.hexdigest())
"""
# Colab 上把 {src} 切成 {src}.partNNNN
SPLIT = """import hashlib, os
h, n = hashlib.sha256(), 0
with open({src!r}, "rb") as f:
    while True:
        b = f.read({part})
        if not b:
            break
        h.update(b)
        open({src!r} + f".part{{n:04d}}", "wb").write(b)
        n += 1
print("{mark}", n, os.path.getsize({src!r}), h.hexdigest())
"""


def colab_bin() -> str:
    p = shutil.which("colab") or str(Path.home() / ".local/bin/colab")
    if not Path(p).exists():
        die("没装 Colab CLI：uv tool install google-colab-cli。装好后请用户本人在终端运行 colab usage 登录一次")
    return p


def colab(*args: str, code: str = "", capture: bool = False, timeout: float = 600) -> subprocess.CompletedProcess:
    """调用 colab 命令。stdin 只给 code（默认空），没登录时会直接失败，不会卡在等授权码。
    超时（colab 连接断了有时会卡住不退出）按失败处理，返回码 124。"""
    try:
        return subprocess.run([colab_bin(), *args], input=code, text=True, capture_output=capture, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        out = e.stdout.decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        return subprocess.CompletedProcess(args, 124, out, f"colab {args[0]} 超过 {timeout:.0f} 秒没结束")


def run_step(label: str, *args: str, timeout: float = 600, tries: int = 2, quiet: bool = False) -> None:
    """上传、安装、下载这类重来也无妨的步骤：失败就重试。quiet 时不打印 colab 自己的输出。"""
    for n in range(tries):
        if not quiet:
            print(f"· {label}…", flush=True)
        r = colab(*args, timeout=timeout, capture=quiet)
        if r.returncode == 0:
            return
        msg = ((r.stderr or "") + (r.stdout or "")).strip()[-200:] if quiet else ""
        print(f"! {label}失败（{r.returncode}）{'，重试' if n + 1 < tries else ''} {msg}", file=sys.stderr)
    die(f"Colab 上「{label}」失败，见上面的输出")


def remote_py(session: str, code: str, label: str, tries: int = 3) -> list[str]:
    """在 Colab 内核里跑一小段代码（可重复执行），返回标记行后面的字段。"""
    for n in range(tries):
        r = colab("exec", "-s", session, code=code, capture=True, timeout=300)
        out = r.stdout or ""
        if r.returncode == 0 and MARK in out:
            return out.rpartition(MARK)[2].split()
        print(f"! {label}失败（{r.returncode}）{'，重试' if n + 1 < tries else ''}", file=sys.stderr)
    die(f"Colab 上「{label}」失败：{((r.stderr or '') + out).strip()[-300:]}")


def part_timeout(nbytes: int) -> float:
    return 120 + nbytes / 1e6 * 2   # 按最慢每秒 0.5 MB 估


def upload_file(session: str, local: Path, remote: str, tmp: Path) -> None:
    """分块上传 local 到 Colab 的 remote，拼好后核对大小和 sha256。"""
    size, digest = local.stat().st_size, sha256(local)
    pdir = tmp / "up"
    pdir.mkdir(exist_ok=True)
    parts = []
    with open(local, "rb") as f:
        while chunk := f.read(PART):
            p = pdir / f"{len(parts):04d}"
            p.write_bytes(chunk)
            parts.append(p)
    print(f"· 上传 {size / 1e6:.0f} MB，分 {len(parts)} 块…", flush=True)
    for i, p in enumerate(parts):
        run_step(f"上传第 {i + 1}/{len(parts)} 块", "upload", "-s", session, str(p), f"{remote}.part{i:04d}",
                 timeout=part_timeout(p.stat().st_size), tries=3, quiet=True)
        p.unlink()
    n, rsize, rdigest = remote_py(session, CONCAT.format(dst=remote, mark=MARK), "在 Colab 上拼文件")
    if (int(n), int(rsize), rdigest) != (len(parts), size, digest):
        die(f"上传后的文件和本机不一致（{n} 块 {rsize} 字节），停下")


def download_file(session: str, remote: str, local: Path, tmp: Path) -> None:
    """在 Colab 上把 remote 切块，逐块下载，在本机拼成 local，核对大小和 sha256。"""
    n, size, digest = remote_py(session, SPLIT.format(src=remote, part=PART, mark=MARK), "在 Colab 上切文件")
    n, size = int(n), int(size)
    print(f"· 下载 {size / 1e6:.0f} MB，分 {n} 块…", flush=True)
    pdir = tmp / "down"
    pdir.mkdir(exist_ok=True)
    with open(local, "wb") as o:
        for i in range(n):
            p = pdir / f"{i:04d}"
            run_step(f"下载第 {i + 1}/{n} 块", "download", "-s", session, f"{remote}.part{i:04d}", str(p),
                     timeout=part_timeout(PART), tries=3, quiet=True)
            o.write(p.read_bytes())
            p.unlink()
    if (local.stat().st_size, sha256(local)) != (size, digest):
        die("下载的文件和 Colab 上的不一致，停下")


def run_job(session: str, job: list[str], deadline_s: float) -> None:
    """后台启动超分任务，然后定时查进度，直到结束。查进度时连接断了就下次再查。"""
    print("· 启动超分…", flush=True)
    r = colab("exec", "-s", session, code=LAUNCH.format(args=repr(job)), capture=True, timeout=180)
    if r.returncode != 0 or "started" not in (r.stdout or ""):
        die(f"Colab 上启动超分失败：{((r.stderr or '') + (r.stdout or '')).strip()[-300:]}")
    offset, fails, t_end = 0, 0, time.time() + deadline_s
    while True:
        time.sleep(POLL_EVERY)
        r = colab("exec", "-s", session, code=POLL.format(offset=offset, mark=MARK), capture=True, timeout=120)
        out = r.stdout or ""
        if r.returncode != 0 or MARK not in out:
            fails += 1
            print(f"! 查进度失败（第 {fails} 次）", file=sys.stderr)
            if fails >= POLL_FAILS:
                die("连续查不到 Colab 上的进度，可能是网络断了")
        else:
            fails = 0
            body, _, tail = out.rpartition(MARK)
            print(body.rstrip("\n") + ("\n" if body.strip() else ""), end="", flush=True)
            parts = tail.split()
            offset = int(parts[0])
            if len(parts) > 1:
                if parts[1] != "0":
                    die(f"Colab 上的超分任务失败（退出码 {parts[1]}），见上面的输出")
                return
        if time.time() > t_end:
            die(f"超分超过 {deadline_s / 60:.0f} 分钟还没结束，放弃")


def balance() -> tuple[float | None, float | None]:
    """返回 (余额, 当前每小时扣费)。"""
    r = colab("usage", capture=True)
    text = (r.stdout or "") + (r.stderr or "")
    if r.returncode != 0:
        if "authoriz" in text.lower():
            die("Colab CLI 没登录或授权过期：请用户本人在终端运行 colab usage 完成授权（授权码不要发到对话里）")
        die(f"colab usage 失败：{text.strip()[-300:]}")
    b = re.search(r"balance:\s*([\d.]+)", text)
    r8 = re.search(r"rate:\s*([\d.]+)\s*/\s*hr", text)
    return (float(b.group(1)) if b else None), (float(r8.group(1)) if r8 else None)


def find_cached(src: Path, digest: str, model: str, size: tuple[int, int]) -> Path | None:
    for meta in sorted(src.parent.glob(glob.escape(src.stem) + "_sr*.json")):
        m = load_json(meta, {}) or {}
        out = meta.with_suffix(".mkv")
        if (m.get("source_sha256") == digest and m.get("model") == model and m.get("size") == list(size)
                and m.get("version") == SR_VERSION and out.exists()):
            return out
    return None


def start_session(name: str, gpu: str) -> str:
    """开机；指定的卡分不到时依次试 T4、L4。返回实际用的卡。"""
    for g in dict.fromkeys([gpu, "T4", "L4"]):
        print(f"· 申请 Colab {g} 机器…（最多等 {NEW_TIMEOUT // 60} 分钟）", flush=True)
        r = colab("new", "-s", name, "--gpu", g, capture=True, timeout=NEW_TIMEOUT)
        if r.returncode == 0:
            print(f"· Colab 机器 {name} 已开（{g}）。中途被打断的话请手动关机：colab stop -s {name}")
            return g
        print(f"! 分不到 {g}：{((r.stderr or '') + (r.stdout or '')).strip()[-200:]}", file=sys.stderr)
        colab("stop", "-s", name, capture=True, timeout=120)   # 等超时被打断时，服务器上可能已经开了一半
    die("Colab 分不到 GPU（额度或排队）。稍后再试，或者先不加 --sr，用 lanczos 交付")


def count_frames(path: Path) -> tuple[int, int, int]:
    """(宽, 高, 帧数)"""
    r = subprocess.run([need("ffprobe"), "-v", "error", "-count_packets", "-select_streams", "v:0",
                        "-show_entries", "stream=width,height,nb_read_packets", "-of", "json", str(path)],
                       capture_output=True, text=True)
    if r.returncode != 0:
        return 0, 0, 0
    s = json.loads(r.stdout)["streams"][0]
    return int(s["width"]), int(s["height"]), int(s.get("nb_read_packets") or 0)


def upscale(src: str | Path, rgb_filter: str, frames: int, size: tuple[int, int],
            model: str = "animevideov3", gpu: str = "T4") -> Path:
    """把 src 超分到 size，返回本机上的 RGB 无损结果。rgb_filter 是 post.py 的 to_rgb_filter()，
    决定按哪个矩阵把 YUV 解成 RGB；上传的已经是 RGB，Colab 那边不再做颜色转换。"""
    if model not in MODELS:
        die(f"不认识的超分模型 {model}，可选：{', '.join(MODELS)}")
    if gpu not in GPUS:
        die(f"不认识的 GPU {gpu}，可选：{', '.join(GPUS)}")
    src = Path(src).resolve()
    digest = sha256(src)
    hit = find_cached(src, digest, model, size)
    if hit:
        print(f"✓ 复用已有超分结果 {rel(hit)}（输入、模型、尺寸都没变，不再花积分）")
        return hit

    bal, _ = balance()
    if bal is not None and bal < MIN_BALANCE:
        die(f"Colab 积分只剩 {bal}，不够跑超分。不要充值：先去掉 --sr 用 lanczos 交付", EXIT_NO_CREDIT)
    out = versioned(src.parent / f"{src.stem}_sr{size[0]}x{size[1]}.mkv")
    session = f"vc-sr-{os.getpid()}"

    with tempfile.TemporaryDirectory(prefix="vc-sr-") as tmp:
        tmp = Path(tmp)
        transport = tmp / "in.mkv"
        subprocess.run([need("ffmpeg"), "-v", "error", "-y", "-i", str(src), "-map", "0:v:0", "-vf", rgb_filter,
                        "-fps_mode", "passthrough", "-c:v", "libx264rgb", "-qp", "0", "-preset", "medium",
                        "-pix_fmt", "rgb24", str(transport)], check=True)

        used = start_session(session, gpu)
        t0 = time.time()
        rate = None
        part = tmp / "out.mkv"
        try:
            _, rate = balance()
            job = ["/content/colab_sr_job.py", "/content/in.mkv", "/content/out.mkv",
                   "--size", f"{size[0]}x{size[1]}", "--frames", str(frames), "--model", model]
            upload_file(session, transport, "/content/in.mkv", tmp)
            transport.unlink()
            run_step("上传任务脚本", "upload", "-s", session, str(REMOTE_JOB), "/content/colab_sr_job.py", timeout=120)
            run_step("安装 spandrel", "install", "-s", session, f"spandrel=={SPANDREL_VERSION}", timeout=600)
            # 超时按每秒 0.5 帧估，宁宽勿紧；只为防止卡死时一直扣积分
            run_job(session, job, deadline_s=600 + frames * 2)
            download_file(session, "/content/out.mkv", part, tmp)
        finally:
            minutes = (time.time() - t0) / 60
            if not any(colab("stop", "-s", session, capture=True, timeout=180).returncode == 0 for _ in range(2)):
                print(f"! 关机失败，会一直扣积分。请马上手动运行：colab stop -s {session}", file=sys.stderr)
            else:
                print(f"· Colab 机器已关（用了 {minutes:.1f} 分钟）")

        w, h, n = count_frames(part)
        if (w, h, n) != (size[0], size[1], frames):
            die(f"超分结果不对：{w}×{h} {n} 帧，应为 {size[0]}×{size[1]} {frames} 帧")
        shutil.move(str(part), out)

    cost = round(rate * minutes / 60, 2) if rate else None
    save_json(out.with_suffix(".json"), {
        "source": rel(src), "source_sha256": digest, "model": model, "size": list(size), "frames": frames,
        "version": SR_VERSION, "weights_sha256": MODELS[model].sha256, "spandrel_version": SPANDREL_VERSION,
        "gpu": used, "time": now(), "minutes": round(minutes, 1), "rate_per_hr": rate,
        "est_units": cost, "balance_before": bal,
    })
    cost_text = f"约 {cost} 积分" if cost is not None else "积分未知"
    print(f"✓ 超分结果 {rel(out)}：Colab {used} 用了 {minutes:.1f} 分钟，{cost_text}"
          f"（开始前余额 {bal}；扣费可能延后才显示）")
    film = find_film_dir(src)
    if film:
        log_decision(film, f"AI 超分：{rel(src)} → {rel(out)}，模型 {model}，Colab {used} 用了 {minutes:.1f} 分钟，"
                           f"{cost_text}（Colab 计算单元，开始前余额 {bal}）")
    return out
