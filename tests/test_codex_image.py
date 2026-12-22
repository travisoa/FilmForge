"""只模拟 Codex CLI 事件和本地生成目录，不启动 Codex 或访问真实参考图。"""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import codex_image as painter
from common import save_json


class CodexImageTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.film = self.root / "demo"
        self.film.mkdir()
        self.out = self.film / "04_shots" / "S01" / "first.png"
        self.generated = self.root / "generated"
        self.config()
        self.enterContext(patch.object(painter, "GEN_DIR", self.generated))
        self.enterContext(patch.object(painter.shutil, "which", return_value="mock-codex"))
        self.run = self.enterContext(patch.object(painter.subprocess, "run"))
        self.stdout = self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.stderr = self.enterContext(contextlib.redirect_stderr(io.StringIO()))

    def config(self, story=True, style=True):
        save_json(self.film / "film.json", {"ratio": "9:16", "gates": {"story": story, "style": style}})

    def invoke(self, *args):
        argv = ["codex_image.py", "--prompt", "-", "--out", str(self.out), *map(str, args)]
        with patch.object(sys, "argv", argv), patch.object(sys, "stdin", io.StringIO("测试提示词")):
            painter.main()

    def picture(self, name, color="red"):
        p = self.generated / name
        p.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (18, 32), color).save(p)
        return p

    def test_thread_output_reference_versions_and_extra_images(self):
        ref = self.picture("refs/input.png")
        self.picture("other/new.png", "white")
        first = self.picture("thread/a.png", "blue")
        extra = self.picture("thread/b.png", "green")
        self.out.parent.mkdir(parents=True)
        self.out.write_bytes(b"original")
        (self.out.parent / "first_v3.png").write_bytes(b"v3")
        self.run.return_value = subprocess.CompletedProcess([], 0, 'progress\nnull\n{"thread_id":"thread"}', "")
        self.invoke("--ref", ref)
        self.assertEqual(self.out.read_bytes(), b"original")
        self.assertEqual((self.out.parent / "first_v4.png").read_bytes(), first.read_bytes())
        self.assertEqual((self.out.parent / "first_extra1.png").read_bytes(), extra.read_bytes())
        self.assertFalse((self.out.parent / "first_extra2.png").exists())
        cmd = self.run.call_args.args[0]
        self.assertEqual(cmd[cmd.index("-s") + 1], "read-only")
        self.assertEqual(cmd[cmd.index("-i") + 1], str(ref))
        self.assertIn("9:16", self.run.call_args.kwargs["input"])
        self.assertFalse(self.run.call_args.kwargs["cwd"].exists())
        self.assertIn("first_v4.png", (self.film / "审核记录.md").read_text())

    def test_nested_event_paths_skip_references_and_stale_results(self):
        ref = self.picture("refs/input.png")
        old = self.picture("thread/old.png")
        os.utime(old, (10, 10))
        new = self.picture("thread/nested/new.png", "green")
        event = {"session_id": "thread", "item": {"paths": [str(ref), str(old), str(new), str(new)]}}
        self.run.return_value = subprocess.CompletedProcess([], 0, json.dumps(event), "")
        self.invoke("--ref", ref)
        self.assertEqual(self.out.read_bytes(), new.read_bytes())
        self.assertFalse((self.out.parent / "first_extra1.png").exists())

    def test_quota_and_failure_do_not_collect_parallel_session_images(self):
        other = self.picture("other/image.png")
        future = time.time() + 2
        os.utime(other, (future, future))
        for stdout, reason, code in [('{"thread_id":"mine"}', "RATE_LIMIT", 4),
                                     ("", "HTTP 429", 4), ("", "usage limit", 4), ("", "disconnected", 3)]:
            with self.subTest(reason=reason), self.assertRaises(SystemExit) as exc:
                self.run.return_value = subprocess.CompletedProcess([], 1, stdout, reason)
                self.invoke()
            self.assertEqual(exc.exception.code, code)
            self.assertFalse(self.out.exists())

    def test_no_session_fallback_requires_one_unambiguous_source(self):
        started = time.time() - 1
        first = self.picture("one/a.png")
        self.assertEqual(painter.find_images([], None, started), [first])
        self.picture("two/b.png")
        with self.assertRaises(SystemExit) as exc:
            painter.find_images([], None, started)
        self.assertEqual(exc.exception.code, 3)
        self.assertEqual(painter.find_images([], "different", started), [])

    def test_timeout_removes_temp_directory_and_preserves_output(self):
        self.run.side_effect = subprocess.TimeoutExpired("codex", 1)
        with self.assertRaises(SystemExit) as exc:
            self.invoke("--timeout", 1)
        self.assertEqual(exc.exception.code, 3)
        self.assertFalse(self.run.call_args.kwargs["cwd"].exists())
        self.assertFalse(self.out.exists())

    def test_same_second_invocations_keep_both_prompts_and_logs(self):
        self.run.return_value = subprocess.CompletedProcess([], 1, "", "usage limit")
        with patch.object(painter.time, "strftime", return_value="fixed"):
            for _ in range(2):
                with self.assertRaises(SystemExit):
                    self.invoke()
        archive = self.out.parent / "_codex"
        self.assertEqual(len(list(archive.glob("*.txt"))), 2)
        self.assertEqual(len(list(archive.glob("*.jsonl"))), 2)

    def test_story_style_and_missing_ref_stop_before_execution(self):
        for story, style in ((False, False), (True, False)):
            self.config(story, style)
            with self.assertRaises(SystemExit) as exc:
                self.invoke()
            self.assertEqual(exc.exception.code, 2)
        self.config()
        with self.assertRaises(SystemExit):
            self.invoke("--ref", self.root / "missing.png")
        self.run.assert_not_called()
        self.assertFalse(self.out.parent.exists())

    def test_character_ref_symlink_isolation_and_film_style_subdir(self):
        char_a = self.root / "characters" / "甲"
        char_b = self.root / "characters" / "乙"
        (char_a / "ref").mkdir(parents=True)
        (char_b / "ref").mkdir(parents=True)
        photo_a = char_a / "ref" / "照片.jpg"
        Image.new("RGB", (32, 32), "blue").save(photo_a, format="JPEG")
        cross_link = char_b / "ref" / "跨角色.jpg"
        cross_link.symlink_to(photo_a)

        for bad_out, bad_ref in (
            (char_b / "设定.png", cross_link),
            (char_a / "ref", photo_a),
            (char_a / "ref" / "输出.png", photo_a),
        ):
            argv = ["codex_image.py", "--prompt", "-", "--out", str(bad_out), "--ref", str(bad_ref)]
            with self.subTest(out=bad_out, ref=bad_ref), \
                    patch.object(sys, "argv", argv), patch.object(sys, "stdin", io.StringIO("建角色")), \
                    self.assertRaises(SystemExit) as exc:
                painter.main()
            self.assertEqual(exc.exception.code, 2)
        self.run.assert_not_called()

        # 本角色正常建库与片内 03_style/characters/.../ref/ 非真人库子目录均正常放行
        created = self.picture("thread/portrait.png", "green")
        self.run.return_value = subprocess.CompletedProcess([], 0, '{"thread_id":"thread"}', "")
        argv_ok = ["codex_image.py", "--prompt", "-", "--out", str(char_a / "设定.png"), "--ref", str(photo_a)]
        with patch.object(sys, "argv", argv_ok), patch.object(sys, "stdin", io.StringIO("建角色")):
            painter.main()
        self.assertEqual((char_a / "设定.png").read_bytes(), created.read_bytes())

        film_asset = self.film / "03_style" / "characters" / "道具组" / "ref" / "结构.png"
        film_asset.parent.mkdir(parents=True)
        Image.new("RGB", (32, 32), "yellow").save(film_asset)
        self.invoke("--ref", film_asset)
        self.assertTrue(self.out.is_file())


if __name__ == "__main__":
    unittest.main()
