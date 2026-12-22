"""临时合成分段音频，用采样点和解码结果核验导入及混音。"""
import contextlib
import io
import shutil
import subprocess
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import post
from common import load_json, save_json


def run_post(*args):
    with patch.object(sys, "argv", ["post.py", *map(str, args)]):
        post.main()


def write_audio(path, pcm, rate=48000):
    with wave.open(str(path), "wb") as w:
        w.setparams((2, 2, rate, 0, "NONE", ""))
        w.writeframes(pcm.astype("<i2").tobytes())


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "同期声测试需要 ffmpeg 和 ffprobe")
class AudioTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.src = self.root / "src.mkv"
        self.clip = self.root / "clip.mkv"
        self.wav = self.clip.with_suffix(".wav")
        # 一秒画面，前三个 1/4 秒各有一段不同强度的声音，最后 1/4 秒无音频。
        levels = np.repeat([1000, 2000, 3000], 12000)
        signal = np.rint(levels * np.sin(2 * np.pi * 440 * np.arange(36000) / 48000)).astype("<i2")
        self.pcm = np.column_stack((signal, -signal))
        audio = self.root / "source.wav"
        write_audio(audio, self.pcm)
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=96x54:r=24:d=1",
                        "-i", str(audio), "-c:v", "ffv1", "-c:a", "pcm_s16le", str(self.src)], check=True)

    def ingest(self, *args):
        run_post("ingest", self.src, "-o", self.clip, *args)
        with wave.open(str(self.wav), "rb") as w:
            self.assertEqual((w.getframerate(), w.getsampwidth(), w.getnchannels()), (48000, 2, 2))
            n = w.getnframes()
            self.assertEqual(n, post.vinfo(self.clip)["frames"] * 2000)
            return np.frombuffer(w.readframes(n), dtype="<i2").reshape(-1, 2)

    def test_trim_and_single_frame_hold_use_exact_samples(self):
        pcm = self.ingest("--start", "0.25", "--end", "0.75", "--hold-start", str(1 / 24))
        self.assertEqual(len(pcm), 26000)
        self.assertFalse(pcm[:2000].any())
        np.testing.assert_array_equal(pcm[2000:], self.pcm[12000:])

    def test_drop_first_frame_preserves_exact_audio_start_in_mkv(self):
        pcm = self.ingest("--drop-first", "1", "--end", "0.5")
        np.testing.assert_array_equal(pcm, self.pcm[2000:24000])

    def test_freeze_keeps_sound_then_pads_short_track(self):
        pcm = self.ingest("--freeze-from", "0.25")
        np.testing.assert_array_equal(pcm[:36000], self.pcm)
        self.assertFalse(pcm[36000:].any())

    def test_trim_past_end_of_audio_is_silent(self):
        pcm = self.ingest("--start", "0.75")
        self.assertEqual(len(pcm), 12000)
        self.assertFalse(pcm.any())

    def test_speed_change_does_not_attach_stale_wav(self):
        self.wav.write_bytes(b"existing audio")
        run_post("ingest", self.src, "-o", self.clip, "--speed", "2")
        self.assertEqual(self.wav.read_bytes(), b"existing audio")
        self.assertEqual(post.vinfo(self.root / "clip_v2.mkv")["frames"], 12)
        self.assertFalse((self.root / "clip_v2.wav").exists())

    def test_edl_and_added_track_mix_at_different_offsets(self):
        # 第一镜无声，第二镜同期声在第 6 帧进入，另加一段延迟 1/8 秒的单独音轨。
        first = self.root / "first.mkv"
        run_post("ingest", self.src, "-o", first, "--speed", "2", "--end", "0.5")
        self.ingest("--end", "0.5")
        timeline = self.root / "timeline.json"
        save_json(timeline, {"clips": [{"file": first.name}, {"file": self.clip.name}]})
        rough = self.root / "rough.mkv"
        run_post("assemble", timeline, "-o", rough)
        entries = load_json(rough.with_suffix(".edl.json"))["clips"]
        self.assertIsNone(entries[0]["audio"])
        self.assertEqual(entries[1]["out_start"], 6)
        extra = self.root / "extra.wav"
        t = np.arange(2400) / 24000
        write_audio(extra, np.column_stack((6000 * np.sin(2 * np.pi * 440 * t), np.zeros_like(t))), 24000)
        final = self.root / "mixed.mp4"
        run_post("deliver", rough, "-o", final, "--size", "192x108", "--clip-audio", "--add", f"{extra}@0.125:-3")
        info = post.vinfo(final)
        self.assertTrue(info["has_audio"])
        self.assertEqual(info["frames"], 18)
        raw = subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(final), "-vn", "-f", "s16le", "-"])
        pcm = np.frombuffer(raw, dtype="<i2").reshape(-1, 2).astype(float)
        self.assertLess(abs(len(pcm) - 36000), 1024)  # AAC 尾包可能填充
        self.assertLess(np.abs(pcm[:5000]).max(), 20)
        self.assertGreater(np.abs(pcm[6800:9800, 0]).mean(), 1000)
        self.assertLess(np.abs(pcm[6800:9800, 1]).mean(), 50)
        self.assertGreater(np.abs(pcm[13000:16000, 1]).mean(), 300)
