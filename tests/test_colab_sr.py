"""离线测试 Colab 超分：用假的 colab 命令代替真机器，不花积分，不联网。ffmpeg 是真的。"""
import argparse
import contextlib
import hashlib
import io
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import colab_sr
import post
from common import save_json
from remote import colab_sr_job as job

FFMPEG = shutil.which("ffmpeg")


class WeightTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.fetch = self.enterContext(patch.object(job.urllib.request, "urlopen"))
        self.good = b"offline test model"
        self.name = "animevideov3"
        self.path = self.folder / (self.name + ".pth")
        self.spec = job.MODELS[self.name]._replace(sha256=hashlib.sha256(self.good).hexdigest())

    def test_validate_download_and_reuse_verified_cache(self):
        self.enterContext(patch.dict(job.MODELS, {self.name: self.spec}))
        self.fetch.return_value = io.BytesIO(self.good)
        self.assertEqual(job.verified_weights(self.name, self.folder), self.path)
        self.assertEqual(self.path.read_bytes(), self.good)
        self.assertEqual(job.verified_weights(self.name, self.folder), self.path)
        self.fetch.assert_called_once_with(self.spec.url, timeout=60)

    def test_bad_cache_replaced_only_after_successful_verification(self):
        self.enterContext(patch.dict(job.MODELS, {self.name: self.spec}))
        self.path.write_bytes(b"old")
        self.fetch.side_effect = [io.BytesIO(b"broken"), io.BytesIO(self.good)]
        with self.assertRaisesRegex(SystemExit, "SHA-256"):
            job.verified_weights(self.name, self.folder)
        self.assertEqual(self.path.read_bytes(), b"old")
        self.assertEqual(list(self.folder.iterdir()), [self.path])
        job.verified_weights(self.name, self.folder)
        self.assertEqual(self.path.read_bytes(), self.good)

    def test_interrupted_download_leaves_no_partial_weights(self):
        self.fetch.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            job.verified_weights(self.name, self.folder)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_both_pins_reject_unverified_data_before_loading(self):
        verify = job.verified_weights
        for name in job.MODELS:
            argv = ["colab_sr_job.py", "in.mkv", "out.mkv", "--size", "160x90", "--frames", "1", "--model", name]
            with self.subTest(name=name), patch.object(sys, "argv", argv), \
                 patch.object(job, "verified_weights", side_effect=lambda key: verify(key, self.folder)):
                self.fetch.return_value = io.BytesIO(b"bad")
                with self.assertRaisesRegex(SystemExit, "SHA-256"):
                    job.main()
                self.assertEqual(list(self.folder.iterdir()), [])

    def test_legacy_video_cache_does_not_require_new_gpu_session(self):
        src = self.folder / "clip.mkv"
        cached = self.folder / "clip_sr320x180.mkv"
        src.write_bytes(b"input")
        cached.write_bytes(b"prior local result")
        save_json(cached.with_suffix(".json"), {"version": 2, "model": self.name, "size": [320, 180],
                                                "source_sha256": colab_sr.sha256(src)})
        with patch.object(colab_sr, "colab", side_effect=AssertionError), contextlib.redirect_stdout(io.StringIO()):
            out = colab_sr.upscale(src, "format=rgb24", 12, (320, 180))
        self.assertEqual(out.resolve(), cached.resolve())
        self.fetch.assert_not_called()


def make_video(path: Path, size: str, frames: int, src: Path | None = None):
    inp = ["-i", str(src)] if src else ["-f", "lavfi", "-i", "testsrc2=size=160x90:rate=24"]
    subprocess.run([FFMPEG, "-v", "error", "-y", *inp, "-frames:v", str(frames), "-vf", f"scale={size}",
                    "-c:v", "ffv1", "-pix_fmt", "bgr0", "-metadata", "comment=vc-lossless-rgb", str(path)], check=True)


