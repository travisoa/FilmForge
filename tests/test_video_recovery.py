"""仅使用临时影片和模拟回执，禁止调用实际生成服务、钥匙串和下载地址。"""
import argparse
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import common
import film
import video_gen as video
from common import ledger_append, ledger_read, ledger_tasks, load_json, save_json, spent_yuan


class VideoRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.film = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.shot = self.film / "04_shots" / "S01"
        self.shot.mkdir(parents=True)
        save_json(self.film / "film.json", {"budget_yuan": 100, "ratio": "16:9"})
        for name in ("first.png", "last.png"):
            Image.new("RGB", (160, 90)).save(self.shot / name)
        (self.shot / "prompt.txt").write_text("模拟镜头", encoding="utf-8")
        self.out = self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.err = self.enterContext(contextlib.redirect_stderr(io.StringIO()))
        self.enterContext(patch.dict(os.environ, {"ARK_API_KEY": "", "GEMINI_API_KEY": ""}))
        self.key = "fake-keychain-" + "sample"
        self.enterContext(patch.object(video, "api_key", return_value=self.key))
        self.enterContext(patch.object(video, "gemini_bin", return_value="fake-cli"))
        self.cli = self.enterContext(patch.object(video.subprocess, "run"))
        self.url = self.enterContext(patch.object(video.urllib.request, "urlopen"))
        self.args = argparse.Namespace(shot=str(self.shot), duration=5, model="mini", resolution="720p",
                                       audio=True, seed=None, approve=True, approved_by="同意这笔测试报价", no_wait=True)
        video.register_review(self.shot, "通过")
        self.price = video.cmd_quote(self.args, quiet=True)[3]["yuan"]

    def submit_error(self, code=1):
        with self.assertRaises(SystemExit) as exc:
            video.cmd_submit(self.args)
        self.assertEqual(exc.exception.code, code, self.err.getvalue())

    def void(self, uid):
        video.cmd_void(argparse.Namespace(shot=self.shot, task=uid, note="模拟控制台核实"))

    def add_placeholder(self, uid, provider="gemini", shot="S01", estimate=2.54):
        ledger_append(self.film, {"task_id": uid, "shot": shot, "status": "unknown", "provider": provider,
                                  "estimate_yuan": estimate, "approved_by": "原审批"})

    def omni_completed(self, usage=None):
        def run(cmd, **kwargs):
            if cmd[1:3] == ["video", "--resume"]:
                Path(cmd[cmd.index("--out") + 1]).write_bytes(b"mock")
                return subprocess.CompletedProcess(cmd, 0, "{}", "")
            self.assertEqual(cmd[1:3], ["agent", "status"])
            meta = {"status": "completed", "id": cmd[3], "usage": usage}
            return subprocess.CompletedProcess(cmd, 0, json.dumps(meta), "")
        self.cli.side_effect = run

    def test_ark_reserves_before_network_and_blocks_only_pending_duplicate(self):
        def timeout(*args, **kwargs):
            self.assertEqual(spent_yuan(self.film), (0, self.price))
            raise TimeoutError("private diagnostic")
        self.url.side_effect = timeout
        self.submit_error()
        uid = ledger_read(self.film)[-1]["task_id"]
        self.assertTrue(uid.startswith("unknown-ark-"))
        self.assertIn("火山方舟", self.err.getvalue())
        self.assertNotIn("private diagnostic", self.err.getvalue())
        self.assertIsNone(video.latest_task(self.shot))
        summary = load_json(self.shot / "tasks" / f"{uid}.uncertain.json")
        self.assertNotIn("base64", json.dumps(summary))
        self.assertEqual(summary["request"]["content"][1]["file"], "first.png")
        self.args.approve = False
        video.cmd_submit(self.args)
        self.args.approve = True
        self.submit_error(2)
        self.url.assert_called_once()
        self.assertEqual(len(ledger_read(self.film)), 1)
        self.void(uid)
        self.assertEqual(spent_yuan(self.film), (0, 0))
        self.url.side_effect = None
        self.url.return_value.__enter__.return_value.read.return_value = b'{"id":"task-ok"}'
        video.cmd_submit(self.args)
        self.assertEqual(spent_yuan(self.film), (0, self.price))
        self.assertEqual(video.latest_task(self.shot), "task-ok")
        self.submit_error(2)
        self.assertEqual(self.url.call_count, 2)
        ledger_append(self.film, {"task_id": "task-ok", "status": "failed"})
        self.url.return_value.__enter__.return_value.read.return_value = b'{"id":"task-new"}'
        video.cmd_submit(self.args)
        self.assertEqual(self.url.call_count, 3)
        self.assertEqual(spent_yuan(self.film), (0, self.price))

    def test_two_concurrent_cli_submissions_send_only_one_request(self):
        # 两个进程使用真实的文件锁，服务端只在临时目录留下调用计数。
        worker = """
import os, sys, time
from pathlib import Path
from unittest.mock import patch
import video_gen as video
sd = Path(sys.argv[2])
(sd / f'ready-{os.getpid()}').touch()
deadline = time.monotonic() + 5
while not (sd / 'go').exists():
    if time.monotonic() > deadline:
        raise RuntimeError('sync timeout')
    time.sleep(0.01)
def mock_http(method, url, body):
    (sd / f'call-{os.getpid()}').touch()
    time.sleep(0.1)
    return {'id': f'mock-{os.getpid()}'}
with patch.object(video, 'http', mock_http), patch.object(video.urllib.request, 'urlopen', side_effect=AssertionError):
    video.main()
"""
        cmd = [sys.executable, "-B", "-c", worker, "submit", str(self.shot), "--duration", "5", "--model", "mini",
               "--no-wait", "--approve", "--approved-by", "离线测试"]
        with contextlib.ExitStack() as stack:
            workers = [stack.enter_context(subprocess.Popen(cmd, cwd=Path(video.__file__).parent,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)) for _ in range(2)]
            deadline = time.monotonic() + 5
            while len(list(self.shot.glob("ready-*"))) != 2 and time.monotonic() < deadline:
                time.sleep(0.01)
            (self.shot / "go").touch()
            results = [p.communicate(timeout=10) for p in workers]
        self.assertEqual(sorted(p.returncode for p in workers), [0, 2], results)
        self.assertTrue(any("禁止重复提交" in err for _, err in results))
        self.assertEqual(len(list(self.shot.glob("call-*"))), 1)
        self.assertEqual(spent_yuan(self.film), (0, self.price))
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            video.cmd_spend(argparse.Namespace(film=str(self.film)))
        self.assertEqual(len(output.getvalue().splitlines()), 2)
        self.assertNotIn("unknown-", output.getvalue())
        before = ledger_read(self.film)
        self.args.approve = False
        video.cmd_submit(self.args)
        self.assertEqual(ledger_read(self.film), before)

    def test_ark_bad_receipts_and_interruption_keep_reservation(self):
        for body in (b'{"error":"private diagnostic"}', b'{', b'[]', b'{"id":"  "}'):
            with self.subTest(body=body):
                self.url.return_value.__enter__.return_value.read.return_value = body
                self.submit_error()
                self.assertEqual(spent_yuan(self.film), (0, self.price))
                self.void(ledger_read(self.film)[-1]["task_id"])
        self.assertNotIn("private diagnostic", self.err.getvalue())
        self.url.side_effect = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            video.cmd_submit(self.args)
        self.assertEqual(spent_yuan(self.film), (0, self.price))
        self.submit_error(2)

    def test_successful_submission_survives_local_receipt_error(self):
        self.url.return_value.__enter__.return_value.read.return_value = b'{"id":"task-saved"}'
        with patch.object(video, "save_json", side_effect=OSError("local error")):
            video.cmd_submit(self.args)
        self.assertIn("task-saved", self.err.getvalue())
        self.assertEqual(video.latest_task(self.shot), "task-saved")
        self.assertEqual(spent_yuan(self.film), (0, self.price))
        self.submit_error(2)
        self.url.assert_called_once()

    def test_legacy_request_uses_archived_inputs_to_distinguish_revisions(self):
        uid = "unknown-ark-1"
        self.add_placeholder(uid, provider="ark", estimate=self.price)
        tasks = self.shot / "tasks"
        tasks.mkdir()
        hashes = load_json(self.shot / "review.json")["hashes"]
        content = [{"text": "模拟镜头"}, {"sha256": hashes["first"]}, {"sha256": hashes["last"]}]
        save_json(tasks / f"{uid}.uncertain.json", {"request": {"content": content}})
        self.submit_error(2)
        self.url.assert_not_called()
        Image.new("RGB", (160, 90), "red").save(self.shot / "last.png")
        video.register_review(self.shot, "通过")
        self.url.return_value.__enter__.return_value.read.return_value = b'{"id":"task-revised"}'
        video.cmd_submit(self.args)
        self.url.assert_called_once()
        self.assertEqual(spent_yuan(self.film), (0, round(2 * self.price, 2)))

    def test_ark_http_rejection_vs_uncertain_and_redaction(self):
        for status, msg, code in [(400, "invalid", 2), (403, "InsufficientBalance", 3),
                                  (429, "rate limited", 4), (503, "unavailable", 1)]:
            with self.subTest(status=status):
                body = f"{msg} {self.key} Bearer other-secret https://example.invalid/?signature=secret-value"
                self.url.side_effect = urllib.error.HTTPError("mock", status, "", {}, io.BytesIO(body.encode()))
                self.submit_error(code)
                self.assertEqual(spent_yuan(self.film), (0, self.price if status == 503 else 0))
        self.assertIn("[REDACTED_KEY]", self.err.getvalue())
        self.assert_clean(self.key, "other-secret", "secret-value")

    def assert_clean(self, *values):
        output = self.err.getvalue() + self.out.getvalue()
        for p in self.film.rglob("*"):
            if p.suffix in (".json", ".jsonl", ".md"):
                output += p.read_text(encoding="utf-8")
        for value in values:
            self.assertNotIn(value, output)

    def test_result_errors_are_redacted_in_files_and_output(self):
        failed = {"status": "failed", "error": {"message": f"Bearer hidden-token {self.key}",
                                                 "api_key": "hidden-field"}}
        self.url.return_value.__enter__.return_value.read.return_value = json.dumps(failed).encode()
        with self.assertRaises(SystemExit):
            video.wait(self.shot, "task-1", 0)
        self.cli.return_value = subprocess.CompletedProcess([], 1, json.dumps(failed), "")
        with patch.dict(os.environ, {"ARK_API_KEY": self.key}), self.assertRaises(SystemExit):
            video.wait(self.shot, "v1_task", 0)
        self.assert_clean(self.key, "hidden-token", "hidden-field")

    def test_omni_nonzero_exit_stays_pending_and_explicit_refusal_releases(self):
        self.args.model = "omni"
        price = video.cmd_quote(self.args, quiet=True)[3]["yuan"]
        for msg, code in [("enable billing", 3), ("rate limit", 4), ("connection lost", 1)]:
            self.cli.return_value = subprocess.CompletedProcess([], 1, "", msg)
            self.submit_error(code)
            self.assertEqual(spent_yuan(self.film), (0, price if code == 1 else 0))
        self.submit_error(2)
        self.assertEqual(self.cli.call_count, 3)

    def test_omni_diagnostic_is_not_a_valid_task_receipt(self):
        self.args.model = "omni"
        self.cli.return_value = subprocess.CompletedProcess([], 0, '{"error":"previous task v1_old"}', "")
        self.submit_error()
        self.assertIsNone(video.latest_task(self.shot))
        self.assert_clean("v1_old")

    def test_omni_legacy_wait_then_void_keeps_estimate_without_usage(self):
        uid = "unknown-omni-legacy"
        self.add_placeholder(uid)
        self.add_placeholder("unknown-omni-other", shot="S02", estimate=1)
        self.add_placeholder("unknown-ark-other", provider="ark", estimate=2)
        self.omni_completed()
        video.cmd_wait(argparse.Namespace(shot=self.shot, task="v1_recovered", poll=0))
        task = ledger_tasks(self.film)["v1_recovered"]
        self.assertEqual((task["reservation_id"], task["approved_by"]), (uid, "原审批"))
        self.assertEqual((task["cost_basis"], task["cost_yuan"]), ("estimate", 2.54))
        self.assertEqual(spent_yuan(self.film), (2.54, 3))
        self.void(uid)
        self.assertEqual(spent_yuan(self.film), (2.54, 3))
        with self.assertRaises(SystemExit):
            self.void(uid)

    def test_recovery_requires_unambiguous_id_and_valid_response(self):
        uid = "unknown-omni-2"
        self.add_placeholder("unknown-omni-1", estimate=1)
        self.add_placeholder(uid)
        for placeholder in (None, "unknown-omni-missing"):
            with self.assertRaises(SystemExit):
                video.wait(self.shot, "v1_found", 0, placeholder)
        self.cli.assert_not_called()
        self.cli.return_value = subprocess.CompletedProcess([], 0, '{"id":"v1_wrong","status":"completed"}', "")
        with self.assertRaises(SystemExit):
            video.wait(self.shot, "v1_found", 0, uid)
        self.assertEqual(spent_yuan(self.film), (0, 3.54))
        self.omni_completed({"total_output_tokens": 30000, "total_input_tokens": 2000})
        with patch.object(sys, "argv", ["video_gen.py", "wait", str(self.shot), "v1_found", "--placeholder", uid]):
            video.main()
        self.assertEqual(spent_yuan(self.film), (2.63, 1))
        self.assertEqual(ledger_tasks(self.film)["v1_found"]["cost_basis"], "usage")
        self.void(uid)
        self.assertEqual(spent_yuan(self.film), (2.63, 1))

    def test_ark_recovery_and_download_use_original_signed_url(self):
        self.add_placeholder("unknown-ark-1", provider="ark", estimate=self.price)
        url = "https://example.invalid/clip?X-Amz-Signature=fake-signed-value"
        meta = {"id": "task-found", "status": "succeeded", "content": {"video_url": url}}
        self.url.return_value.__enter__.return_value.read.return_value = json.dumps(meta).encode()
        with patch.object(video, "download") as download:
            video.wait(self.shot, "task-found", 0)
            self.assertEqual(download.call_args.args[0], url)
        self.assertEqual(spent_yuan(self.film), (self.price, 0))
        self.assert_clean("fake-signed-value")
        self.void("unknown-ark-1")
        self.assertEqual(spent_yuan(self.film), (self.price, 0))

    def test_wait_for_known_task_never_claims_another_reservation(self):
        self.add_placeholder("unknown-omni-other")
        ledger_append(self.film, {"task_id": "v1_known", "status": "submitted", "provider": "gemini",
                                  "shot": "S01", "estimate_yuan": 1.5})
        self.omni_completed()
        video.wait(self.shot, "v1_known", 0)
        self.assertEqual(spent_yuan(self.film), (1.5, 2.54))
        self.assertIsNone(ledger_tasks(self.film)["v1_known"].get("reservation_id"))

    def test_repeated_wait_does_not_replace_usage_by_estimate(self):
        self.add_placeholder("unknown-omni-1")
        self.omni_completed({"total_output_tokens": 30000, "total_input_tokens": 2000})
        video.wait(self.shot, "v1_found", 0)
        self.omni_completed()
        video.wait(self.shot, "v1_found", 0)
        self.assertEqual(spent_yuan(self.film), (2.63, 0))
        result = ledger_tasks(self.film)["v1_found"]
        self.assertEqual((result["cost_basis"], result["tokens"]), ("usage", 30000))
        self.assertEqual(len(list((self.shot / "takes").glob("*.mp4"))), 2)
        with self.assertRaises(SystemExit):
            video.record_result(self.film, {"task_id": "v1_found", "status": "unknown"})
        with self.assertRaises(SystemExit):
            video.record_result(self.film, {"task_id": "v1_found", "status": "failed", "billed": True,
                                            "cost_yuan": 0.01})
        self.assertEqual(spent_yuan(self.film), (2.63, 0))

    def test_void_during_wait_keeps_manual_decision_and_flags_conflict(self):
        self.add_placeholder("v1_real")
        self.omni_completed({"total_output_tokens": 30000})
        download = self.cli.side_effect

        def concurrent_void(cmd, **kwargs):
            if cmd[1] == "video":
                self.void("v1_real")
            return download(cmd, **kwargs)

        self.cli.side_effect = concurrent_void
        with self.assertRaises(SystemExit) as exc:
            video.wait(self.shot, "v1_real", 0)
        self.assertEqual(exc.exception.code, 2)
        self.assertIn("已作废", self.err.getvalue())
        self.assertEqual(ledger_tasks(self.film)["v1_real"]["status"], "voided")
        self.assertIsNone(video.latest_task(self.shot))
        self.assertEqual(spent_yuan(self.film), (0, 0))
        self.cli.reset_mock()
        with self.assertRaises(SystemExit):
            video.wait(self.shot, "v1_real", 0)
        self.cli.assert_not_called()

    def test_spend_and_status_use_one_snapshot_and_only_current_failures(self):
        self.add_placeholder("unknown-omni-1")
        ledger_append(self.film, {"task_id": "v1_known", "status": "failed", "shot": "S01"})
        ledger_append(self.film, {"task_id": "v1_known", "status": "succeeded", "cost_yuan": 1.2})
        for cmd in (video.cmd_spend, film.cmd_status):
            with self.subTest(cmd=cmd), patch.object(common, "ledger_read", wraps=ledger_read) as read:
                cmd(argparse.Namespace(film=str(self.film)))
                read.assert_called_once_with(self.film)
        self.assertIn("已入账 ¥1.2", self.out.getvalue())
        self.assertIn("在途或待核实 ¥2.54", self.out.getvalue())
        self.assertNotIn("失败的任务", self.out.getvalue())

    def test_reader_waits_for_complete_line_but_not_for_network_budget_lock(self):
        # 故意把一笔记录拆成两段写入，子进程在两段之间启动查账。
        worker = """
import sys
from pathlib import Path
from common import spent_yuan
folder = Path(sys.argv[1])
(folder / 'ready').touch()
print(spent_yuan(folder))
"""
        cmd = [sys.executable, "-B", "-c", worker, str(self.film)]
        with contextlib.ExitStack() as stack, common.budget_lock(self.film, exclusive=True):
            with common.account_io_lock(self.film, exclusive=True), common.ledger_path(self.film).open("w") as f:
                f.write('{"task_id":"mock","status":"unknown",')
                f.flush()
                p = stack.enter_context(subprocess.Popen(cmd, cwd=Path(video.__file__).parent, text=True,
                                                         stdout=subprocess.PIPE, stderr=subprocess.PIPE))
                deadline = time.monotonic() + 5
                while not (self.film / "ready").exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue((self.film / "ready").exists())
                with self.assertRaises(subprocess.TimeoutExpired):
                    p.communicate(timeout=0.1)
                f.write('"estimate_yuan":3.25}\n')
            stdout, stderr = p.communicate(timeout=5)
            self.assertEqual(p.returncode, 0, stderr)
            self.assertEqual(stdout.strip(), "(0.0, 3.25)")

    def test_concurrent_gate_confirmations_keep_both_decisions_and_budget(self):
        worker = """
import time
from unittest.mock import patch
import film
read = film.load_json
def slow_read(path):
    data = read(path)
    time.sleep(0.1)
    return data
with patch.object(film, 'load_json', slow_read):
    film.main()
"""
        with contextlib.ExitStack() as stack:
            workers = []
            for gate in ("story", "style"):
                cmd = [sys.executable, "-B", "-c", worker, "confirm", str(self.film), gate, "--quote", gate]
                workers.append(stack.enter_context(subprocess.Popen(cmd, cwd=Path(film.__file__).parent,
                                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)))
            for p in workers:
                _, stderr = p.communicate(timeout=5)
                self.assertEqual(p.returncode, 0, stderr)
        config = common.load_film(self.film)
        self.assertEqual({k: v["quote"] for k, v in config["gates"].items()}, {"story": "story", "style": "style"})
        self.assertEqual(config["budget_yuan"], 100)

    def test_recovery_query_failure_never_transfers_budget(self):
        uid = "unknown-omni-wait"
        self.add_placeholder(uid)
        self.cli.return_value = subprocess.CompletedProcess([], 1, "", "connection lost")
        with self.assertRaises(SystemExit):
            video.wait(self.shot, "v1_find", 0, uid)
        self.assertEqual(ledger_tasks(self.film)[uid]["status"], "unknown")
        self.assertNotIn("v1_find", ledger_tasks(self.film))
        self.assertEqual(spent_yuan(self.film), (0, 2.54))

    def test_omni_recovered_unknown_remains_frozen_after_archiving_placeholder(self):
        uid = "unknown-omni-1"
        self.add_placeholder(uid)
        self.cli.return_value = subprocess.CompletedProcess([], 0, '{"status":"incomplete"}', "")
        with self.assertRaises(SystemExit):
            video.wait(self.shot, "v1_incomplete", 0)
        self.void(uid)
        self.assertEqual(spent_yuan(self.film), (0, 2.54))
        self.void("v1_incomplete")
        self.assertEqual(spent_yuan(self.film), (0, 0))


if __name__ == "__main__":
    unittest.main()
