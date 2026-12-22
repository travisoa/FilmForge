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
        self.schemas = []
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
        if "--output-schema" in cmd:
            self.schemas.append(load_json(cmd[cmd.index("--output-schema") + 1]))
        elif "--json-schema" in cmd:
            self.schemas.append(json.loads(cmd[cmd.index("--json-schema") + 1]))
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


def claude_ok(verdict, issues=(), summary="总结", **extra):
    return (0, {"type": "result", "subtype": "success", "is_error": False,
                "modelUsage": {"claude-test-model": {}},
                "structured_output": {"verdict": verdict, "issues": list(issues), "summary": summary, **extra}})


def character_checks():
    features = ("脸型与下颌线", "眼形与眼距", "眉形", "鼻形", "嘴形与唇厚", "耳朵", "发际线与刘海",
                "年龄感", "脸颊肉感", "头身比")
    checks = {k: {"status": "一致", "detail": "与正面基准图相符"} for k in features}
    checks["耳朵"] = {"status": "无法判断", "detail": "被头发遮挡"}
    return checks


class ReviewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project = Path(tmp.name)
        self.root = self.project / "films" / "demo"
        self.root.mkdir(parents=True)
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

    def run_cli(self, fake, *args):
        with patch.object(sys, "argv", ["review.py", *map(str, args), "--director", "codex"]), \
                patch.object(review.subprocess, "run", side_effect=fake):
            review.main()

    def character_images(self):
        ref = self.project / "characters" / "主角" / "ref" / "照片1.jpg"
        sheet = ref.parents[1] / "设定_脸部特写.png"
        sample = self.root / "03_style" / "samples" / "样帧.png"
        for p in (ref, sheet, sample):
            p.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (64, 64)).save(p)
        return ref, sheet, sample

    def test_auto_prefers_cross_model_and_registers(self):
        fake = FakeCLI(codex=(0, {"verdict": "通过", "issues": [], "summary": "一致"}, ""))
        self.run_shot(fake)
        self.assertEqual(fake.names(), ["codex"])
        cmd, prompt = fake.calls[0]
        for flag in ("-s", "read-only", "--ephemeral", "-C", "--output-schema"):
            self.assertIn(flag, cmd)
        self.assertEqual(cmd.count("-i"), 2)
        self.assertNotIn("checks", fake.schemas[0]["properties"])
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

    def test_reviewer_order_follows_director(self):
        self.assertEqual(review.reviewer_order("auto", "claude"), ["codex", "claude"])
        self.assertEqual(review.reviewer_order("auto", "codex"), ["claude", "codex"])
        # 导演不是审稿方（如 Antigravity 上的 Gemini）：所有审稿方都算交叉审稿，没有自审
        self.assertEqual(review.reviewer_order("auto", "gemini"), ["codex", "claude"])
        self.assertEqual(review.reviewer_order("auto", " Claude "), ["codex", "claude"])
        self.assertEqual(review.reviewer_order("claude", "gemini"), ["claude"])

    def test_other_director_falls_back_across_reviewers(self):
        fake = FakeCLI(codex=(1, None, "ERROR: You've hit your usage limit. Try again later."),
                       claude=claude_ok("通过", [], "一致"))
        self.run_shot(fake, director="gemini")
        self.assertEqual(fake.names(), ["codex", "claude"])
        rv = load_json(self.shot / "review.json")
        self.assertIn("交叉审稿兜底", rv["review_mode"])
        self.assertNotIn("自审", rv["review_mode"])
        report = (review.ROOT / rv["report"]) if (review.ROOT / rv["report"]).exists() else Path(rv["report"])
        self.assertIn("导演：gemini", report.read_text(encoding="utf-8"))

    def test_cli_accepts_any_director_name(self):
        fake = FakeCLI(codex=(0, {"verdict": "通过", "issues": [], "summary": "一致"}, ""))
        with patch.object(sys, "argv", ["review.py", "shot", str(self.shot), "--director", "Gemini"]), \
                patch.object(review.subprocess, "run", side_effect=fake):
            review.main()
        self.assertEqual(fake.names(), ["codex"])
        self.assertIn("交叉审稿", load_json(self.shot / "review.json")["review_mode"])
        with patch.object(sys, "argv", ["review.py", "shot", str(self.shot), "--director", " "]), \
                self.assertRaises(SystemExit) as exc:
            review.main()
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

    def test_image_labels_tell_shots_and_characters_apart(self):
        sheets = [self.project / "characters" / who / "设定_脸部特写.png" for who in ("甲", "乙")]
        frames = [self.shot.parent / "S00" / "last.png", self.shot.parent / "S02" / "first.png"]
        for p in (*sheets, *frames):
            p.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (16, 9)).save(p)
        images = [str(p) for p in (*sheets, *frames)]
        wanted = ("characters/甲/设定_脸部特写.png", "characters/乙/设定_脸部特写.png",
                  "04_shots/S00/last.png", "04_shots/S02/first.png")
        root = self.project.resolve()
        for project_root in (root, review.ROOT):  # 项目内、项目外的图片都要分得清
            with patch("common.ROOT", project_root):
                fake = FakeCLI(codex=(0, {"verdict": "通过", "issues": [], "summary": "好"}, ""))
                self.run_shot(fake, image=images)
                prompt = fake.calls[0][1]
                self.assertIn("本镜尾帧 last.png", prompt)
                for value in wanted:
                    self.assertIn(value, prompt)
                self.assertNotIn(str(root), prompt)

                out = self.root / "reviews" / "样帧审核.md"
                fake = FakeCLI(claude=claude_ok("通过", checks=character_checks()))
                self.run_cli(fake, "run", "--template", "11", "--character-mode", "B",
                             *(x for p in images for x in ("--image", p)), "-o", out)
                for value in wanted:
                    self.assertIn(value, fake.calls[0][1])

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

    def test_run_character_review_sends_context_and_explicit_images_only(self):
        ref, sheet, _ = self.character_images()
        (ref.parent / "照片2_未送审.jpg").write_bytes(ref.read_bytes())
        out = ref.parents[1] / "审核" / "角色审核_v1.md"
        fake = FakeCLI(claude=claude_ok("通过", checks=character_checks()))
        self.run_cli(fake, "run", "--template", "11", "--character-mode", "A", "--image", ref, "--image", sheet,
                     "--context", "参考照片：照片1.jpg", "--context", "待审：设定_脸部特写.png", "-o", out)
        prompt = fake.calls[0][1]
        self.assertIn("## 基本信息", prompt)
        info = prompt.split("## 基本信息")[1]
        for value in ("模式 A", "参考照片：照片1.jpg", "待审：设定_脸部特写.png"):
            self.assertIn(value, info)
        self.assertIn("checks", fake.schemas[0]["required"])
        self.assertIn("checks", prompt.split("## 输出")[-1])
        self.assertEqual(fake.cwd_files[0][1], ["01.jpg", "02.png"])  # 只复制显式送审的两张图
        report = out.read_text(encoding="utf-8")
        for value in ("**通过**", "模式 A", "一致", "无法判断", "被头发遮挡", *character_checks()):
            self.assertIn(value, report)
        self.assertFalse((self.root / "审核记录.md").exists())

    def test_mode_b_finds_film_after_external_materials_and_logs_custom_output(self):
        _, sheet, sample = self.character_images()
        note = sheet.parent / "说明.md"
        note.write_text("造型要求", encoding="utf-8")
        args = ("run", "--template", review.PROMPTS / "11_角色审核.md", "--character-mode", "B",
                "--image", sheet, "--image", sample)
        fake = FakeCLI(claude=claude_ok("通过", checks=character_checks()))
        self.run_cli(fake, *args)
        reports = list((self.root / "reviews").glob("*.md"))
        self.assertEqual(len(reports), 1)
        custom = self.root / "另存.md"
        self.run_cli(fake, *args, "--file", note, "-o", custom)
        log = (self.root / "审核记录.md").read_text(encoding="utf-8")
        for path in [*reports, custom]:
            self.assertIn(path.name, log)
            self.assertIn("模式 B", path.read_text(encoding="utf-8"))

    def test_review_rejects_missing_or_unusable_destination_before_cli(self):
        ref, sheet, _ = self.character_images()
        args = ("run", "--template", "11", "--character-mode", "A", "--image", ref, "--image", sheet)
        for extra in ((), ("-o", sheet.parent), ("-o", sheet / "报告.md")):
            with self.subTest(extra=extra), self.assertRaises(SystemExit) as exc:
                self.run_cli(FakeCLI(), *args, *extra)
            self.assertEqual(exc.exception.code, 2)
            self.assertIn("报告", self.err.getvalue())

    def test_multiple_films_require_explicit_destination(self):
        other = self.project / "films" / "other"
        other.mkdir()
        save_json(other / "film.json", {})
        args = ("run", "--template", "02", "--file", other / "film.json", "--file", self.root / "film.json")
        with self.assertRaises(SystemExit) as exc:
            self.run_cli(FakeCLI(), *args)
        self.assertEqual(exc.exception.code, 2)
        self.assertIn("--film", self.err.getvalue())
        self.run_cli(FakeCLI(claude=claude_ok("通过")), *args, "--film", self.root)
        self.assertTrue((self.root / "审核记录.md").exists())
        self.assertFalse((other / "审核记录.md").exists())

    def test_reference_requires_explicit_mode_a_and_official_template(self):
        ref, sheet, sample = self.character_images()
        link = sample.with_name("链接.png")
        link.symlink_to(ref)
        other_template = self.root / "11_角色审核.md"
        other_template.write_text("其他模板", encoding="utf-8")
        for args in (
            ("run", "--template", "11", "--context", "模式 A", "--image", ref, "--image", sheet),
            ("run", "--template", "11", "--character-mode", "B", "--image", ref, "--image", sample),
            ("run", "--template", "11", "--character-mode", "A", "--file", ref, "--image", sheet),
            ("run", "--template", "02", "--image", ref),
            ("run", "--template", other_template, "--character-mode", "A", "--image", ref, "--image", sheet),
            ("shot", self.shot, "--image", ref, "--context", "模式 A"),
            ("shot", self.shot, "--image", link),
            ("shot", self.shot, "--template", "11"),
        ):
            extra = ("-o", self.root / "报告.md") if args[0] == "run" else ()
            with self.subTest(args=args), self.assertRaises(SystemExit) as exc:
                self.run_cli(FakeCLI(), *args, *extra)
            self.assertEqual(exc.exception.code, 2)
        self.assertFalse((self.shot / "review.json").exists())

    def test_shot_rejects_automatic_frame_linked_to_reference(self):
        ref, _, _ = self.character_images()
        shot = self.shot.with_name("S02")
        shot.mkdir()
        (shot / "first.png").symlink_to(ref)
        for name in ("last.png", "prompt.txt"):
            (shot / name).write_bytes((self.shot / name).read_bytes())
        with self.assertRaises(SystemExit) as exc:
            self.run_cli(FakeCLI(), "shot", shot)
        self.assertEqual(exc.exception.code, 2)
        self.assertIn("--character-mode A", self.err.getvalue())
        self.assertFalse((shot / "review.json").exists())

    def test_mode_b_falls_back_on_incomplete_checks_and_preserves_differences(self):
        _, sheet, sample = self.character_images()
        partial = character_checks()
        del partial["鼻形"]
        checks = character_checks()
        checks["鼻形"] = {"status": "有差异", "detail": "样帧鼻翼过宽"}
        fake = FakeCLI(claude=claude_ok("通过", checks=partial),
                       codex=(0, {"verdict": "不通过", "issues": ["调整鼻形"], "summary": "有偏差",
                                  "checks": checks}, ""))
        self.run_cli(fake, "run", "--template", "11", "--character-mode", "B", "--image", sheet, "--image", sample)
        self.assertEqual(fake.names(), ["claude", "codex"])
        self.assertEqual(fake.schemas[0], fake.schemas[1])
        self.assertEqual(set(fake.schemas[1]["properties"]["checks"]["required"]), set(checks))
        report = next((self.root / "reviews").glob("*.md")).read_text(encoding="utf-8")
        for value in ("**不通过**", "有差异", "样帧鼻翼过宽", "调整鼻形"):
            self.assertIn(value, report)

    def test_character_review_cannot_pass_without_valid_checks(self):
        _, sheet, sample = self.character_images()
        for extra in ({}, {"checks": []}, {"checks": {**character_checks(), "眉形": {"status": "未知"}}}):
            with self.subTest(extra=extra), self.assertRaises(SystemExit) as exc:
                self.run_cli(FakeCLI(claude=claude_ok("通过", **extra)), "run", "--template", "11",
                             "--character-mode", "B", "--image", sheet, "--image", sample, "--by", "claude")
            self.assertEqual(exc.exception.code, 1)
        self.assertFalse((self.root / "审核记录.md").exists())
        self.assertFalse(list((self.root / "reviews").glob("*.md")))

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

    def test_character_webp_cross_character_ref_and_empty_consistent_detail(self):
        ref, sheet, _ = self.character_images()
        webp_ref = ref.with_suffix(".webp")
        Image.new("RGB", (64, 64), "teal").save(webp_ref, format="WEBP")
        other_char = self.project / "characters" / "配角" / "ref"
        other_char.mkdir(parents=True)
        other_ref = other_char / "配角.jpg"
        Image.new("RGB", (64, 64), "gray").save(other_ref, format="JPEG")
        cross_link = other_char / "借用.jpg"
        cross_link.symlink_to(ref)

        for bad_args in (
            ("run", "--template", "11", "--character-mode", "A", "--image", cross_link, "--image", sheet,
             "-o", self.project / "报告.md"),
            ("run", "--template", "11", "--character-mode", "A", "--image", ref, "--image", other_ref,
             "-o", self.project / "报告.md"),
            ("run", "--template", "11", "--character-mode", "A", "--image", ref, "--image", sheet,
             "-o", ref.parent / "报告.md"),
        ):
            with self.subTest(args=bad_args), self.assertRaises(SystemExit) as exc:
                self.run_cli(FakeCLI(), *bad_args)
            self.assertEqual(exc.exception.code, 2)

        # WebP 参考照可正常用于模式 A；status 为「一致」时允许空 detail，status 为「有差异」时仍须非空说明
        checks = character_checks()
        checks["眉形"] = {"status": "一致", "detail": "   "}
        out = ref.parents[1] / "审核" / "角色审核_webp.md"
        self.run_cli(FakeCLI(claude=claude_ok("通过", checks=checks)), "run", "--template", "11",
                     "--character-mode", "A", "--image", webp_ref, "--image", sheet, "-o", out)
        self.assertIn("（未补充说明）", out.read_text(encoding="utf-8"))

        bad_diff = character_checks()
        bad_diff["眉形"] = {"status": "有差异", "detail": " "}
        self.assertIsNone(review.parse_verdict({"verdict": "不通过", "issues": ["x"], "summary": "s",
                                                "checks": bad_diff}, character=True))
        # 纯文本前段夹杂不含 checks 的示例 JSON 时，继续提取后段完整角色结论
        mixed = ('示例 {"verdict": "通过", "issues": [], "summary": "仅示例"} 下面是正式结论：\n'
                 + json.dumps({"verdict": "通过", "issues": [], "summary": "正式", "checks": checks},
                              ensure_ascii=False))
        parsed = review.parse_verdict(mixed, character=True)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["summary"], "正式")


if __name__ == "__main__":
    unittest.main()