class FakeColab:
    """假的 Colab。self.vm 是假机器的 /content：upload/download 在本机和它之间拷文件；拼文件、切文件
    跑的是真的 CONCAT/SPLIT 代码（把 /content 换成 self.vm）；超分任务直接把预先做好的结果放成 out.mkv。
    polls：每次查进度依次返回的 (返回码, 退出码)；退出码为 "" 表示还没跑完，返回码非 0 表示连接断了。
    corrupt：上传的第一块被改坏一个字节（模拟传输出错）。"""

    def __init__(self, upscaled: Path, balance="10.00", fail=None, polls=((0, "0"),), corrupt=False):
        self.upscaled, self.balance, self.fail, self.corrupt = upscaled, balance, fail, corrupt
        self.polls = list(polls)
        self.calls, self.codes = [], []
        self.installed = []
        vm = tempfile.TemporaryDirectory()
        self._vm = vm   # 随对象一起清理
        self.vm = Path(vm.name)

    def path(self, remote: str) -> Path:
        assert remote.startswith("/content/"), remote
        return self.vm / remote[len("/content/"):]

    @staticmethod
    def kind(args, code):
        if args[0] != "exec":
            return args[0]
        if "Popen" in code:
            return "launch"
        if "glob.glob" in code:
            return "concat"
        if "getsize" in code:
            return "split"
        return "poll"

    def __call__(self, *args, code="", capture=False, timeout=600):
        name = self.kind(args, code)
        self.calls.append(name)
        self.codes.append(code)
        if name == self.fail:
            return subprocess.CompletedProcess(args, 1, "", "假装失败")
        rc, out = 0, ""
        if name == "usage":
            out = f"Current balance: {self.balance} compute units\nUsage rate: 2.73/hr\nActive assignments: 0\n"
        elif name == "install":
            self.installed.append(args[-1])
        elif name == "upload":
            dst = self.path(args[-1])
            shutil.copy(args[-2], dst)
            if self.corrupt and dst.name.endswith(".part0000"):
                b = bytearray(dst.read_bytes()); b[0] ^= 1; dst.write_bytes(bytes(b))
        elif name == "download":
            shutil.copy(self.path(args[-2]), args[-1])
        elif name in ("concat", "split"):
            r = subprocess.run([sys.executable, "-c", code.replace("/content", str(self.vm))],
                               capture_output=True, text=True)
            rc, out = r.returncode, r.stdout
        elif name == "launch":
            shutil.copy(self.upscaled, self.path("/content/out.mkv"))
            out = "started\n"
        elif name == "poll":
            rc, job_rc = self.polls.pop(0) if self.polls else (0, "0")
            out = "" if rc else f"  {len(self.codes)} 帧\n\n{colab_sr.MARK} {len(self.codes)} {job_rc}\n"
        return subprocess.CompletedProcess(args, rc, out, "")


