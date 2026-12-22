"""用短乐谱检查本地合成、卡点与 WAV 波形预览，不使用项目音轨。"""
import contextlib
import io
import math
import sys
import tempfile
import unittest
import warnings
import wave
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import music
from common import save_json


class MusicTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.stdout = self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.enterContext(contextlib.redirect_stderr(io.StringIO()))
        self.enterContext(warnings.catch_warnings())
        warnings.simplefilter("error", RuntimeWarning)
        self.score = {"bpm": 120, "length_sec": 1.25, "chords": ["C G7"],
                      "melody": ["r:0.5 A4:1.5 C5+E5:2"], "layers": {"musicbox": [0, 1]},
                      "mix": {"reverb": 0}, "fade_out": [1, 1.2]}

    def invoke(self, command, *args):
        path = self.root / "score.json"
        save_json(path, self.score)
        with patch.object(sys, "argv", ["music.py", command, str(path), *map(str, args)]):
            music.main()

    def test_pitch_chord_and_invalid_notes(self):
        self.assertEqual(music.freq(music.note_midi("A4")), 440)
        self.assertEqual(music.note_midi("Bb3"), music.note_midi("A#3"))
        self.assertEqual(music.parse_chord("F#m7"), (6, [0, 3, 7, 10]))
        for func, value in [(music.note_midi, "H5"), (music.parse_chord, "Cunknown")]:
            with self.assertRaises(SystemExit):
                func(value)

    def test_render_pitch_rest_fade_and_peak(self):
        pcm, info = music.render(self.score)
        self.assertEqual(pcm.shape, (60000, 2))
        self.assertEqual((info["bar_sec"], info["bars"]), (2, 1))
        self.assertTrue(math.isfinite(info["rms_db"]))
        self.assertFalse(pcm[:12000].any())
        self.assertFalse(pcm[57600:].any())
        self.assertAlmostEqual(np.abs(pcm).max(), 10 ** (-1 / 20))
        # 0.25–0.75 秒为 A4 单音，半秒窗口的频率间隔为 2 Hz。
        spectrum = np.abs(np.fft.rfft(pcm[12000:36000, 0]))
        self.assertEqual(spectrum.argmax() * 2, 440)

    def test_layer_mix_and_reverb_are_finite(self):
        self.score.update(layers={name: [0, 1] for name in ("pad", "strings", "bass", "arp", "lead")},
                          lead=["A4:4"], sparkles=[0.1], mix={"reverb": 0.2}, dynamics={"0": -3})
        pcm, _ = music.render(self.score)
        self.assertTrue(np.isfinite(pcm).all())
        self.assertGreater(np.std(pcm[:, 0] - pcm[:, 1]), 0)

    def test_bar_markers_on_and_between_beats(self):
        self.score.update(bpm=100, beats_per_bar=3, chords=["C", "F", "G"],
                          markers={"切点": 3.6, "半拍": 2.1})
        self.invoke("bars")
        report = self.stdout.getvalue()
        self.assertIn("1.80s  F", report)
        self.assertIn("切点」 3.60s（第 3 小节第 1.00 拍）", report)
        self.assertIn("半拍」 2.10s（第 2 小节第 1.50 拍）", report)

    def test_short_wav_preview_and_existing_versions(self):
        self.score.update(length_sec=0.02, melody=["A4:4"])
        wav, png = self.root / "score.wav", self.root / "views" / "wave.png"
        wav.write_bytes(b"original")
        self.invoke("render", "-o", wav, "--preview", png)
        self.assertEqual(wav.read_bytes(), b"original")
        with wave.open(str(self.root / "score_v2.wav"), "rb") as f:
            self.assertEqual((f.getnframes(), f.getframerate(), f.getnchannels(), f.getsampwidth()),
                             (960, 48000, 2, 2))
        with Image.open(png) as im:
            self.assertEqual(im.size, (1600, 420))
            im.verify()

    def test_invalid_timing_stops_before_writing(self):
        for name, value in [("length_sec", 0), ("length_sec", float("nan")), ("bpm", 0),
                            ("bpm", float("inf")), ("beats_per_bar", -1)]:
            with self.subTest(name=name, value=value), patch.dict(self.score, {name: value}), \
                 self.assertRaises(SystemExit):
                self.invoke("render", "-o", self.root / "bad.wav")
        self.assertFalse((self.root / "bad.wav").exists())
