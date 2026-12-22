"""隔离本机账号、可选命令与 Git 设置，检查环境自检及仓库同步边界。"""
import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import check_env
import common


class EnvironmentTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.enterContext(patch.dict(os.environ, {"ARK_API_KEY": "test-value-only"}))
        self.font = self.home / "PingFang.ttc"
        self.font.touch()
        self.enterContext(patch.object(common, "_FONT_CANDIDATES", [self.home / "missing.ttc", self.font]))
        self.enterContext(patch.object(check_env, "VENV_PY", Path(sys.executable)))
        self.tools = {"codex", "ffmpeg", "ffprobe"}
        self.enterContext(patch.object(shutil, "which", side_effect=lambda t: t if t in self.tools else None))
        self.sh = self.enterContext(patch.object(check_env, "sh", side_effect=self.response))
        self.stdout = self.enterContext(contextlib.redirect_stdout(io.StringIO()))

    @staticmethod
    def response(cmd):
        if cmd[1] == "features":
            return 0, "image_generation stable true"
        if cmd[1] == "login":
            return 0, "private login detail"
        if cmd[1] == "auth":
            return 0, "[]"
        return 0, "version"

    def test_import_never_launches_commands_or_exits(self):
        code = ("from unittest.mock import patch\n"
                "with patch('subprocess.run', side_effect=AssertionError):\n"
                "    import check_env\n"
                "print('loaded')")
        p = subprocess.run([sys.executable, "-B", "-c", code], cwd=ROOT / "scripts",
                           capture_output=True, text=True, timeout=10)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout.strip(), "loaded")

    def test_font_fallback_and_optional_tools_do_not_block(self):
        self.assertEqual(check_env.main(), 0)
        report = self.stdout.getvalue()
        self.assertIn("PingFang.ttc", report)
        self.assertIn("· Claude", report)
        self.assertNotIn("test-value-only", report)
        self.assertNotIn("private login detail", report)
        with patch("PIL.ImageFont.truetype") as load:
            common.cjk_font(18)
            load.assert_called_once_with(str(self.font), 18)

    def test_required_failures_and_repeated_checks_do_not_leak_state(self):
        self.tools.remove("ffprobe")
        with patch.object(common, "_FONT_CANDIDATES", []):
            self.assertEqual(check_env.main(), 1)
        self.assertIn("还缺 2 项", self.stdout.getvalue())
        self.tools.update(["ffprobe", "claude"])
        self.assertEqual(check_env.main(), 0)
        self.assertIn("环境齐全", self.stdout.getvalue())

    def test_broken_ffmpeg_and_missing_python_are_reported(self):
        self.sh.side_effect = lambda cmd: (127, "") if cmd[0] == "ffmpeg" else self.response(cmd)
        with patch.object(check_env, "VENV_PY", self.home / "unavailable"):
            self.assertEqual(check_env.main(), 1)
        self.assertIn("✗ ffmpeg", self.stdout.getvalue())
        self.assertIn("还缺 2 项", self.stdout.getvalue())

    def test_keychain_check_does_not_request_password(self):
        with patch.dict(os.environ, {"ARK_API_KEY": ""}):
            self.assertEqual(check_env.main(), 0)
        calls = [c.args[0] for c in self.sh.call_args_list if c.args[0][0] == "security"]
        self.assertEqual(len(calls), 1)
        self.assertNotIn("-w", calls[0])


@unittest.skipUnless(shutil.which("git"), "检查仓库白名单需要 Git")
class GitBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.git("init", "--quiet")
        for name in (".gitignore", ".gitattributes"):
            shutil.copyfile(ROOT / name, self.root / name)

    def git(self, *args, data=""):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(HOME=str(self.root), GIT_CONFIG_NOSYSTEM="1", GIT_ATTR_NOSYSTEM="1")
        return subprocess.run(["git", *args], cwd=self.root, input=data, text=True, env=env,
                              capture_output=True, check=True).stdout

    def test_unlisted_files_stay_local_and_public_files_stay_visible(self):
        ignored = {"tests/example/_gemini/job.json", "tests/_gemini/log.md", "tests/logs/ledger.jsonl",
                   "tests/logs/review_history.jsonl", "tests/example/test.candidate.png",
                   "films/demo/film.json", "characters/person/notes.md", "output/report.md",
                   "tests/example/_codex/log.md", "tests/example/tasks/file.json",
                   "tests/example/config.json", "examples/other/clip.mp4", "scripts/unlisted.py"}
        allowed = {"tests/examples/score.json", "tests/examples/README.md", "tests/test_environment.py",
                   "scripts/remote/colab_sr_job.py", "config/seedance.json", "config/omni.json",
                   "examples/sword-flight/sword-flight.mp4", "examples/sword-flight/cover.jpg"}
        result = self.git("check-ignore", "--no-index", "--stdin", data="\n".join(sorted(ignored | allowed)) + "\n")
        self.assertEqual(set(result.splitlines()), ignored)

    def test_binary_assets_are_ignored_without_lfs_filters(self):
        paths = ["tests/example/asset." + ext for ext in ("png", "jpg", "mp4", "wav", "blend", "glb")]
        self.assertEqual(set(self.git("check-ignore", "--no-index", *paths).splitlines()), set(paths))
        attrs = self.git("check-attr", "filter", "text", "--", *paths)
        for p in paths:
            self.assertIn(f"{p}: filter: unset", attrs)
            self.assertIn(f"{p}: text: unset", attrs)