@unittest.skipUnless(FFMPEG and shutil.which("ffprobe"), "本地视频夹具需要 ffmpeg 和 ffprobe")
class ColabSRTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()   # 统一临时路径，消除系统软链接差异
        save_json(self.root / "film.json", {"budget_yuan": 0})
        self.src = self.root / "05_post" / "粗剪.mkv"
        self.src.parent.mkdir()
        make_video(self.src, "160:90", 12)
        self.good = self.root / "up_good.mkv"
        make_video(self.good, "320:180", 12, src=self.src)
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.enterContext(contextlib.redirect_stderr(io.StringIO()))
        self.enterContext(patch.object(colab_sr, "POLL_EVERY", 0))

    def run_sr(self, fake):
        with patch.object(colab_sr, "colab", fake):
            return colab_sr.upscale(self.src, "format=rgb24", 12, (320, 180))

    def test_runs_job_stops_machine_and_reuses_result(self):
        fake = FakeColab(self.good)
        out = self.run_sr(fake)
        self.assertEqual(fake.calls,
                         ["usage", "new", "usage", "upload", "concat", "upload", "install", "launch", "poll",
                          "split", "download", "stop"])
        for code in fake.codes:
            if code:
                compile(code, "colab", "exec")   # 发给 Colab 内核的代码必须能编译
        self.assertIn("'--size', '320x180'", fake.codes[fake.calls.index("launch")])
        self.assertEqual(fake.installed, ["spandrel==0.4.2"])
        self.assertEqual(out.name, "粗剪_sr320x180.mkv")
        self.assertEqual(colab_sr.count_frames(out), (320, 180, 12))
        meta = colab_sr.load_json(out.with_suffix(".json"))
        self.assertEqual((meta["model"], meta["size"], meta["gpu"]), ("animevideov3", [320, 180], "T4"))
        self.assertEqual(meta["spandrel_version"], "0.4.2")
        self.assertEqual(meta["weights_sha256"], job.MODELS["animevideov3"].sha256)
        self.assertIn("AI 超分", (self.root / "审核记录.md").read_text(encoding="utf-8"))
        # 输入、模型、尺寸都没变：直接复用，不再开机
        again = FakeColab(self.good)
        self.assertEqual(self.run_sr(again), out)
        self.assertEqual(again.calls, [])
        # 超分处理方式升级后，旧版本的结果不复用，另存新文件，旧文件保留
        save_json(out.with_suffix(".json"), {**meta, "version": colab_sr.SR_VERSION - 1})
        newer = FakeColab(self.good)
        out2 = self.run_sr(newer)
        self.assertIn("new", newer.calls)
        self.assertEqual(out2.name, "粗剪_sr320x180_v2.mkv")
        self.assertTrue(out.exists())

    def test_failure_still_stops_machine(self):
        for fake in (FakeColab(self.good, fail="launch"), FakeColab(self.good, polls=[(0, ""), (0, "1")])):
            with self.subTest(calls_until_fail=fake.fail or "job exit 1"):
                with self.assertRaises(SystemExit):
                    self.run_sr(fake)
                self.assertEqual(fake.calls[-1], "stop")
                self.assertNotIn("split", fake.calls)
                self.assertEqual(list(self.src.parent.glob("*_sr*")), [])

    def test_lost_connection_while_polling_is_retried(self):
        fake = FakeColab(self.good, polls=[(1, ""), (0, ""), (1, ""), (0, "0")])
        out = self.run_sr(fake)
        self.assertEqual(fake.calls.count("poll"), 4)
        self.assertEqual(colab_sr.count_frames(out), (320, 180, 12))

    def test_gives_up_after_repeated_lost_connection(self):
        fake = FakeColab(self.good, polls=[(1, "")] * colab_sr.POLL_FAILS)
        with self.assertRaises(SystemExit):
            self.run_sr(fake)
        self.assertEqual(fake.calls.count("poll"), colab_sr.POLL_FAILS)
        self.assertEqual(fake.calls[-1], "stop")

    def test_falls_back_to_l4_and_cleans_up_half_started_machine(self):
        fake = FakeColab(self.good)
        real = fake.__call__

        def first_new_fails(*args, **kw):
            if args[0] == "new" and "--gpu" in args and args[args.index("--gpu") + 1] == "T4":
                fake.calls.append("new")
                return subprocess.CompletedProcess(args, 124, "", "超时")
            return real(*args, **kw)
        with patch.object(colab_sr, "colab", first_new_fails):
            out = colab_sr.upscale(self.src, "format=rgb24", 12, (320, 180))
        self.assertEqual(fake.calls[:5], ["usage", "new", "stop", "new", "usage"])
        self.assertEqual(colab_sr.load_json(out.with_suffix(".json"))["gpu"], "L4")

    def test_large_files_go_in_parts_and_are_verified(self):
        with patch.object(colab_sr, "PART", 4096):
            fake = FakeColab(self.good)
            out = self.run_sr(fake)
        self.assertGreater(fake.calls.count("upload"), 3)
        self.assertGreater(fake.calls.count("download"), 3)
        self.assertEqual(colab_sr.count_frames(out), (320, 180, 12))
        self.assertEqual(out.read_bytes(), self.good.read_bytes())   # 下载拼回来的和 Colab 上的逐字节一致

    def test_corrupted_upload_is_caught(self):
        fake = FakeColab(self.good, corrupt=True)
        with self.assertRaises(SystemExit):
            self.run_sr(fake)
        self.assertNotIn("launch", fake.calls)
        self.assertEqual(fake.calls[-1], "stop")

    def test_hung_colab_command_counts_as_failure(self):
        with patch.object(colab_sr, "colab_bin", return_value=sys.executable):
            r = colab_sr.colab("-c", "import time; time.sleep(5)", timeout=0.5)
        self.assertEqual(r.returncode, 124)

    def test_low_balance_exits_3_without_starting(self):
        fake = FakeColab(self.good, balance="1.50")
        with self.assertRaises(SystemExit) as exc:
            self.run_sr(fake)
        self.assertEqual(exc.exception.code, colab_sr.EXIT_NO_CREDIT)
        self.assertNotIn("new", fake.calls)

    def test_wrong_frame_count_rejected(self):
        short = self.root / "up_short.mkv"
        make_video(short, "320:180", 10, src=self.src)
        fake = FakeColab(short)
        with self.assertRaises(SystemExit):
            self.run_sr(fake)
        self.assertIn("stop", fake.calls)
        self.assertEqual(list(self.src.parent.glob("*_sr*")), [])

    def deliver_args(self, **kw):
        a = dict(input=str(self.src), out=str(self.root / "06_delivery" / "成片.mp4"), size="320x180",
                 sharpen=None, crf=16, clip_audio=False, clip_gain=0.0, add=None,
                 sr=True, sr_model="animevideov3", sr_gpu="L4")
        a.update(kw)
        return argparse.Namespace(**a)

    def deliver(self, args, fake):
        cmds = []
        real = subprocess.run

        def spy(cmd, *a, **kw):
            cmds.append(cmd)
            return real(cmd, *a, **kw)
        with patch.object(colab_sr, "colab", fake), patch.object(post.subprocess, "run", spy):
            post.cmd_deliver(args)
        return [c for c in cmds if "-movflags" in c][0]

    def test_deliver_uses_upscaled_video_without_sharpening(self):
        cmd = self.deliver(self.deliver_args(), FakeColab(self.good))
        self.assertEqual(cmd[cmd.index("-i") + 1], str(self.src.parent / "粗剪_sr320x180.mkv"))
        self.assertNotIn("unsharp", cmd[cmd.index("-vf") + 1])
        out = self.root / "06_delivery" / "成片.mp4"
        info = post.vinfo(out)
        self.assertEqual((info["w"], info["h"], info["frames"]), (320, 180, 12))

    def test_deliver_without_sr_keeps_lanczos_and_sharpening(self):
        fake = FakeColab(self.good)
        cmd = self.deliver(self.deliver_args(sr=False), fake)
        self.assertEqual(fake.calls, [])
        self.assertEqual(cmd[cmd.index("-i") + 1], str(self.src))
        self.assertIn("unsharp=5:5:0.35", cmd[cmd.index("-vf") + 1])

    def test_deliver_sr_refuses_when_already_target_size(self):
        fake = FakeColab(self.good)
        with patch.object(colab_sr, "colab", fake), self.assertRaises(SystemExit):
            post.cmd_deliver(self.deliver_args(size="160x90"))
        self.assertEqual(fake.calls, [])


if __name__ == "__main__":
    unittest.main()
