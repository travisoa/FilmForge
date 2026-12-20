"""离线演示。使用分镜色块做样片，只向独立的 output/ 子目录写入。"""
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


def run(*args):
    subprocess.run(args, cwd=ROOT, check=True)


def script(name, *args):
    run(sys.executable, ROOT / "scripts" / f"{name}.py", *args)


def main():
    output = ROOT / "output"
    output.mkdir(exist_ok=True)
    demo = Path(tempfile.mkdtemp(prefix="offline-", dir=output))
    print(f"示例目录 {demo}", flush=True)
    post = demo / "05_post"
    post.mkdir()
    shutil.copyfile(HERE / "film.example.json", demo / "film.json")
    shutil.copyfile(HERE / "timeline.json", post / "timeline.json")
    script("film", "add-shots", demo, "S01-S02")
    script("film", "status", demo)
    script("video_gen", "quote", demo / "04_shots/S01", "--duration", "4")

    # 两张构图草图各停留 52 帧，叠化重合 8 帧，成片 96 帧。
    script("sketch", HERE / "sketch.json", "-o", demo / "sketches", "--cols", "2")
    for shot in ("S01", "S02"):
        run("ffmpeg", "-v", "error", "-n", "-loop", "1", "-framerate", "24",
            "-i", demo / "sketches" / f"{shot}.png", "-frames:v", "52",
            "-vf", "scale=640:360", "-c:v", "ffv1", "-pix_fmt", "bgr0", post / f"{shot}.mkv")
    script("post", "assemble", post / "timeline.json", "-o", post / "cut.mkv")
    script("music", "render", HERE / "score.json", "-o", post / "score.wav")
    video = demo / "demo.mp4"
    script("post", "deliver", post / "cut.mkv", "-o", video, "--size", "1280x720",
           "--add", f"{(post / 'score.wav').relative_to(ROOT)}@0:-6")
    script("post", "probe", video)
    script("post", "frames", video, "-o", demo / "cuts", "--edl", post / "cut.edl.json", "--sheet")

    streams = json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-count_frames", "-show_streams", "-of", "json", video
    ]))["streams"]
    v = next(s for s in streams if s["codec_type"] == "video")
    a = next(s for s in streams if s["codec_type"] == "audio")
    if (v["nb_read_frames"], v["avg_frame_rate"], v["color_space"], a["sample_rate"]) != (
        "96", "24/1", "bt709", "48000"
    ):
        raise ValueError("示例输出的帧数、帧率、色彩标记或音频采样率不符")
    print(f"离线示例通过，播放文件 {video}")


if __name__ == "__main__":
    main()
