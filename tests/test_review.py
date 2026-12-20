"""review.py 离线测试：替换 subprocess.run，不调用真实的 codex / claude，不花额度。"""
import argparse
import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import review  # noqa: E402
import video_gen  # noqa: E402
from common import load_json, save_json  # noqa: E402


class FakeCLI:
    """按命令分派：codex exec 把结论写进 -o 文件，claude -p 在 stdout 给 JSON。"""

    def __init__(self, codex=None, claude=None, during=None):
        self.codex, self.claude, self.during = codex, claude, during
        self.calls = []
        self.cwd_files = []  # 每次调用时工作目录里有哪些文件（看 Claude 拿到的图片副本）

    def __call__(self, cmd, input=None, **kw):
        if "--version" in cmd:
            return subprocess.CompletedProcess(cmd, 0, "codex-cli 9.9.9\n", "")
        self.calls.append((cmd, input))
        cwd = kw.get("cwd")
        self.cwd_files.append((Path(cwd), sorted(x.name for x in Path(cwd).iterdir())) if cwd else (None, []))
        if self.during:
            self.during()
        name = Path(cmd[0]).name
        spec = self.codex if name == "codex" else self.claude
        if spec is None:
            raise AssertionError(f"不该调用 {name}")
        if name == "codex":
            rc, verdict, stderr = spec
            if verdict:
                Path(cmd[cmd.index("-o") + 1]).write_text(json.dumps(verdict, ensure_ascii=False), encoding="utf-8")
            return subprocess.CompletedProcess(cmd, rc, '{"type":"turn.completed"}\n', stderr)
        return subprocess.CompletedProcess(cmd, spec[0], json.dumps(spec[1], ensure_ascii=False), "")

    def names(self):
        return [Path(c[0]).name for c, _ in self.calls]


def claude_ok(verdict, issues=(), summary="总结"):
    return (0, {"type": "result", "subtype": "success", "is_error": False,
                "modelUsage": {"claude-test-model": {}},
                "structured_output": {"verdict": verdict, "issues": list(issues), "summary": summary}})


class ReviewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        save_json(self.root / "film.json", {"budget_yuan": 100, "ratio": "16:9", "default_model": "mini"})
        self.shot = self.root / "04_shots" / "S01"
        self.shot.mkdir(parents=True)
        for name in ("first.png", "last.png"):
            Image.new("RGB", (160, 90)).save(self.shot / name)
        (self.shot / "prompt.txt").write_text("测试镜头：小猫走过窗台", encoding="utf-8")
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.err = io.StringIO()
        self.enterContext(contextlib.redirect_stderr(self.err))
        self.enterContext(patch.object(review.shutil, "which", side_effect=lambda n: f"/usr/local/bin/{n}"))

    def args(self, **kw):
        base = dict(shot=str(self.shot), template=None, model=None, duration=5, no_register=False,
                    director="claude", by="auto", file=[], image=[], timeout=60, effort="low")
        base.update(kw)
        return argparse.Namespace(**base)

    def run_shot(self, fake, **kw):
        with patch.object(review.subprocess, "run", side_effect=fake):
            review.cmd_shot(self.args(**kw))

    def test_auto_prefers_cross_model_and_registers(self):
        fake = FakeCLI(codex=(0, {"verdict": "通过", "issues": [], "summary": "一致"}, ""))
        self.run_shot(fake)
        self.assertEqual(fake.names(), ["codex"])
        cmd, prompt = fake.calls[0]
        for flag in ("-s", "read-only", "--ephemeral", "-C", "--output-schema"):
            self.assertIn(flag, cmd)
        self.assertEqual(cmd.count("-i"), 2)
        self.assertIn("提交前审核", prompt)          # 模板原文
        self.assertIn("小猫走过窗台", prompt)        # prompt.txt 原文
        self.assertIn("模型易错对照表", prompt)
        rv = load_json(self.shot / "review.json")
        self.assertEqual(rv["verdict"], "通过")
        self.assertTrue(rv["reviewer"].startswith("codex"))
        self.assertIn("交叉审稿", rv["review_mode"])
        self.assertTrue((review.ROOT / rv["report"]).exists() or Path(rv["report"]).exists())
        self.assertEqual(video_gen.preflight(self.shot, load_json(self.root / "film.json")), [])

    def test_cross_quota_falls_back_to_self_review(self):
        fake = FakeCLI(codex=(1, None, "ERROR: You've hit your usage limit. Try again later."),
                       claude=claude_ok("不通过", ["尾帧小猫朝向和提示词相反"], "方向不一致"))
        self.run_shot(fake)
        self.assertEqual(fake.names(), ["codex", "claude"])
        cmd, _ = fake.calls[1]
        for flag in ("-p", "--restricted", "--strict-mcp-config", "--json-schema", "--permission-prompts"):
            self.assertIn(flag, cmd)
        self.assertEqual(cmd[cmd.index("--tools") + 1], "Read")
        # 只读临时工作目录里的图片副本：不开放原镜头目录，提示词里也不出现原路径
        self.assertNotIn("--add-dir", cmd)
        cwd, names = fake.cwd_files[1]
        self.assertEqual(names, ["01.png", "02.png"])
        prompt = fake.calls[1][1]
        self.assertIn(str(cwd / "01.png"), prompt)
        self.assertNotIn(str(self.shot), prompt)
        self.assertFalse(cwd.exists())  # 审完临时目录已删除
        rv = load_json(self.shot / "review.json")
        self.assertEqual(rv["verdict"], "不通过")
        self.assertIn("claude-test-model", rv["reviewer"])
        self.assertIn("自审兜底", rv["review_mode"])
        self.assertIn("codex 额度不够", rv["review_mode"])
        self.assertTrue(video_gen.preflight(self.shot, load_json(self.root / "film.json")))  # 不通过会拦提交

    def test_both_unavailable_exits_4_without_registering(self):
        fake = FakeCLI(codex=(1, None, "rate limit exceeded"),
                       claude=(1, {"type": "result", "subtype": "success", "is_error": True,
                                   "result": "Claude usage limit reached. Your limit will reset at 5pm."}))
        with self.assertRaises(SystemExit) as exc:
            self.run_shot(fake)
        self.assertEqual(exc.exception.code, 4)
        self.assertFalse((self.shot / "review.json").exists())
        self.assertIn("子 agent", self.err.getvalue())

    def test_explicit_reviewer_has_no_fallback(self):
        fake = FakeCLI(claude=(1, {"type": "result", "subtype": "error_during_execution", "is_error": True,
                                   "result": "network error"}))
        with self.assertRaises(SystemExit) as exc:
            self.run_shot(fake, by="claude", director=None)
        self.assertEqual(exc.exception.code, 1)
        self.assertEqual(fake.names(), ["claude"])

    def test_auto_requires_director(self):
        with self.assertRaises(SystemExit) as exc:
            self.run_shot(FakeCLI(), director=None)
        self.assertEqual(exc.exception.code, 2)

    def test_files_changed_during_review_are_not_registered(self):
        def edit():
            (self.shot / "prompt.txt").write_text("导演在审核期间改了提示词", encoding="utf-8")
        fake = FakeCLI(codex=(0, {"verdict": "通过", "issues": [], "summary": "一致"}, ""), during=edit)
        with self.assertRaises(SystemExit) as exc:
            self.run_shot(fake)
        self.assertEqual(exc.exception.code, 2)
        self.assertFalse((self.shot / "review.json").exists())
        self.assertTrue(list((self.shot / "reviews").glob("*_codex.md")))

    def test_omni_review_sees_prompt_as_sent(self):
        fake = FakeCLI(codex=(0, {"verdict": "通过", "issues": [], "summary": "一致"}, ""))
        self.run_shot(fake, model="omni")
        prompt = fake.calls[0][1]
        self.assertIn("实际发送的提示词", prompt)
        self.assertIn("Use the first image as the starting frame", prompt)

    def test_run_writes_report_and_review_log(self):
        story = self.root / "01_story" / "故事_v1.md"
        story.parent.mkdir()
        story.write_text("一句话：等待也是一种陪伴。\nS01 小猫在窗台等主人。", encoding="utf-8")
        out = self.root / "01_story" / "故事审核_v1.md"
        fake = FakeCLI(claude=claude_ok("通过", ["可能：S01 动机偏弱"], "能看懂"))
        with patch.object(review.subprocess, "run", side_effect=fake):
            review.cmd_run(argparse.Namespace(template="02", file=[str(story)], image=[], film=None, out=str(out),
                                              director="codex", by="auto", timeout=60, effort="low"))
        self.assertEqual(fake.names(), ["claude"])
        self.assertEqual(fake.calls[0][0][fake.calls[0][0].index("--tools") + 1], "")  # 没有图片就不给任何工具
        text = out.read_text(encoding="utf-8")
        self.assertIn("**通过**", text)
        self.assertIn("交叉审稿", text)
        self.assertIn("02_故事审核", (self.root / "审核记录.md").read_text(encoding="utf-8"))

    def test_run_out_never_overwrites_existing_report(self):
        story = self.root / "01_story" / "故事_v1.md"
        story.parent.mkdir()
        story.write_text("一句话：等待也是一种陪伴。", encoding="utf-8")
        out = self.root / "01_story" / "故事审核_v1.md"
        out.write_text("上一轮的报告", encoding="utf-8")
        with patch.object(review.subprocess, "run", side_effect=FakeCLI(claude=claude_ok("通过"))):
            review.cmd_run(argparse.Namespace(template="02", file=[str(story)], image=[], film=None, out=str(out),
                                              director="codex", by="auto", timeout=60, effort="low"))
        self.assertEqual(out.read_text(encoding="utf-8"), "上一轮的报告")
        self.assertIn("**通过**", (out.parent / "故事审核_v2.md").read_text(encoding="utf-8"))

    def test_review_records_model_and_submit_checks_provider(self):
        ok = (0, {"verdict": "通过", "issues": [], "summary": "一致"}, "")
        self.run_shot(FakeCLI(codex=ok))  # 片子默认 mini
        rv = load_json(self.shot / "review.json")
        self.assertEqual((rv["model"], rv["provider"]), ("mini", "ark"))
        film = load_json(self.root / "film.json")
        self.assertEqual(video_gen.preflight(self.shot, film, video_gen.model_info("2.5")), [])  # 同一家换模型不拦
        errs = video_gen.preflight(self.shot, film, video_gen.model_info("omni"))
        self.assertTrue(any("重审" in e and "--model omni" in e for e in errs), errs)
        self.run_shot(FakeCLI(codex=ok), model="omni")  # 按 omni 重审后放行
        self.assertEqual(load_json(self.shot / "review.json")["provider"], "gemini")
        self.assertEqual(video_gen.preflight(self.shot, film, video_gen.model_info("omni")), [])

    def test_unknown_model_rejected_before_spending_review_quota(self):
        with self.assertRaises(SystemExit) as exc:
            self.run_shot(FakeCLI(), model="gemini")  # FakeCLI 没配任何审稿方，调到就会报错
        self.assertEqual(exc.exception.code, 2)

    def test_manual_review_model_is_optional(self):
        film = load_json(self.root / "film.json")
        base = dict(shot=str(self.shot), verdict="通过", note="子 agent 审", reviewer="claude 子 agent", report="")
        video_gen.cmd_review(argparse.Namespace(**base, model=None))
        self.assertEqual(video_gen.preflight(self.shot, film, video_gen.model_info("omni")), [])  # 旧记录只提醒
        self.assertIn("没写按哪个模型审", self.err.getvalue())
        video_gen.cmd_review(argparse.Namespace(**base, model="omni"))
        self.assertEqual(load_json(self.shot / "review.json")["provider"], "gemini")
        self.assertTrue(video_gen.preflight(self.shot, film, video_gen.model_info("mini")))

    def test_parse_verdict_skips_braces_in_prose(self):
        text = '先说明：{占位} 不是结论。\n{"verdict": "不通过", "issues": ["尾帧朝向错"], "summary": "s"}\n结尾 {尾巴}'
        self.assertEqual(review.parse_verdict(text)["issues"], ["尾帧朝向错"])
        self.assertIsNone(review.parse_verdict("只有 {花括号} 没有结论"))

    def test_codex_quota_judged_from_cli_errors_not_review_text(self):
        def fake(stdout, stderr):
            def run(cmd, input=None, **kw):
                if "--version" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, "codex-cli 9.9.9\n", "")
                return subprocess.CompletedProcess(cmd, 1, stdout, stderr)
            return run
        prose = json.dumps({"type": "item.completed", "item": {"type": "agent_message",
                            "text": "材料里提到额度、quota 和 rate limit，但我还没写完结论"}}, ensure_ascii=False)
        with patch.object(review.subprocess, "run", side_effect=fake(prose + "\n", "ERROR: stream disconnected")):
            self.assertEqual(review.run_codex("p", [], 60, "low")["reason"], "error")
        failed = json.dumps({"type": "turn.failed", "error": {"message": "You've hit your usage limit."}})
        with patch.object(review.subprocess, "run", side_effect=fake(failed + "\n", "")):
            res = review.run_codex("p", [], 60, "low")
        self.assertEqual(res["reason"], "quota")
        self.assertIn("usage limit", res["detail"])


if __name__ == "__main__":
    unittest.main()
