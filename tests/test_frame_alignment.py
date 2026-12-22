"""用合成像素验证自动贴回与版本文件命名，不读取片内素材。"""
import contextlib
import io
import sys
import tempfile
import unittest
import warnings
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import frames
from common import versioned


class FrameTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.stdout = self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.enterContext(warnings.catch_warnings())
        warnings.simplefilter("error", RuntimeWarning)

    def paste(self, base, edit, box, *extra):
        src, mod, dst = [self.folder / name for name in ("base.png", "edit.png", "out.png")]
        base.save(src)
        edit.save(mod)
        argv = ["frames.py", "paste", str(src), str(mod), "--box", box, "--feather", "0", "-o", str(dst), *extra]
        with patch.object(sys, "argv", argv):
            frames.main()
        with Image.open(dst) as out:
            return out.copy()

    def test_full_frame_box_has_no_alignment_samples(self):
        base = Image.new("RGB", (161, 91), "white")
        edit = Image.new("RGB", base.size, "black")
        edit.putpixel((44, 38), (255, 0, 0))
        out = self.paste(base, edit, "0,0,100%,100%")
        np.testing.assert_array_equal(out, edit)
        self.assertNotIn("nan", self.stdout.getvalue().lower())
        self.assertIn("保持原位", self.stdout.getvalue())

    def test_flat_background_local_box_does_not_move_subject(self):
        base = Image.new("RGB", (1280, 720), "white")
        ImageDraw.Draw(base).rectangle((625, 345, 655, 375), fill="black")
        self.assertEqual(frames.estimate_shift(base, base, (590, 320, 100, 80)), (0, 0, 0, 0))
        edit = Image.new("RGB", base.size, "#fafafa")
        ImageDraw.Draw(edit).rectangle((625, 345, 655, 375), fill="red")
        out = self.paste(base, edit, "590,320,100,80")
        self.assertEqual(out.getpixel((0, 0)), (255, 255, 255))
        self.assertEqual(out.getpixel((625, 345)), (255, 0, 0))
        self.assertEqual(out.getpixel((655, 375)), (255, 0, 0))
        self.assertEqual(out.getpixel((624, 345)), (250, 250, 250))

    def test_periodic_texture_with_tied_minima_keeps_origin(self):
        stripes = np.tile(np.array([0, 0, 255, 255], dtype=np.uint8), (64, 16))
        a, b = Image.fromarray(stripes), Image.fromarray(np.roll(stripes, 2, axis=1))
        dx, dy, err, err0 = frames.estimate_shift(a, b)
        self.assertEqual((dx, dy, err), (0, 0, err0))

    def test_textured_translations_align_and_respect_radius(self):
        base = Image.fromarray(np.random.default_rng(12).integers(0, 256, (96, 168, 3), dtype=np.uint8))
        for x, y in [(4, -6), (-5, 3), (1, 1), (12, -12)]:
            with self.subTest(offset=(x, y)):
                edit = frames.shift_image(base, x, y)
                dx, dy, err, err0 = frames.estimate_shift(base, edit, (50, 30, 30, 30))
                self.assertEqual((dx, dy), (-x, -y))
                self.assertEqual(err, 0)
                self.assertGreater(err0, err)
                self.assertEqual(frames.estimate_shift(base, edit, radius=0)[:2], (0, 0))
        tiny = Image.new("RGB", (3, 2), "black")
        tiny.putpixel((1, 1), (255, 255, 255))
        self.assertTrue(np.isfinite(frames.estimate_shift(tiny, frames.shift_image(tiny, 1, 0))).all())

    def test_no_align_preserves_explicit_manual_choice(self):
        base = Image.fromarray(np.random.default_rng(7).integers(0, 256, (90, 160, 3), dtype=np.uint8))
        edit = frames.shift_image(base, 6, 2)
        out = self.paste(base, edit, "60,30,30,30", "--no-align")
        self.assertEqual(out.getpixel((66, 32)), base.getpixel((60, 30)))
        self.assertIn("--no-align", self.stdout.getvalue())

    def test_single_pixel_box_and_existing_mask_are_preserved(self):
        base = Image.new("RGB", (16, 16), "black")
        edit = Image.new("RGB", base.size, "white")
        existing = self.folder / "out_mask.png"
        base.save(existing)
        for use_mask in (False, True):
            with self.subTest(external_mask=use_mask):
                extra = ["--mask", str(self.folder / "edit.png")] if use_mask else []
                out = self.paste(base, edit, "3,4,1,1", *extra)
                self.assertEqual(out.getbbox(), (3, 4, 4, 5))
                (self.folder / "out.png").rename(self.folder / f"result_{use_mask}.png")
        with Image.open(existing) as old:
            self.assertIsNone(old.getbbox())
        self.assertTrue((self.folder / "out_mask_v3.png").is_file())

    def test_box_clips_partial_overlap_and_rejects_empty_or_nonfinite_input(self):
        self.assertEqual(frames.parse_box("-10%,25%,30%,100%", 100, 40), (0, 10, 20, 30))
        for box in ("8,0,2,2", "-4,0,2,2", "0,0,1,0", "1,1,-1,1", "0,nan,1,1", "a,b,c,d", "0,0,1,inf"):
            with self.subTest(box=box), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                frames.parse_box(box, 8, 8)

    def process(self, command, color, *args):
        src, dst = self.folder / "source.png", self.folder / "output.png"
        im = Image.new("RGB", (12, 8), color)
        if command == "clean":
            im.paste("white", (0, 0, 2, 8))
        im.save(src)
        with patch.object(sys, "argv", ["frames.py", command, str(src), "-o", str(dst), *args]):
            frames.main()
        with Image.open(dst) as out:
            return out.copy()

    def test_clean_flush_to_left_samples_only_available_side(self):
        out = self.process("clean", "red", "--box", "0,0,2,100%")
        np.testing.assert_array_equal(out, Image.new("RGB", (12, 8), "red"))

    def test_clean_stops_when_sampling_is_impossible(self):
        for args in [("--box", "0,0,100%,1"), ("--box", "0,1,4,6", "--side", "left"),
                     ("--box", "10,0,2,2", "--side", "right"), ("--box", "3,2,2,2", "--sample", "0")]:
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                self.process("clean", "red", *args)
        self.assertFalse((self.folder / "output.png").exists())

    def test_key_edge_without_a_boundary_keeps_opaque_subject(self):
        out = self.process("key", "green", "--edge")
        self.assertEqual(out.getpixel((4, 4)), (0, 128, 0, 255))

    def test_key_edge_without_solid_pixels_preserves_transparency(self):
        # 与底色相距 105，恰在默认阈值 60 和 150 的中点。
        out = self.process("key", "#FF0096", "--edge")
        self.assertEqual(out.getpixel((4, 4)), (255, 0, 45, 128))
        self.assertIn("跳过 --edge", self.stdout.getvalue())

    def test_key_empty_samples_and_invalid_parameters_fail_without_output(self):
        for color, args in [("#FF00FF", ["--edge"]), ("#FF0096", ["--match", "#010203"]),
                            ("blue", ["--tol", "0"]), ("blue", ["--tol", "nan"]),
                            ("blue", ["--shrink", "-1"]), ("blue", ["--color", "#BAD"])]:
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                self.process("key", color, *args)
        self.assertFalse((self.folder / "output.png").exists())


class VersionTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_existing_and_missing_versions_never_backfill_gaps(self):
        for name in ["shot.png", "shot_v3.png", "shot_v10.png", "shot_v99.jpg", "shot_v11_mask.png"]:
            (self.folder / name).touch()
        for name in ["shot.png", "shot_v3.png", "shot_v2.png", "shot_v10.png"]:
            self.assertEqual(versioned(self.folder / name).name, "shot_v11.png")
        self.assertEqual(versioned(self.folder / "shot_v12.png").name, "shot_v12.png")
        self.assertEqual(versioned(self.folder / "shot.jpg").name, "shot.jpg")
        self.assertFalse((self.folder / "shot_v11.png").exists())

    def test_primary_file_and_literal_punctuation(self):
        path = self.folder / "设定.[A]+.png"
        self.assertEqual(versioned(path), path)
        path.write_bytes(b"old")
        self.assertEqual(versioned(path).name, "设定.[A]+_v2.png")
        (self.folder / "设定.[A]+_v4.png").touch()
        self.assertEqual(versioned(path).name, "设定.[A]+_v5.png")
        self.assertEqual(path.read_bytes(), b"old")
        report = self.folder / "角色审核_v1.md"
        report.touch()
        self.assertEqual(versioned(report).name, "角色审核_v2.md")


if __name__ == "__main__":
    unittest.main()
