"""离线测试。合成占位图，拦截所有视频任务请求，不使用密钥。"""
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
import film
import post
import video_gen
from common import ledger_append, ledger_read, load_json, save_json, sha256, spent_yuan


class SubmissionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.shot = self.root / "04_shots" / "S01"
        self.shot.mkdir(parents=True)
        self.args = argparse.Namespace(shot=str(self.shot), duration=5, model="mini", resolution="720p",
                                       audio=True, seed=None, approve=True, approved_by="同意本次报价",
                                       no_wait=True)
        for name in ("first.png", "last.png"):
            Image.new("RGB", (160, 90)).save(self.shot / name)
        (self.shot / "prompt.txt").write_text("测试镜头", encoding="utf-8")
        self.budget(100)
        self.http = self.enterContext(patch.object(video_gen, "http", return_value={"id": "test-task"}))
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.enterContext(contextlib.redirect_stderr(io.StringIO()))
        video_gen.cmd_review(argparse.Namespace(shot=str(self.shot), verdict="通过", note="离线测试"))
        self.price = video_gen.cmd_quote(self.args, quiet=True)[3]["yuan"]

    def budget(self, value):
        save_json(self.root / "film.json", {"budget_yuan": value, "ratio": "16:9"})

    def assert_blocked(self):
        with self.assertRaises(SystemExit) as exc:
            video_gen.cmd_submit(self.args)
        self.assertEqual(exc.exception.code, 2)
        self.http.assert_not_called()

    def test_zero_missing_and_invalid_budget(self):
        for value in (0, -1, None, True, "100", float("nan"), float("inf")):
            with self.subTest(value=value):
                self.budget(value)
                self.assert_blocked()
        save_json(self.root / "film.json", {})
        self.assert_blocked()

    def test_invalid_budget_rejected_before_creating_film(self):
        with patch.object(film, "FILMS", self.root):
            for value in (-1, float("inf"), float("nan")):
                with self.assertRaises(SystemExit):
                    film.cmd_new(argparse.Namespace(name="invalid", budget=value))
            self.assertFalse((self.root / "invalid").exists())

    def test_invalid_ratio_rejected_before_creating_film(self):
        with patch.object(film, "FILMS", self.root):
            for ratio in ("0:9", "9:0", "16x9"):
                with self.subTest(ratio=ratio), self.assertRaises(SystemExit):
                    film.cmd_new(argparse.Namespace(name="invalid", budget=0, model="mini", ratio=ratio))
            self.assertFalse((self.root / "invalid").exists())

    def test_supported_frame_sizes_match_offline_video_quote(self):
        for ratio, size in video_gen.CFG["dimensions"]["2.0"]["720p"].items():
            with self.subTest(ratio=ratio):
                save_json(self.root / "film.json", {"budget_yuan": 100, "ratio": ratio})
                Image.new("RGB", tuple(size)).save(self.shot / "first.png")
                _, _, quoted_ratio, quote = video_gen.cmd_quote(self.args, quiet=True)
                self.assertEqual((quoted_ratio, [quote["width"], quote["height"]]), (ratio, size))
        self.http.assert_not_called()

    def test_model_required_when_creating_film(self):
        with patch.object(film, "FILMS", self.root):
            # CLI 未传 --model 时直接由 argparse 拦截，不会默认落到 mini
            with patch.object(sys, "argv", ["film.py", "new", "no_model_cli", "--length", "30", "--budget", "50"]):
                with self.assertRaises(SystemExit) as exc:
                    film.main()
                self.assertEqual(exc.exception.code, 2)
            self.assertFalse((self.root / "no_model_cli").exists())

            # 直接调用 cmd_new 缺省或为空模型时同样拦截
            for bad_model in (None, "", "unknown"):
                with self.subTest(model=bad_model), self.assertRaises(SystemExit) as exc:
                    ns = argparse.Namespace(name="no_model_fn", length=30, ratio="16:9", budget=50,
                                            music="无", subtitles="无", model=bad_model)
                    film.cmd_new(ns)
                self.assertEqual(exc.exception.code, 2)
            self.assertFalse((self.root / "no_model_fn").exists())

            # 显式传入 --model 时正常创建并写入 film.json 与 我的要求.md
            with patch.object(sys, "argv", ["film.py", "new", "with_omni", "--length", "24",
                                            "--ratio", "16:9", "--budget", "40", "--model", "omni"]):
                film.main()
            self.assertEqual(load_json(self.root / "with_omni" / "film.json")["default_model"], "omni")
            self.assertIn("视频模型：omni", (self.root / "with_omni" / "我的要求.md").read_text(encoding="utf-8"))

    def test_startup_prompt_lists_each_configured_video_model(self):
        prompt = Path(__file__).resolve().parents[1] / "prompts" / "00_开工.md"
        rows = [line.strip() for line in prompt.read_text(encoding="utf-8").splitlines()]
        for alias in film.video_models():
            with self.subTest(model=alias):
                options = [row for row in rows if row.startswith(f"- `{alias}`")]
                self.assertEqual(len(options), 1)
                lo, hi = video_gen.model_info(alias)["duration"]
                self.assertIn(f"{lo}–{hi} 秒", options[0])
                self.assertIn("/秒", options[0])

    def test_pending_and_completed_charges_count_together(self):
        ledger_append(self.root, {"task_id": "a", "status": "succeeded", "cost_yuan": 1})
        ledger_append(self.root, {"task_id": "b", "status": "submitted", "estimate_yuan": 2})
        self.budget(round(self.price + 2.99, 2))
        self.assert_blocked()
        self.budget(round(self.price + 3, 2))
        video_gen.cmd_submit(self.args)
        self.http.assert_called_once()
        self.assertEqual(ledger_read(self.root)[-1]["approved_by"], self.args.approved_by)
        self.http.reset_mock()
        self.assert_blocked()

    def test_no_proxy_or_placeholder_approval(self):
        for quote in ("", "  ", "用户原话", "代理：依据偏好批准", "代理 agent 同意"):
            with self.subTest(quote=quote):
                self.args.approved_by = quote
                self.assert_blocked()

    def test_quotation_does_not_submit(self):
        self.args.approve = False
        video_gen.cmd_submit(self.args)
        self.http.assert_not_called()
        self.assertEqual(ledger_read(self.root), [])

    def test_review_hash_still_required(self):
        (self.shot / "prompt.txt").write_text("审核后改动", encoding="utf-8")
        self.assert_blocked()

    def test_omni_quote_and_submit_records_ledger_and_prompt_binding(self):
        self.args.model = "omni"
        self.args.duration = 3  # Omni 支持 3 秒短镜
        # 以 '-' 开头的英文提示词也必须通过 --stdin 正常发送，不被当成 CLI flag
        (self.shot / "prompt.txt").write_text("- Style: clean 2D hand-drawn animation", encoding="utf-8")
        video_gen.cmd_review(argparse.Namespace(shot=str(self.shot), verdict="通过", note="连字符开头测试"))
        orig_hash = sha256(self.shot / "prompt.txt")
        model, res, ratio, est = video_gen.cmd_quote(self.args, quiet=True)
        self.assertEqual((model["id"], res, ratio, est["tokens"]), ("gemini-omni-1.2-flash", "720p", "16:9", 3 * 5792))
        self.assertGreater(est["usd"], 0)
        self.assertGreater(est["yuan"], 0)

        fake_proc = subprocess.CompletedProcess(
            ["gemini-api"], 0, json.dumps({"kind": "video", "response_id": "v1_omni_task_001", "status": "queued"}), "")
        with patch.object(video_gen, "gemini_cli", return_value=fake_proc) as gcli:
            video_gen.cmd_submit(self.args)
            gcli.assert_called_once()
            cli_args = gcli.call_args[0][0]
            cli_kwargs = gcli.call_args[1]
            self.assertEqual(cli_args[:2], ["video", "--stdin"])
            self.assertIn("-o", cli_args)
            self.assertIn("json", cli_args)
            self.assertIn("--async", cli_args)
            self.assertIn('{"response_format": {"duration": "3s"}}', cli_args)
            self.assertTrue(cli_kwargs["input_text"].startswith("- Style:"))

        self.http.assert_not_called()
        # 磁盘 prompt.txt 不得被改动，审核哈希保持有效
        self.assertEqual(sha256(self.shot / "prompt.txt"), orig_hash)
        req = load_json(self.shot / "tasks" / "v1_omni_task_001.request.json")["request"]
        self.assertIn("Use the first image as the starting frame and the second image as the final frame.",
                      req["prompt_sent"])
        self.assertIn("Single continuous unbroken shot", req["prompt_sent"])
        entry = ledger_read(self.root)[-1]
        self.assertEqual((entry["provider"], entry["task_id"]), ("gemini", "v1_omni_task_001"))
        self.assertEqual(spent_yuan(self.root), (0.0, est["yuan"]))

    def test_omni_missing_id_or_timeout_freezes_budget_as_unknown(self):
        self.args.model = "omni"
        est_yuan = video_gen.cmd_quote(self.args, quiet=True)[3]["yuan"]

        # 1) 返回非 v1_ 文本时不得误把最后一行当成任务 ID，且必须写 unknown 冻结预算
        garbage_proc = subprocess.CompletedProcess(["gemini-api"], 0, "unexpected warning line\n", "")
        with patch.object(video_gen, "gemini_cli", return_value=garbage_proc):
            with self.assertRaises(SystemExit) as exc:
                video_gen.cmd_submit(self.args)
            self.assertEqual(exc.exception.code, 1)
        last = ledger_read(self.root)[-1]
        self.assertEqual(last["status"], "unknown")
        self.assertTrue(last["task_id"].startswith("unknown-omni-"))
        self.assertEqual(spent_yuan(self.root), (0.0, est_yuan))
        self.assertEqual(len(list((self.shot / "tasks").glob("*.uncertain.json"))), 1)

        # 同一笔不能直接重提，即使整片剩余预算够用。
        with patch.object(video_gen, "gemini_cli") as gcli, self.assertRaises(SystemExit) as exc:
            video_gen.cmd_submit(self.args)
        self.assertEqual(exc.exception.code, 2)
        gcli.assert_not_called()
        self.assertEqual(spent_yuan(self.root), (0, est_yuan))

        # 2) 不同材料通过审核后独立提交，超时同样冻结第二笔预估。
        (self.shot / "prompt.txt").write_text("第二版测试镜头", encoding="utf-8")
        video_gen.register_review(self.shot, "通过")
        with patch.object(video_gen, "gemini_cli",
                          side_effect=subprocess.TimeoutExpired(cmd=["gemini-api"], timeout=180)):
            with self.assertRaises(SystemExit) as exc:
                video_gen.cmd_submit(self.args)
            self.assertEqual(exc.exception.code, 1)
        self.assertEqual(spent_yuan(self.root), (0.0, round(est_yuan * 2, 2)))

    def test_omni_constraints_duration_ratio_seed_no_audio_and_size(self):
        self.args.model = "omni"
        with patch.object(video_gen, "gemini_cli") as gcli:
            for bad_dur in (2, 11, 15):
                with self.subTest(duration=bad_dur):
                    self.args.duration = bad_dur
                    with self.assertRaises(SystemExit) as exc:
                        video_gen.cmd_submit(self.args)
                    self.assertEqual(exc.exception.code, 2)
            self.args.duration = 5

            # --seed 与 --no-audio 均应在预检拦截
            self.args.seed = 42
            with self.assertRaises(SystemExit) as exc:
                video_gen.cmd_submit(self.args)
            self.assertEqual(exc.exception.code, 2)
            self.args.seed = None

            self.args.audio = False
            with self.assertRaises(SystemExit) as exc:
                video_gen.cmd_submit(self.args)
            self.assertEqual(exc.exception.code, 2)
            self.args.audio = True

            # 首尾帧总大小超过内联上限应在预检拦截
            with patch.dict(video_gen.OMNI, {"max_inline_bytes": 100}):
                with self.assertRaises(SystemExit) as exc:
                    video_gen.cmd_submit(self.args)
                self.assertEqual(exc.exception.code, 2)

            # 4:3 画幅在 Omni 上不支持
            for name in ("first.png", "last.png"):
                Image.new("RGB", (160, 120)).save(self.shot / name)
            save_json(self.root / "film.json", {"budget_yuan": 100, "ratio": "4:3"})
            video_gen.cmd_review(argparse.Namespace(shot=str(self.shot), verdict="通过", note="4:3 离线测试"))
            with self.assertRaises(SystemExit) as exc:
                video_gen.cmd_submit(self.args)
            self.assertEqual(exc.exception.code, 2)
            gcli.assert_not_called()

        # 立项时若选 omni + 4:3 也直接拦截
        with patch.object(film, "FILMS", self.root):
            with self.assertRaises(SystemExit) as exc:
                film.cmd_new(argparse.Namespace(name="bad_ratio", length=20, ratio="4:3", budget=50,
                                                music="无", subtitles="无", model="omni"))
            self.assertEqual(exc.exception.code, 2)
            self.assertFalse((self.root / "bad_ratio").exists())

    def test_omni_wait_billing_states_and_rate_limit_vs_arrears(self):
        tid = "v1_omni_wait_01"
        ledger_append(self.root, {"task_id": tid, "shot": "S01", "provider": "gemini", "status": "submitted",
                                  "estimate_usd": 0.35, "estimate_yuan": 2.54})
        polls = [
            {"id": tid, "status": "in_progress", "model": "gemini-omni-1.2-flash"},
            {"id": tid, "status": "completed", "model": "gemini-omni-1.2-flash",
             "usage": {"total_output_tokens": 28960, "total_input_tokens": 2000}},
        ]

        def fake_cli(args, timeout=300, input_text=None, raise_on_timeout=False, **_kw):
            if args[:2] == ["agent", "status"]:
                return subprocess.CompletedProcess(["gemini-api"], 0, json.dumps(polls.pop(0)), "")
            if args[:2] == ["video", "--resume"]:
                out_idx = args.index("--out") + 1
                dst = Path(args[out_idx])
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(b"fake-mp4")
                return subprocess.CompletedProcess(["gemini-api"], 0,
                                                   json.dumps({"kind": "video", "path": str(dst), "status": "completed"}), "")
            raise AssertionError(f"unexpected args: {args}")

        with patch.object(video_gen, "gemini_cli", side_effect=fake_cli):
            video_gen.wait(self.shot, tid, poll=0)

        confirmed_1, pending_1 = spent_yuan(self.root)
        self.assertEqual(pending_1, 0.0)
        self.assertGreater(confirmed_1, 2.5)
        self.assertTrue((self.shot / "takes" / "take1.mp4").exists())
        self.assertTrue((self.shot / "tasks" / f"{tid}.result.json").exists())

        # 1) 明确无 token 的 failed 任务应释放 pending 预估费用
        tid_fail = "v1_omni_fail_02"
        ledger_append(self.root, {"task_id": tid_fail, "shot": "S01", "provider": "gemini", "status": "submitted",
                                  "estimate_usd": 0.35, "estimate_yuan": 2.54})
        fail_meta = {"id": tid_fail, "status": "failed", "error": {"message": "safety blocked"}}
        with patch.object(video_gen, "gemini_cli",
                          return_value=subprocess.CompletedProcess(["gemini-api"], 0, json.dumps(fail_meta), "")):
            with self.assertRaises(SystemExit) as exc:
                video_gen.wait(self.shot, tid_fail, poll=0)
            self.assertEqual(exc.exception.code, 1)
        self.assertEqual(spent_yuan(self.root), (confirmed_1, 0.0))

        # 2) budget_exceeded / incomplete：不误报成账户欠费（退出码 1 而非 3）；
        #    无 usage 时保留 unknown 占用，有 usage 时按实际 token 计入 confirmed
        tid_ambig = "v1_omni_budget_03"
        ledger_append(self.root, {"task_id": tid_ambig, "shot": "S01", "provider": "gemini", "status": "submitted",
                                  "estimate_usd": 0.35, "estimate_yuan": 2.54})
        ambig_meta = {"id": tid_ambig, "status": "budget_exceeded"}
        err_ambig = io.StringIO()
        with patch.object(video_gen, "gemini_cli",
                          return_value=subprocess.CompletedProcess(["gemini-api"], 0, json.dumps(ambig_meta), "")), \
             contextlib.redirect_stderr(err_ambig):
            with self.assertRaises(SystemExit) as exc:
                video_gen.wait(self.shot, tid_ambig, poll=0)
            self.assertEqual(exc.exception.code, 1)
        self.assertIn("非账户欠费", err_ambig.getvalue())
        self.assertEqual(spent_yuan(self.root), (confirmed_1, 2.54))

        tid_partial = "v1_omni_incomplete_04"
        ledger_append(self.root, {"task_id": tid_partial, "shot": "S01", "provider": "gemini", "status": "submitted",
                                  "estimate_usd": 0.35, "estimate_yuan": 2.54})
        partial_meta = {"id": tid_partial, "status": "incomplete",
                        "usage": {"total_output_tokens": 10000, "total_input_tokens": 1000}}
        with patch.object(video_gen, "gemini_cli",
                          return_value=subprocess.CompletedProcess(["gemini-api"], 0, json.dumps(partial_meta), "")):
            with self.assertRaises(SystemExit) as exc:
                video_gen.wait(self.shot, tid_partial, poll=0)
            self.assertEqual(exc.exception.code, 1)
        confirmed_2, pending_2 = spent_yuan(self.root)
        self.assertGreater(confirmed_2, confirmed_1)
        self.assertEqual(pending_2, 2.54)

        mock_key = "AIza" + "x" * 35  # 合成脱敏用例，避免在源码保存完整的密钥样式串
        # 3) 429 RESOURCE_EXHAUSTED（含官方常见文案 "check your plan and billing details"）应判为限流（退出码 4），而非欠费（3）
        with patch.object(video_gen, "gemini_bin", return_value="/usr/bin/gemini-api"), \
             patch.object(video_gen.subprocess, "run",
                          return_value=subprocess.CompletedProcess(
                              ["gemini-api"], 1, "",
                              "429 RESOURCE_EXHAUSTED: You exceeded your current quota, please check your plan and billing details. "
                              f"https://ai.google.dev/gemini-api/docs/rate-limits key={mock_key}")):
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf), self.assertRaises(SystemExit) as exc:
                video_gen.gemini_cli(["video", "test"])
            self.assertEqual(exc.exception.code, 4)
            self.assertNotIn(mock_key, err_buf.getvalue())
            self.assertIn("[REDACTED_KEY]", err_buf.getvalue())

        # 4) 真正未开通付费层或触达花费上限才退出码 3
        with patch.object(video_gen, "gemini_bin", return_value="/usr/bin/gemini-api"), \
             patch.object(video_gen.subprocess, "run",
                          return_value=subprocess.CompletedProcess(
                              ["gemini-api"], 1, "",
                              "403 PERMISSION_DENIED: gemini-omni-1.2-flash is only available on the paid tier")):
            with self.assertRaises(SystemExit) as exc:
                video_gen.gemini_cli(["video", "test"])
            self.assertEqual(exc.exception.code, 3)

    def run_wait_with_real_cli(self, tid, returncode, stdout, stderr):
        """不替换 gemini_cli，只替换底层 subprocess.run，走真实的退出码判断。"""
        err_buf = io.StringIO()
        with patch.object(video_gen, "gemini_bin", return_value="/usr/bin/gemini-api"), \
             patch.object(video_gen.subprocess, "run",
                          return_value=subprocess.CompletedProcess(["gemini-api"], returncode, stdout, stderr)) as run, \
             contextlib.redirect_stderr(err_buf), self.assertRaises(SystemExit) as exc:
            video_gen.wait(self.shot, tid, poll=0)
        return exc.exception.code, err_buf.getvalue(), run

    def test_omni_wait_records_failed_state_when_cli_exits_1(self):
        # 2026-12-20 实测：任务被安全过滤时 agent status 退出码 1，stdout 是 --jq 的状态 JSON（error 为 null），
        # 原因在 stderr 的 JSON 里。以前脚本见非 0 直接退出，账本一直停在 submitted。
        tid = "v1_omni_safety_05"
        ledger_append(self.root, {"task_id": tid, "shot": "S01", "provider": "gemini", "status": "submitted",
                                  "estimate_usd": 0.49, "estimate_yuan": 3.55})
        self.assertEqual(spent_yuan(self.root), (0.0, 3.55))
        status_out = json.dumps({"error": None, "id": tid, "model": "gemini-omni-1.2-flash",
                                 "status": "failed", "usage": None}, indent=2)
        safety_msg = ("Unable to show the generated video. The video was filtered out because it violated "
                      "Google's [Generative AI Prohibited Use policy](https://policies.google.com/terms/generative-ai/"
                      "use-policy). Try rephrasing the prompt. Please modify input and try again.")
        status_err = json.dumps({
            "error": [{"code": "safety", "message": safety_msg}],
            "error_reason": "CLI_OUTCOME_FAILED", "error_type": "runtime_error", "exit_code": 1,
            "hints": ["Re-run with --debug for the full failure detail"],
            "message": f'agent status ended in failure state "failed": {safety_msg}', "state": "failed",
        }, indent=2)
        code, err, run = self.run_wait_with_real_cli(tid, 1, status_out, status_err)
        self.assertEqual(code, 1)
        self.assertIn("安全过滤", err)
        self.assertEqual(run.call_count, 1)  # 失败任务不去下载
        entry = ledger_read(self.root)[-1]
        self.assertEqual((entry["task_id"], entry["status"]), (tid, "failed"))
        self.assertEqual(entry["error"][0]["code"], "safety")
        result = load_json(self.shot / "tasks" / f"{tid}.result.json")
        self.assertEqual(result["error"][0]["code"], "safety")
        self.assertEqual(spent_yuan(self.root), (0.0, 0.0))

        # 失败终态的原因是未开付费层：先记账，再退出码 3
        tid_paid = "v1_omni_paid_06"
        ledger_append(self.root, {"task_id": tid_paid, "shot": "S01", "provider": "gemini", "status": "submitted",
                                  "estimate_usd": 0.35, "estimate_yuan": 2.54})
        paid_out = json.dumps({"error": None, "id": tid_paid, "status": "failed", "usage": None})
        paid_err = json.dumps({"error": [{"code": "permission_denied",
                                          "message": "gemini-omni-1.2-flash is only available on the paid tier"}]})
        code, _, _ = self.run_wait_with_real_cli(tid_paid, 1, paid_out, paid_err)
        self.assertEqual(code, 3)
        self.assertEqual(ledger_read(self.root)[-1]["status"], "failed")

        # 查询本身失败（stdout 没有状态）时不得改账本：任务仍算生成中，之后可以再 wait
        tid_net = "v1_omni_network_07"
        ledger_append(self.root, {"task_id": tid_net, "shot": "S01", "provider": "gemini", "status": "submitted",
                                  "estimate_usd": 0.35, "estimate_yuan": 2.54})
        code, _, _ = self.run_wait_with_real_cli(tid_net, 1, "", "dial tcp: connection reset by peer")
        self.assertEqual(code, 1)
        self.assertEqual(ledger_read(self.root)[-1]["status"], "submitted")
        self.assertEqual(spent_yuan(self.root), (0.0, 2.54))
        self.assertFalse((self.shot / "tasks" / f"{tid_net}.result.json").exists())

    def test_placeholder_unknown_skipped_by_wait_and_can_be_voided(self):
        ph = "unknown-omni-1"
        ledger_append(self.root, {"task_id": ph, "shot": "S01", "status": "unknown", "provider": "gemini",
                                  "estimate_yuan": 3.0})
        with self.assertRaises(SystemExit) as exc:  # 只有占位记录时 wait 没东西可查
            video_gen.cmd_wait(argparse.Namespace(shot=str(self.shot), task=None, poll=1))
        self.assertEqual(exc.exception.code, 1)
        ledger_append(self.root, {"task_id": "v1_real", "shot": "S01", "status": "succeeded", "provider": "gemini",
                                  "estimate_yuan": 2.5, "cost_yuan": 2.5})
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(video_gen.latest_task(self.shot), "v1_real")
        self.assertIn(ph, err.getvalue())
        self.assertIn("void", err.getvalue())
        with self.assertRaises(SystemExit) as exc:  # 显式查占位 ID 也会被拦下并给出提示
            video_gen.cmd_wait(argparse.Namespace(shot=str(self.shot), task=ph, poll=1))
        self.assertEqual(exc.exception.code, 2)
        self.assertEqual(spent_yuan(self.root), (2.5, 3.0))

        for task, note in (("v1_real", "核实"), (ph, "  "), ("不存在", "核实")):
            with self.subTest(task=task, note=note), self.assertRaises(SystemExit) as exc:
                video_gen.cmd_void(argparse.Namespace(shot=str(self.shot), task=task, note=note))
            self.assertEqual(exc.exception.code, 2)
        video_gen.cmd_void(argparse.Namespace(shot=str(self.shot), task=ph, note="AI Studio 用量页没有这次请求"))
        self.assertEqual(spent_yuan(self.root), (2.5, 0.0))
        self.assertEqual(ledger_read(self.root)[-1]["status"], "voided")
        self.assertIn("作废状态未知的记录", (self.root / "审核记录.md").read_text(encoding="utf-8"))
        with self.assertRaises(SystemExit):  # 作废过的不能再作废
            video_gen.cmd_void(argparse.Namespace(shot=str(self.shot), task=ph, note="再来一次"))

    def test_post_auto_matrix_respects_bt709_and_defaults_bt601(self):
        self.assertIn("in_color_matrix=bt709",
                      post.to_rgb_filter({"pix_fmt": "yuv420p", "comment": "", "color_space": "bt709", "color_range": "tv"}))
        self.assertIn("in_color_matrix=bt601",
                      post.to_rgb_filter({"pix_fmt": "yuv420p", "comment": "", "color_space": "smpte170m", "color_range": "tv"}))
        self.assertIn("in_color_matrix=bt601",
                      post.to_rgb_filter({"pix_fmt": "yuv420p", "comment": "", "color_space": None, "color_range": "tv"}))


if __name__ == "__main__":
    unittest.main()
