"""用临时影片验证画幅、离线命令与本地 FFmpeg 管线。"""
import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PIL import Image

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import frames
import post
import sketch
from common import frame_size, load_json, save_json


def invoke(module, *args):
    with patch.object(sys, "argv", [module.__file__, *map(str, args)]):
        module.main()


class AspectTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.film = self.root / "film"
        self.film.mkdir()
        self.source = self.root / "source.png"
        Image.new("RGB", (160, 160), "blue").save(self.source)
        self.stdout = self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.enterContext(contextlib.redirect_stderr(io.StringIO()))

    def test_six_ratios_follow_film_from_fit_to_delivery(self):
        for ratio, video, final in [
            ("16:9", (1280, 720), (1920, 1080)), ("9:16", (720, 1280), (1080, 1920)),
            ("4:3", (1112, 834), (1664, 1248)), ("3:4", (834, 1112), (1248, 1664)),
            ("1:1", (960, 960), (1440, 1440)), ("21:9", (1470, 630), (2206, 946)),
        ]:
            with self.subTest(ratio=ratio):
                save_json(self.film / "film.json", {"ratio": ratio})
                out = self.film / "04_shots" / (ratio.replace(":", "_") + ".png")
                invoke(frames, "fit", self.source, "-o", out)
                with Image.open(out) as im:
                    self.assertEqual(im.size, video)
                    self.assertEqual(frame_size(im.width / im.height, "1080p"), final)
                invoke(frames, "check", out)
        self.assertNotIn("←", self.stdout.getvalue())

    def test_standalone_default_and_explicit_override(self):
        save_json(self.film / "film.json", {"ratio": "9:16"})
        for dest, options, expected in [
            (self.root / "default.png", [], (1280, 720)),
            (self.root / "size.png", ["--size", "90x160"], (90, 160)),
            (self.film / "ratio.png", ["--ratio", "1:1"], (960, 960)),
            (self.film / "crop.png", ["--size", ""], (90, 160)),
            (self.film / "small.png", ["--ratio", "4:3", "--size", "80x60"], (80, 60)),
        ]:
            invoke(frames, "fit", self.source, "-o", dest, *options)
            with Image.open(dest) as im:
                self.assertEqual(im.size, expected)
        invoke(frames, "check", self.film / "ratio.png")
        self.assertIn("← 不是 9:16", self.stdout.getvalue())
        invoke(frames, "check", self.source, "--ratio", "4:3")
        self.assertIn("← 不是 4:3", self.stdout.getvalue())

    def test_malformed_or_inconsistent_dimensions_stop_before_writing(self):
        out = self.film / "bad.png"
        for args in [("--size", "0x100"), ("--size", "1x2x3"), ("--ratio", "9:0"),
                     ("--ratio", "-9:16"), ("--ratio", "9:16", "--size", "160x90")]:
            with self.subTest(args=args), self.assertRaises(SystemExit):
                invoke(frames, "fit", self.source, "-o", out, *args)
        self.assertFalse(out.exists())

    def test_portrait_sketch_and_both_contact_sheets(self):
        save_json(self.film / "film.json", {"ratio": "9:16"})
        spec = self.film / "sketch.json"
        save_json(spec, {"shots": [{"id": "S01", "items": [{"box": [10, 10, 10, 10], "color": "#FF0000"}]}]})
        invoke(sketch, spec, "--cols", "1")
        out = self.film / "sketches"
        with Image.open(out / "S01.png") as im:
            self.assertEqual(im.size, (1080, 1920))
            self.assertEqual(im.getpixel((162, 288)), (255, 0, 0))
        for name in ("总表.png", "总表_黑白.png"):
            with Image.open(out / name) as im:
                self.assertEqual(im.size, (660, round(640 * 16 / 9) + 20))
        invoke(sketch, spec, "--ratio", "1:1")
        with Image.open(out / "S01_v2.png") as im:
            self.assertEqual(im.size, (1440, 1440))

    def test_empty_or_invalid_timeline_stops_before_encoding(self):
        path = self.root / "timeline.json"
        out = self.root / "bad.mkv"
        for timeline in [{"clips": []}, {"clips": [{"file": "a.mkv"}], "size": [10, 0]}]:
            save_json(path, timeline)
            with patch.object(post, "vinfo") as probe, self.assertRaises(SystemExit):
                invoke(post, "assemble", path, "-o", out)
            probe.assert_not_called()
        self.assertFalse(out.exists())

    def test_no_ffmpeg_import_help_and_bars_still_work(self):
        def run(*args):
            return subprocess.run([sys.executable, "-B", *args], cwd=SCRIPTS, env={**os.environ, "PATH": ""},
                                  capture_output=True, text=True, timeout=15)

        for args in [("-c", "import post"), ("post.py", "-h"), ("post.py", "bars", "--bpm", "120")]:
            proc = run(*args)
            self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("每拍 0.500s", proc.stdout)
        proc = run("post.py", "probe", "missing.mp4")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("缺少命令 ffprobe", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)

    def test_delivery_checks_local_requirements_before_remote_sr(self):
        with patch.object(post, "vinfo", return_value={"w": 90, "h": 160}), \
             patch.object(shutil, "which", return_value=None), patch("colab_sr.upscale") as upscale:
            for args, code in [([], 1), (["--size", "81x144"], 2)]:
                with self.assertRaises(SystemExit) as exc:
                    invoke(post, "deliver", "in.mkv", "-o", self.root / "out.mp4", "--sr", *args)
                self.assertEqual(exc.exception.code, code)
            upscale.assert_not_called()

    def test_portrait_sr_uses_same_dimensions_as_local_delivery(self):
        info = {"w": 720, "h": 1280, "frames": 48, "pix_fmt": "rgb24"}
        with patch.object(post, "vinfo", return_value=info), patch.object(post, "need", return_value="ffmpeg"), \
             patch("colab_sr.upscale", side_effect=SystemExit(3)) as upscale, self.assertRaises(SystemExit):
            invoke(post, "deliver", "in.mkv", "-o", self.root / "out.mp4", "--sr")
        self.assertEqual(upscale.call_args.args[3], (1080, 1920))


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "视频读写需要 ffmpeg 和 ffprobe")
class LocalVideoTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.source = self.root / "portrait.mkv"
        self.timeline = self.root / "timeline.json"
        self.rough = self.root / "rough.mkv"
        self.final = self.root / "final.mp4"
        self.pixels = np.full((160, 90, 3), [20, 180, 90], dtype=np.uint8)
        self.pixels[40:80, 15:45] = 255
        writer = post.Writer(self.source, 90, 160, Fraction(24))
        for _ in range(3):
            writer.write(self.pixels)
        writer.close()

    def test_ingest_grade_assemble_and_default_portrait_delivery(self):
        clip, graded = self.root / "clip.mkv", self.root / "grade.mkv"
        invoke(post, "ingest", self.source, "-o", clip, "--drop-first", 1)
        invoke(post, "grade", clip, "-o", graded)
        save_json(self.timeline, {"clips": [{"file": graded.name}]})
        invoke(post, "assemble", self.timeline, "-o", self.rough)
        self.assertEqual(load_json(self.rough.with_suffix(".edl.json"))["size"], [90, 160])
        rgb = list(post.read_frames(self.rough, post.vinfo(self.rough)))
        self.assertEqual(len(rgb), 2)
        np.testing.assert_array_equal(rgb[0], self.pixels)
        invoke(post, "deliver", self.rough, "-o", self.final)
        info = post.vinfo(self.final)
        self.assertEqual((info["w"], info["h"], info["frames"], info["color_space"]), (1080, 1920, 2, "bt709"))

    def test_custom_canvas_centers_picture_and_preserves_aspect(self):
        save_json(self.timeline, {"size": [160, 160], "clips": [{"file": self.source.name}]})
        invoke(post, "assemble", self.timeline, "-o", self.rough)
        first = list(post.read_frames(self.rough, post.vinfo(self.rough)))[0]
        np.testing.assert_array_equal(first[:, 35:125], self.pixels)
        self.assertFalse(first[:, :35].any() or first[:, 125:].any())
        invoke(post, "deliver", self.source, "--size", "160x160", "-o", self.final)
        info = post.vinfo(self.final)
        self.assertEqual((info["w"], info["h"]), (160, 160))
        decoded = list(post.read_frames(self.final, info))[0]
        self.assertLess(decoded[:, :20].max(), 10)
        self.assertGreater(decoded[60, 60].min(), 240)

    def test_original_landscape_timeline_and_default_delivery(self):
        landscape = self.root / "landscape.mkv"
        writer = post.Writer(landscape, 160, 90, Fraction(24))
        for _ in range(2):
            writer.write(self.pixels.transpose(1, 0, 2))
        writer.close()
        save_json(self.timeline, {"fps": 24, "size": [1280, 720], "clips": [
            {"file": landscape.name}, {"file": landscape.name, "in": {"type": "dissolve", "frames": 1}},
        ]})
        invoke(post, "assemble", self.timeline, "-o", self.rough)
        edl = load_json(self.rough.with_suffix(".edl.json"))
        self.assertEqual((edl["size"], len(edl["cuts"])), ([1280, 720], 1))
        invoke(post, "deliver", self.rough, "-o", self.final)
        info = post.vinfo(self.final)
        self.assertEqual((info["w"], info["h"], info["frames"], info["color_space"]), (1920, 1080, 3, "bt709"))
