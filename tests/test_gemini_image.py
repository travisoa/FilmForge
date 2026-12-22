"""离线使用合成图片和模拟 CLI 回执，禁止调用任何真实生成服务。"""
import argparse
import base64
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
import codex_image
import film
import gemini_image as painter
import video_gen
from common import ledger_append, ledger_read, load_json, save_json, sha256, spent_yuan, video_models


def response(image=None, usage=None):
    buf = io.BytesIO()
    (image or Image.new("RGB", (512, 512), "red")).save(buf, format="PNG")
    part = {"type": "image", "mime_type": "image/png", "data": base64.b64encode(buf.getvalue()).decode()}
    body = {"status": "completed", "steps": [{"type": "model_output", "content": [part]}], "usage": usage}
    return subprocess.CompletedProcess([], 0, json.dumps(body), "")


class ImageTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(tmp).resolve()
        self.fd = self.root / "films" / "demo"
        self.shot = self.fd / "04_shots" / "S01"
        self.shot.mkdir(parents=True)
        self.character = self.root / "characters" / "角色"
        self.photo = self.character / "ref" / "参考.png"
        self.photo.parent.mkdir(parents=True)
        Image.new("RGB", (512, 512), "blue").save(self.photo)
        self.out = self.shot / "last.png"
        self.config()
        self.enterContext(patch.object(painter, "CHARACTERS", self.character.parent))
        self.cli = self.enterContext(patch.object(painter, "gemini_bin", return_value="gemini-api"))
        self.call = self.enterContext(patch.object(subprocess, "run", return_value=response()))
        self.stdout = self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.stderr = self.enterContext(contextlib.redirect_stderr(io.StringIO()))
        self.approve = ["--approve", "--approved-by", "同意这一张的报价"]

    def config(self, story=True, style=True, **kw):
        save_json(self.fd / "film.json", {"budget_yuan": 5, "ratio": "9:16", **kw,
                                          "gates": {"story": story, "style": style}})

    def invoke(self, *args, dst=None):
        argv = ["gemini_image.py", "--prompt", "-", "--out", str(dst or self.out), *map(str, args)]
        with patch.object(sys, "argv", argv), patch.object(sys, "stdin", io.StringIO("- 测试单张")):
            painter.main()

    def blocked(self, *args, dst=None, code=2):
        with self.assertRaises(SystemExit) as exc:
            self.invoke(*args, dst=dst)
        self.assertEqual(exc.exception.code, code, self.stderr.getvalue())

    def test_local_quote_has_no_side_effects(self):
        self.invoke("--image-size", "4K")
        self.assertIn("4K  9:16", self.stdout.getvalue())
        self.assertIn("仅报价", self.stdout.getvalue())
        self.assertEqual(list(self.shot.iterdir()), [])
        self.assertFalse((self.fd / "ledger.jsonl").exists())
        self.cli.assert_not_called()
        self.call.assert_not_called()
        self.assertNotIn(painter.MODEL["id"], video_models())

    def test_character_quote_reads_budget_and_spending_together(self):
        dst = self.character / "设定.png"
        self.invoke(dst=dst)
        self.assertFalse((self.character / "ledger.jsonl").exists())
        ledger_append(self.character, {"task_id": "image-1", "kind": "image", "status": "unknown",
                                       "budget_yuan": 2.0, "estimate_yuan": 0.5})
        with patch.object(painter, "ledger_read", wraps=ledger_read) as read:
            self.invoke(dst=dst)
            read.assert_called_once_with(self.character)
        self.assertIn("在途或待核实 ¥0.5  预算 ¥2.0", self.stdout.getvalue())
        self.call.assert_not_called()

    def test_shared_gates_and_codex_only(self):
        self.config(story=False)
        sample = self.fd / "03_style" / "samples" / "样帧.png"
        self.blocked(*self.approve, dst=sample)
        self.config(style=False)
        self.invoke(dst=sample)
        self.blocked(*self.approve)
        with self.assertRaises(SystemExit):
            codex_image.gate_check(self.out)
        self.config(image_route="codex")
        self.blocked(*self.approve)
        self.call.assert_not_called()

    def test_budget_and_approval(self):
        for budget in (0, -1, None, float("nan"), True, float("inf"), "10"):
            self.config(budget_yuan=budget)
            self.blocked(*self.approve)
        self.config()
        for approval in ("", "用户原话", "用户确认原话", "代理：代批"):
            self.blocked("--approve", "--approved-by", approval)
        self.blocked(*self.approve, "--budget", "100")
        ledger_append(self.fd, {"task_id": "video", "status": "submitted", "estimate_yuan": 4.9})
        self.blocked(*self.approve)
        self.call.assert_not_called()

    def test_character_photo_default_and_ledger(self):
        portrait = self.character / "设定_特写.png"
        ref = ["--ref", self.photo]
        self.invoke(*ref, dst=portrait)
        self.blocked(*self.approve, *ref, "--budget", "0", dst=portrait)
        self.blocked("--approve", *ref, "--budget", "1", dst=portrait)
        self.blocked(*self.approve, *ref, "--budget", "1", dst=self.photo)
        link = self.shot / "link.png"
        link.symlink_to(self.photo)
        self.blocked(*self.approve, "--ref", link)
        other = self.character.parent / "乙"
        other.mkdir()
        self.blocked(*self.approve, *ref, "--budget", "1", dst=other / "设定.png")
        self.blocked(*self.approve, *(ref * 5), "--budget", "1", dst=portrait)
        self.call.assert_not_called()
        self.invoke(*self.approve, *ref, "--budget", "0.50", dst=portrait)
        self.assertTrue(portrait.exists())
        self.assertGreater(spent_yuan(self.character)[0], 0)
        self.assertEqual(ledger_read(self.fd), [])
        self.assertEqual(ledger_read(self.character)[0]["refs_sha256"], [sha256(self.photo)])
        self.blocked(*self.approve, *ref, "--budget", "0.50", dst=portrait)
        self.blocked(*self.approve, *ref, dst=portrait)
        self.call.assert_called_once()

    def test_new_character_photo_only_sends_explicit_inputs(self):
        other = self.photo.parent / "未选中.png"
        other.write_bytes(self.photo.read_bytes())
        self.invoke("--ref", self.photo, *self.approve, dst=self.character / "多角度.png")
        cmd = self.call.call_args.args[0]
        self.assertEqual(cmd.count("--input"), 1)
        self.assertIn(str(self.photo), cmd)
        self.assertNotIn(str(other), cmd)

    def test_transparent_versioned_png_usage_and_video_isolation(self):
        picture = Image.new("RGBA", (512, 512), "green")
        picture.putpixel((0, 0), (0, 0, 0, 0))
        self.call.return_value = response(picture, {"total_input_tokens": 170, "total_thought_tokens": 200,
            "output_tokens_by_modality": [{"modality": "image", "tokens": 1120}, {"modality": "text", "tokens": 50}]})
        self.out.write_bytes(b"old")
        self.invoke(*self.approve, "--aspect", "3:4", "--background", "transparent")
        self.assertEqual(self.out.read_bytes(), b"old")
        dst = self.shot / "last_v2.png"
        self.assertTrue(dst.is_file())
        cmd = self.call.call_args.args[0]
        self.assertEqual(cmd[:5], ["gemini-api", "image", "--stdin", "-m", "gemini-nano-banana-3"])
        self.assertIn("3:4", cmd)
        self.assertIn("transparent", cmd)
        self.assertIn("--auto-continue=false", cmd)
        self.assertIn("- 测试单张", self.call.call_args.kwargs["input"])
        first, last = ledger_read(self.fd)
        self.assertEqual(last["cost_basis"], "usage")
        self.assertEqual(last["cost_usd"], 0.03573)
        self.assertEqual(spent_yuan(self.fd), (0.26, 0))
        self.assertEqual(last["sha256"], sha256(dst))
        self.assertNotIn("base64", (self.fd / "ledger.jsonl").read_text())
        self.assertEqual(first["approved_by"], self.approve[-1])
        self.assertIsNone(video_gen.latest_task(self.shot))
        with self.assertRaises(SystemExit):
            video_gen.wait(self.shot, first["task_id"])
        video_gen.cmd_spend(argparse.Namespace(film=str(self.fd)))
        self.assertIn("生图", self.stdout.getvalue())
        self.assertIn("($0.03573)", self.stdout.getvalue())

        # 回执未带分模态 usage 时暂按预估入账，spend 明细同样展示预估金额而非 ¥-
        self.call.return_value = response(picture, usage=None)
        self.invoke(*self.approve, "--aspect", "3:4", "--background", "transparent")
        est_entry = ledger_read(self.fd)[-1]
        self.assertEqual(est_entry["cost_basis"], "estimate")
        self.assertGreater(est_entry["cost_yuan"], 0)
        self.stdout.truncate(0)
        self.stdout.seek(0)
        video_gen.cmd_spend(argparse.Namespace(film=str(self.fd)))
        self.assertIn(f"暂按预估 ¥{est_entry['cost_yuan']}", self.stdout.getvalue())
        self.assertNotIn("暂按预估 ¥-", self.stdout.getvalue())

    def test_mask_pixel_preservation(self):
        base, mask = self.shot / "base.png", self.shot / "mask.png"
        Image.new("RGB", (512, 512), "blue").save(base)
        self.blocked(*self.approve, "--mask", mask)
        args = [*self.approve, "--ref", base, "--mask", mask]
        for size, color in ((64, "white"), (512, "black"), (512, "gray")):
            Image.new("L", (size, size), color).save(mask)
            self.blocked(*args)
        selection = Image.new("L", (512, 512), 0)
        selection.putpixel((7, 8), 255)
        selection.save(mask)
        self.blocked(*args, "--image-size", "4K")
        self.call.assert_not_called()
        self.invoke(*args)
        self.assertIn("--mask", self.call.call_args.args[0])
        self.assertNotIn("--aspect-ratio", self.call.call_args.args[0])
        with Image.open(self.out) as out:
            self.assertEqual(out.convert("RGB").getpixel((7, 8)), (255, 0, 0))
            self.assertCountEqual(out.convert("RGB").getcolors(), [(1, (255, 0, 0)), (512**2-1, (0, 0, 255))])
        self.assertEqual(ledger_read(self.fd)[0]["mask_sha256"], sha256(mask))

    def test_mask_result_scaled_back_only_when_aspect_matches(self):
        base, mask = self.shot / "base.png", self.shot / "mask.png"
        Image.new("RGB", (1280, 720), "blue").save(base)
        selection = Image.new("L", (1280, 720), 0)
        selection.paste(255, (100, 100, 200, 200))
        selection.save(mask)
        args = [*self.approve, "--ref", base, "--mask", mask]
        self.call.return_value = response(Image.new("RGB", (2720, 1530), "red"))
        self.invoke(*args)
        with Image.open(self.out) as out:
            self.assertEqual(out.size, (1280, 720))
            self.assertCountEqual(out.convert("RGB").getcolors(),
                                  [(100 * 100, (255, 0, 0)), (1280 * 720 - 100 * 100, (0, 0, 255))])
        done = ledger_read(self.fd)[-1]
        self.assertEqual(done["status"], "succeeded")
        self.assertIn("2720×1530", done["note"])
        self.assertIn("还原蒙版外像素", done["note"])

        self.call.return_value = response(Image.new("RGB", (2048, 2048), "red"))
        self.blocked(*args, code=1)
        last = ledger_read(self.fd)[-1]
        self.assertEqual(last["status"], "unknown")
        self.assertTrue((self.shot / "_gemini" / f"{last['task_id']}.candidate.png").is_file())
        self.assertFalse((self.shot / "last_v2.png").exists())

    def test_phone_mpo_photo_sent_as_upright_static_jpeg(self):
        photo = self.character / "ref" / "手机.jpeg"
        exif = Image.Exif()
        exif[0x0112] = 6  # 竖拍，像素横放
        exif[0x010F] = "PhoneMaker"
        Image.new("RGB", (640, 512), "navy").save(photo, format="MPO", save_all=True, exif=exif,
                                                  append_images=[Image.new("RGB", (64, 64), "white")])
        with Image.open(photo) as im:
            self.assertEqual((im.format, im.n_frames), ("MPO", 2))
        digest = sha256(photo)
        sent = []

        def cli(cmd, **kw):
            path = Path(cmd[cmd.index("--input") + 1])
            with Image.open(path) as im:
                sent.append((path, im.format, im.size, len(im.getexif())))
            return response()

        self.call.side_effect = cli
        portrait = self.character / "设定_手机.png"
        self.invoke("--ref", photo, dst=portrait)
        self.assertIn("MPO", self.stdout.getvalue())
        self.invoke(*self.approve, "--ref", photo, dst=portrait)
        path, *info = sent[0]
        self.assertEqual(info, ["JPEG", (512, 640), 0])
        self.assertFalse(path.exists())  # 临时副本随调用结束清理
        self.assertEqual(sha256(photo), digest)
        self.assertEqual(ledger_read(self.character)[0]["refs_sha256"], [digest])

    def test_unverified_response_and_reconciliation(self):
        self.call.side_effect = subprocess.TimeoutExpired(cmd=[], timeout=300)
        self.blocked(*self.approve, code=1)
        self.assertGreater(spent_yuan(self.fd)[1], 0)
        tid = ledger_read(self.fd)[0]["task_id"]
        args = [str(self.fd), tid, "--cost-yuan", "0", "--note", "已核对未扣费"]
        painter.settle(args)
        self.assertEqual(spent_yuan(self.fd), (0, 0))
        with self.assertRaises(SystemExit):
            painter.settle(args)
        self.call.side_effect = None
        self.call.return_value = response()
        self.blocked(*self.approve, "--background", "transparent", code=1)
        self.assertFalse(self.out.exists())
        tid = ledger_read(self.fd)[-1]["task_id"]
        self.assertTrue((self.shot / "_gemini" / f"{tid}.candidate.png").is_file())
        painter.settle([str(self.fd), tid, "--cost-yuan", "0.4", "--note", "账单有扣费"])
        self.assertEqual(spent_yuan(self.fd), (0.4, 0))
        self.assertEqual(self.call.call_count, 2)

    def test_error_classification_and_no_raw_logs(self):
        # stderr 有非空前缀、错误标记在 stdout JSON 中时仍能准确分类，且明确限流/账单拒绝会释放预占
        self.call.return_value = subprocess.CompletedProcess(
            [], 1, '{"error":{"status":"RESOURCE_EXHAUSTED","detail":"private-diagnostic"}}', "CLI warning"
        )
        self.blocked(*self.approve, code=4, dst=self.shot / "4.png")
        self.assertEqual(spent_yuan(self.fd), (0, 0))

        self.call.return_value = subprocess.CompletedProcess([], 1, "", "enable billing private-diagnostic")
        self.blocked(*self.approve, code=3, dst=self.shot / "3.png")
        self.assertEqual(spent_yuan(self.fd), (0, 0))

        # 限流恢复后可用完全相同的输出与提示词重提，不会被已释放的记录拦截
        self.call.return_value = response()
        self.invoke(*self.approve, dst=self.shot / "4.png")
        self.assertTrue((self.shot / "4.png").is_file())
        confirmed, _ = spent_yuan(self.fd)

        # 未知错误仍保留 unknown 预占，待核实账单
        self.call.return_value = subprocess.CompletedProcess([], 1, "", "unknown private-diagnostic")
        self.blocked(*self.approve, code=1, dst=self.shot / "1.png")
        self.assertGreater(spent_yuan(self.fd)[1], 0)
        self.assertEqual(spent_yuan(self.fd)[0], confirmed)
        self.assertNotIn("private-diagnostic", self.stderr.getvalue())
        self.assertNotIn("private-diagnostic", (self.fd / "ledger.jsonl").read_text())
        self.assertEqual([p.name for p in self.shot.glob("*.png")], ["4.png"])
        self.assertEqual(self.call.call_count, 4)

    def test_identical_unresolved_image_blocked_until_settled(self):
        self.call.side_effect = subprocess.TimeoutExpired(cmd=[], timeout=300)
        self.blocked(*self.approve, code=1)
        tid = ledger_read(self.fd)[0]["task_id"]
        self.call.side_effect = None
        self.invoke()  # 仅报价不写账本，也不调用 CLI
        self.blocked(*self.approve)
        self.assertIn(tid, self.stderr.getvalue())
        self.call.assert_called_once()
        self.assertEqual(len(ledger_read(self.fd)), 1)
        self.assertEqual(len(list((self.shot / "_gemini").iterdir())), 1)
        painter.settle([str(self.fd), tid, "--cost-yuan", "0", "--note", "离线核实未扣费"])
        self.invoke(*self.approve)
        self.assertEqual(self.call.call_count, 2)
        self.assertTrue(self.out.exists())

    def test_film_route_independent_of_video(self):
        with patch.object(film, "FILMS", self.fd.parent):
            for route in ("hybrid", "codex", "gemini"):
                with patch.object(sys, "argv", ["film.py", "new", route, "--length", "10", "--budget", "5",
                                               "--model", "mini", "--image-route", route]):
                    film.main()
                d = self.fd.parent / route
                data = load_json(d / "film.json")
                self.assertEqual((data["image_route"], data["default_model"]), (route, "mini"))
                film.cmd_add_shots(argparse.Namespace(film=str(d), shots=["S01"]))
                for file in ("我的要求.md", "04_shots/S01/plan.md"):
                    self.assertIn(film.IMAGE_ROUTES[route], (d / file).read_text(encoding="utf-8"))

    def test_new_and_legacy_films_use_hybrid_without_migration(self):
        with patch.object(film, "FILMS", self.fd.parent), patch.object(
            sys, "argv", ["film.py", "new", "new", "--length", "10", "--budget", "1", "--model", "omni"]
        ):
            film.main()
        new = load_json(self.fd.parent / "new" / "film.json")
        self.assertEqual(new["image_route"], "hybrid")
        self.assertEqual(set(new["gates"]), {"story", "style"})
        original = sha256(self.fd / "film.json")
        film.cmd_add_shots(argparse.Namespace(film=str(self.fd), shots=["S02"]))
        plan = self.fd / "04_shots/S02/plan.md"
        self.assertIn(film.IMAGE_ROUTES["hybrid"], plan.read_text(encoding="utf-8"))
        self.assertEqual(sha256(self.fd / "film.json"), original)
        self.call.assert_not_called()

    def test_pending_image_reserves_video_budget_until_settled(self):
        self.config(ratio="16:9")
        for name in ("first.png", "last.png"):
            Image.new("RGB", (160, 90)).save(self.shot / name)
        (self.shot / "prompt.txt").write_text("离线测试", encoding="utf-8")
        video_gen.register_review(self.shot, "通过")
        args = argparse.Namespace(shot=str(self.shot), duration=5, model="mini", resolution="720p", approve=False)
        cost = video_gen.cmd_quote(args, quiet=True)[3]["yuan"]
        self.config(ratio="16:9", budget_yuan=cost)
        self.call.side_effect = subprocess.TimeoutExpired(cmd=[], timeout=300)
        self.blocked(*self.approve, code=1)
        with self.assertRaises(SystemExit) as exc:
            video_gen.cmd_submit(args)
        self.assertEqual(exc.exception.code, 2)
        self.assertIn("超预算", self.stdout.getvalue())
        tid = ledger_read(self.fd)[0]["task_id"]
        painter.settle([str(self.fd), tid, "--cost-yuan", "0", "--note", "离线核实未扣费"])
        video_gen.cmd_submit(args)
        self.assertIn("只报价", self.stdout.getvalue())
        self.call.assert_called_once()

    def test_jpeg_webp_corrupt_and_bomb_inputs(self):
        jpg = self.character / "ref" / "照片.jpg"
        webp = self.character / "ref" / "照片.webp"
        Image.new("RGB", (512, 512), "navy").save(jpg, format="JPEG")
        Image.new("RGB", (512, 512), "teal").save(webp, format="WEBP")
        portrait = self.character / "设定_写实.png"
        self.invoke("--ref", jpg, "--ref", webp, dst=portrait)
        self.assertIn("原始参考照 2 张", self.stdout.getvalue())

        bad_jpg = self.character / "ref" / "截断.jpg"
        bad_jpg.write_bytes(jpg.read_bytes()[:-120])
        self.blocked("--ref", bad_jpg, dst=portrait)

        with patch.object(Image, "MAX_IMAGE_PIXELS", 100):
            self.blocked("--ref", jpg, dst=portrait)
        with patch.dict(painter.CONFIG, {"max_inline_bytes": 100}):
            self.blocked("--ref", jpg, dst=portrait)
        self.assertFalse((self.character / "ledger.jsonl").exists())
        self.call.assert_not_called()

    def test_character_ref_limit_in_film_and_no_empty_ledger_on_validation_error(self):
        fresh = self.character.parent / "新角色"
        (fresh / "ref").mkdir(parents=True)
        jpg = fresh / "ref" / "照片.jpg"
        Image.new("RGB", (512, 512), "blue").save(jpg)
        dst_fresh = fresh / "设定.png"
        # 本地参数或预算校验失败时，不在新角色目录下留下 0 字节 ledger.jsonl
        self.blocked("--approve", "--ref", jpg, dst=dst_fresh)
        self.blocked(*self.approve, "--ref", jpg, "--budget", "0", dst=dst_fresh)
        self.blocked(*self.approve, "--ref", jpg, "--budget", "0.01", dst=dst_fresh)
        self.assertFalse((fresh / "ledger.jsonl").exists())

        # 片内引用项目级角色设定图同样受 4 张角色参考上限约束，片内非角色参考图不受误伤
        char_sheets = []
        for i in range(5):
            p = self.character / f"设定_{i}.png"
            Image.new("RGB", (512, 512), "purple").save(p)
            char_sheets.append(p)
        five_refs = [x for p in char_sheets for x in ("--ref", p)]
        self.blocked(*five_refs)

        prop = self.fd / "03_style" / "characters" / "道具.png"
        sample = self.fd / "03_style" / "samples" / "样帧.png"
        for p in (prop, sample):
            p.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (512, 512), "orange").save(p)
        four_plus_scene = [x for p in (*char_sheets[:4], prop, sample) for x in ("--ref", p)]
        self.invoke(*four_plus_scene)
        self.assertIn("参考图 6 张（角色参考 4 张，原始参考照 0 张）", self.stdout.getvalue())

        # 蒙版修图时首张底图不占用 4 张角色参考配额，且 usage 中 total_thought_tokens 为 null 时仍按用量入账
        mask = fresh / "mask.png"
        m = Image.new("L", (512, 512), 0)
        m.putpixel((2, 2), 255)
        m.save(mask)
        base_sheet = fresh / "底图.png"
        Image.new("RGB", (512, 512), "white").save(base_sheet)
        self.call.return_value = response(
            Image.new("RGB", (512, 512), "red"),
            {"total_input_tokens": 200, "total_thought_tokens": None,
             "output_tokens_by_modality": [{"modality": "image", "tokens": 1680}, {"modality": "text", "tokens": 20}]},
        )
        self.invoke(*self.approve, "--ref", base_sheet, *[x for p in char_sheets[:4] for x in ("--ref", p)],
                    "--mask", mask, "--budget", "2", dst=dst_fresh)
        self.assertEqual(ledger_read(fresh)[-1]["cost_basis"], "usage")


if __name__ == "__main__":
    unittest.main()
