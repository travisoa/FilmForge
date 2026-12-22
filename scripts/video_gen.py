#!/usr/bin/env python3
"""视频生成（Seedance / Gemini Omni）：报价、登记审核、提交首尾帧生视频、等结果并下载。花的是真钱。

镜头目录约定（films/<片名>/04_shots/Sxx/）：first.png  last.png  prompt.txt  review.json  takes/

  video_gen.py quote  <镜头目录> --duration 5 [--model mini|2.0|2.5|omni] [--resolution 720p]
  video_gen.py review <镜头目录> --verdict 通过|不通过 --note "审核 agent 的结论摘要" [--reviewer 谁审的] [--model 按哪个模型审的]
  （交叉审稿用 review.py shot <镜头目录> --director <导演>，会自动登记）
  video_gen.py submit <镜头目录> --duration 5 [--model …] [--seed N] [--audio|--no-audio]          # 只报价，不花钱
  video_gen.py submit <镜头目录> --duration 5 … --approve --approved-by "用户对本次报价的同意原话"     # 真提交
  video_gen.py wait   <镜头目录> [任务ID] [--placeholder 占位ID]                                   # 等结果并下载
  video_gen.py void   <镜头目录> <任务ID> --note "怎么核实的"                                      # 作废状态未知的记录
  video_gen.py spend  <片名>                                                                     # 花费汇总

提交前的硬性检查：
- review.json 结论是「通过」，并且 prompt.txt / first.png / last.png 自审核以来没改过（按哈希核对）；
- 首帧、尾帧尺寸相同，宽高比与片子画幅一致（omni 仅支持 16:9 / 9:16，首尾帧时长 3–10 秒）；
- 已花 + 生成中 + 本次预估 ≤ 片子总预算，预算 0 不允许付费提交；
- 必须带 --approve 和 --approved-by（逐笔记录用户同意的原话，代理不能代批）。
接口返回欠费、未开付费层或触达花费上限：立刻停（退出码 3），不充值、不重试；触发频率限流返回退出码 4（稍后重试）。

凭证：
- Seedance（mini / 2.0 / 2.5）：优先读环境变量 ARK_API_KEY，否则读 macOS 钥匙串条目 ark-api-key。
- Gemini Omni（omni）：通过本机 gemini-api CLI 调用，由 CLI 读取系统钥匙串或环境变量 GEMINI_API_KEY。Key 永不打印。
"""
from __future__ import annotations

import argparse
import base64
import functools
import json
import math
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from http.client import HTTPException
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (PENDING, budget_lock, check_approval, die, find_film_dir, gemini_arrears, gemini_bin,  # noqa: E402
                    gemini_rate_limit, ledger_append, ledger_read, ledger_tasks, load_film, load_json,
                    log_decision, merge_tasks, now, omni_config, parse_ratio, rel, resolve_film, save_json,
                    seedance_config, sha256, spent_yuan, task_totals, versioned)

CFG = seedance_config()
OMNI = omni_config()
TERMINAL = {"succeeded", "failed", "cancelled", "expired"}
OMNI_TERMINAL = {"completed", "failed", "cancelled", "incomplete", "budget_exceeded"}
OMNI_HALT = {"requires_action", "requires_continuation"}  # 不会再往下跑的非 completed 状态


# ---------- 基础 ----------

@functools.lru_cache(maxsize=1)
def api_key() -> str:
    k = os.environ.get("ARK_API_KEY", "").strip()
    if k:
        return k
    try:
        r = subprocess.run(["security", "find-generic-password", "-a", os.environ.get("USER", ""),
                            "-s", CFG["keychain_service"], "-w"], capture_output=True, text=True)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    except FileNotFoundError:
        pass
    die("找不到 ARK API Key：请用户自己运行\n"
        f'  security add-generic-password -a "$USER" -s {CFG["keychain_service"]} -U -w\n'
        "然后粘贴 Key（不要发到对话里）。", 2)


def base_url() -> str:
    return os.environ.get("ARK_BASE_URL", CFG["base_url"]).rstrip("/")


def all_models() -> dict[str, dict]:
    out = {k: {"provider": "ark", **v} for k, v in CFG["models"].items()}
    for k, v in (OMNI.get("models") or {}).items():
        out[k] = {"provider": "gemini", **v}
    return out


def model_info(alias: str) -> dict:
    models = all_models()
    m = models.get(alias)
    if not m:
        die(f"未知模型 {alias}，可选：{', '.join(models)}", 2)
    return {"alias": alias, **m}


def sanitize_cli_text(text: str, secret: str = "") -> str:
    """脱敏可能出现在报错里的密钥或令牌。"""
    if not text:
        return ""
    s = text
    for key in (secret, os.environ.get("GEMINI_API_KEY", ""), os.environ.get("ARK_API_KEY", "")):
        if key.strip():
            s = s.replace(key.strip(), "[REDACTED_KEY]")
    s = re.sub(r"AIza[0-9A-Za-z_\-]{30,}", "[REDACTED_KEY]", s)
    s = re.sub(r"AQ\.[0-9A-Za-z_\-]{20,}", "[REDACTED_KEY]", s)
    s = re.sub(r"ya29\.[0-9A-Za-z_\-]+", "[REDACTED_TOKEN]", s)
    s = re.sub(r"Bearer\s+[^,\s\"'<>]+", "Bearer [REDACTED_TOKEN]", s, flags=re.I)
    s = re.sub(r"""((?:[?&](?:[\w-]+-)?(?:key|signature|token|credential)|"""
               r"""\b(?:(?:ark_|gemini_|x-)?api[_-]?key|access_token|authorization|token))["']?\s*[:=]\s*["']?)"""
               r"""(?!Bearer\b)[^&\s"'<>()]+""",
               r"\1[REDACTED]", s, flags=re.I)
    return s


def safe_result(value, secret: str = ""):
    """保留回执结构。下载时仍使用原始网址，写入日志、结果文件前脱敏。"""
    if isinstance(value, dict):
        return {k: ("[REDACTED]" if k.lower() in {"authorization", "api_key", "apikey", "access_token", "token"}
                    else safe_result(v, secret)) for k, v in value.items()}
    if isinstance(value, list):
        return [safe_result(v, secret) for v in value]
    return sanitize_cli_text(value, secret) if isinstance(value, str) else value


def gemini_cli(args: list[str], timeout: int = 300, input_text: str | None = None,
               raise_on_timeout: bool = False, terminal_status_ok: bool = False) -> subprocess.CompletedProcess:
    """terminal_status_ok：用于 agent status。任务处于失败终态时 CLI 退出码是 1，但 stdout 仍是状态 JSON、
    原因在 stderr 的 JSON 里；这种情况原样返回，交给调用方先记账再决定退出码。"""
    cmd = [gemini_bin(), *args]
    try:
        r = subprocess.run(cmd, input=input_text, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        if raise_on_timeout:
            raise
        die(f"gemini-api 超时（>{timeout}s）", 1)
    except (FileNotFoundError, PermissionError):
        die("无法启动 gemini-api，请检查本机安装和执行权限", 2)
    if r.returncode != 0:
        if terminal_status_ok and parse_json_output(r.stdout).get("status") in (OMNI_TERMINAL | OMNI_HALT):
            return r
        msg = sanitize_cli_text((r.stderr + "\n" + r.stdout).strip())
        if gemini_arrears(msg):
            die(f"Gemini 接口返回欠费、未开通付费层或触达花费上限：停止提交，不充值。先把已有片段粗剪给用户看。\n{msg[:500]}", 3)
        if gemini_rate_limit(msg):
            die(f"Gemini 接口触发频率或每日配额限流（非欠费，请等配额恢复后再试）：\n{msg[:500]}", 4)
        if r.returncode == 3:
            die(f"Gemini API 凭证无效或未登录（请用户本人在终端运行 gemini-api auth login）：\n{msg[:500]}", 2)
        if r.returncode == 2:
            die(f"gemini-api 参数错误：{msg[:500]}", 2)
        die(f"gemini-api 失败（退出码 {r.returncode}）：{msg[:800]}", 1)
    return r


def cli_error_detail(stderr: str):
    """gemini-api 失败时 stderr 是 JSON：优先取其中的 error 列表（如 code "safety"），其次 message，最后用原文。"""
    data = parse_json_output(stderr)
    detail = data.get("error") or ({"message": data["message"]} if data.get("message") else None)
    if detail is None and (stderr or "").strip():
        detail = {"message": sanitize_cli_text(stderr.strip())[:800]}
    if detail is None:
        return None
    return safe_result(detail)


def omni_error_codes(err) -> set[str]:
    items = err if isinstance(err, list) else [err]
    return {str(e["code"]).lower() for e in items if isinstance(e, dict) and e.get("code")}


def omni_prompt(raw: str) -> str:
    """在不改动磁盘 prompt.txt（保持审核哈希有效）的前提下，补上 Omni 必需的单镜和首尾帧顺序绑定说明。"""
    text = raw.strip()
    low = text.lower()
    hints = []
    if not any(k in low for k in ("single continuous", "single unbroken", "no scene cuts")):
        hints.append("Single continuous unbroken shot, no scene cuts.")
    if "starting frame" not in low and "first frame" not in low:
        hints.append("Use the first image as the starting frame and the second image as the final frame.")
    return f"{text}\n\n{' '.join(hints)}" if hints else text


def parse_json_output(text: str) -> dict:
    s = (text or "").strip()
    if not s:
        return {}
    try:
        obj = json.loads(s)
        return obj if isinstance(obj, dict) else {}
    except json.JSONDecodeError:
        return {}


def image_size(path: Path) -> tuple[int, int]:
    from PIL import Image
    with Image.open(path) as im:
        return im.size


def nearest_ratio(w: int, h: int) -> str:
    table = CFG["dimensions"]["2.0"]["720p"]
    r = w / h
    return min(table, key=lambda k: abs(math.log(parse_ratio(k) / r)))


def estimate(model: dict, resolution: str, duration: int, ratio: str) -> dict:
    if resolution not in model["resolutions"]:
        die(f"{model['alias']} 不支持 {resolution}，可选 {model['resolutions']}", 2)
    lo, hi = model["duration"]
    if not (lo <= duration <= hi):
        extra = "（Omni 首尾帧插值最长 10 秒；超 10 秒请拆镜或改用 Seedance）" if model.get("provider") == "gemini" else ""
        die(f"{model['alias']} 的时长只能是 {lo}–{hi} 秒的整数，现在是 {duration}{extra}", 2)
    if model.get("provider") == "gemini":
        ratios = model.get("ratios", ["16:9", "9:16"])
        if ratio not in ratios:
            die(f"{model['alias']} 只支持画幅 {ratios}，当前是 {ratio}（请改用 Seedance）", 2)
        tps = (model.get("tokens_per_second") or {}).get(resolution)
        if tps is None:
            die(f"config/omni.json 里没有 {model['alias']} {resolution} 的每秒 token 速率", 2)
        out_tokens = int(duration * tps)
        in_tokens = int(model.get("estimated_input_tokens", 2200))
        out_price = float(model["usd_per_million_output_tokens"])
        in_price = float(model.get("usd_per_million_input_tokens", 1.5))
        rate = float(OMNI.get("usd_to_cny", 7.25))
        usd_raw = out_tokens * out_price / 1e6 + in_tokens * in_price / 1e6
        w, h = OMNI["dimensions"][resolution][ratio]
        return {
            "tokens": out_tokens, "input_tokens": in_tokens,
            "usd": round(usd_raw, 4), "yuan": round(usd_raw * rate, 2),
            "width": w, "height": h, "price_per_million_usd": out_price,
            "usd_to_cny": rate,
        }
    price = model["yuan_per_million_tokens"].get(resolution)
    if price is None:
        die(f"config/seedance.json 里没有 {model['alias']} {resolution} 的价格", 2)
    sizes = CFG["dimensions"][model["family"]][resolution]
    if ratio not in sizes:
        die(f"未配置 {model['alias']} {resolution} 的 {ratio} 尺寸，支持 {' / '.join(sizes)}", 2)
    w, h = sizes[ratio]
    tokens = duration * w * h * CFG["fps"] / 1024
    return {"tokens": int(tokens), "yuan": round(tokens * price / 1e6, 2), "width": w, "height": h,
            "price_per_million": price}


def http(method: str, url: str, body: dict | None = None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    key = api_key()
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Content-Type": "application/json", "Authorization": f"Bearer {key}"})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            result = json.loads(r.read().decode())
            if not isinstance(result, dict):
                die("Seedance 回执格式异常")
            # 钥匙串中的凭证只在这里可见。保留原始下载地址到实际下载时使用。
            for field in result.keys() - {"content"}:
                result[field] = safe_result(result[field], key)
            return result
    except urllib.error.HTTPError as e:
        text = sanitize_cli_text(e.read().decode(errors="replace"), key)
        if e.code == 429 and not any(m in text for m in ("InsufficientBalance", "AccountFrozen", "欠费", "余额不足")):
            die(f"Seedance 限流（HTTP 429），等待配额恢复后再试。\n{text[:500]}", 4)
        if 400 <= e.code < 500 and e.code != 408 and any(m in text for m in CFG["arrears_markers"]):
            die(f"接口返回欠费/余额不足（HTTP {e.code}）：停止提交，不充值。先把已有片段粗剪给用户看。\n{text[:500]}", 3)
        die(f"HTTP {e.code}：{text[:800]}", 2 if e.code in (400, 401, 403, 404, 413, 415, 422) else 1)
    except urllib.error.URLError as e:
        die(f"Seedance 连接失败：{sanitize_cli_text(str(e.reason), key)[:300]}")
    except (OSError, HTTPException, ValueError) as e:
        die(f"Seedance 请求或回执异常（{type(e).__name__}）")


def shot_files(sd: Path) -> dict[str, Path]:
    return {"prompt": sd / "prompt.txt", "first": sd / "first.png", "last": sd / "last.png"}


def shot_name(sd: Path) -> str:
    return sd.name


def film_of(sd: Path) -> Path:
    fd = find_film_dir(sd)
    if not fd:
        die(f"{rel(sd)} 不在任何片子目录里（找不到 film.json）")
    return fd


# ---------- 子命令 ----------

def cmd_quote(a, quiet=False):
    sd = Path(a.shot).resolve()
    fd = find_film_dir(sd)
    film = load_film(fd) if fd else {}
    model = model_info(a.model or film.get("default_model") or CFG["default_model"])
    res = a.resolution or film.get("resolution") or CFG["default_resolution"]
    first = sd / "first.png"
    ratio = nearest_ratio(*image_size(first)) if first.exists() else (film.get("ratio") or "16:9")
    est = estimate(model, res, a.duration, ratio)
    if not quiet:
        if model.get("provider") == "gemini":
            print(f"{shot_name(sd)}：{model['alias']}（{model['id']}）{res} {ratio} {a.duration}s → "
                  f"约 {est['tokens']:,} 输出 token（${est['price_per_million_usd']}/百万）+ 输入 ≈ "
                  f"${est['usd']:.2f}（按 {est['usd_to_cny']} 折合 ¥{est['yuan']}）")
        else:
            print(f"{shot_name(sd)}：{model['alias']}（{model['id']}）{res} {ratio} {a.duration}s → "
                  f"约 {est['tokens']:,} token × ¥{est['price_per_million']}/百万 = ¥{est['yuan']}")
    return model, res, ratio, est


def register_review(sd: Path, verdict: str, note: str = "", reviewer: str | None = None,
                    report: str | None = None, hashes: dict | None = None, extra: dict | None = None) -> None:
    """登记提交前审核结论。hashes 由调用方给出时（review.py 在送审前算好），按送审时的文件版本登记。"""
    sd = sd.resolve()
    files = shot_files(sd)
    missing = [k for k, p in files.items() if not p.exists()]
    if missing:
        die(f"缺文件：{missing}（要有 prompt.txt、first.png、last.png 才能登记审核）")
    rec = {"time": now(), "verdict": verdict, "note": note,
           "hashes": hashes or {k: sha256(p) for k, p in files.items()}}
    if reviewer:
        rec["reviewer"] = reviewer
    if report:
        rec["report"] = report
    if extra:
        rec.update(extra)
    old = load_json(sd / "review.json")
    if old:
        hist = sd / "review_history.jsonl"
        with open(hist, "a", encoding="utf-8") as f:
            f.write(json.dumps(old, ensure_ascii=False) + "\n")
    save_json(sd / "review.json", rec)
    who = f"（审稿：{reviewer}）" if reviewer else ""
    where = f"报告 {report}" if report else ""
    log_decision(film_of(sd), f"{shot_name(sd)} 提交前审核{who}：{verdict}。{note}{where}")
    print(f"✓ {shot_name(sd)} 审核结论已登记：{verdict}{who}")


def cmd_review(a):
    alias = getattr(a, "model", None)
    extra = {"model": alias, "provider": model_info(alias)["provider"]} if alias else None
    register_review(Path(a.shot), a.verdict, a.note, reviewer=getattr(a, "reviewer", None) or None,
                    report=getattr(a, "report", None) or None, extra=extra)


PROVIDER_NAMES = {"ark": "Seedance", "gemini": "Gemini"}


def provider_name(provider: str) -> str:
    return PROVIDER_NAMES.get(provider, provider)


def preflight(sd: Path, film: dict, model: dict | None = None, args=None) -> list[str]:
    errs = []
    files = shot_files(sd)
    for k, p in files.items():
        if not p.exists():
            errs.append(f"缺 {p.name}")
    if errs:
        return errs
    if re.search(r"\[[^\]\n]{1,80}\]", files["prompt"].read_text(encoding="utf-8")):
        errs.append("prompt.txt 里还有 [占位符] 没填")
    s1, s2 = image_size(files["first"]), image_size(files["last"])
    if s1 != s2:
        errs.append(f"首帧 {s1} 和尾帧 {s2} 尺寸不一样（frames.py fit 统一）")
    want = film.get("ratio", "16:9")
    if abs(s1[0] / s1[1] - parse_ratio(want)) > 0.01:
        errs.append(f"首帧比例 {s1[0]}×{s1[1]} 不是片子画幅 {want}（frames.py fit 裁好再交）")
    if model and model.get("provider") == "gemini":
        ratios = model.get("ratios", ["16:9", "9:16"])
        if want not in ratios:
            errs.append(f"{model['alias']} 只支持画幅 {' / '.join(ratios)}，片子画幅是 {want}")
        max_bytes = int(OMNI.get("max_inline_bytes", 14_000_000))
        total_bytes = files["first"].stat().st_size + files["last"].stat().st_size
        if total_bytes > max_bytes:
            errs.append(f"首尾帧合计 {total_bytes / 1e6:.1f} MB，超过 Gemini 内联上限 {max_bytes / 1e6:.0f} MB（先压小或用 frames.py fit 缩到片子分辨率）")
        if args is not None:
            if getattr(args, "seed", None) is not None:
                errs.append(f"{model['alias']} 不支持 --seed 固定随机种子")
            if getattr(args, "audio", True) is False:
                errs.append(f"{model['alias']} 默认始终生成原生音频，不支持 --no-audio（静音请在 prompt.txt 写明，后期用 post.py 处理）")
    rv = load_json(sd / "review.json")
    if not rv:
        errs.append("还没有提交前审核（另开审核 agent 按 prompts/07 审，再用 video_gen.py review 登记）")
    else:
        if rv.get("verdict") != "通过":
            errs.append(f"审核结论是「{rv.get('verdict')}」")
        for k, p in files.items():
            if rv.get("hashes", {}).get(k) != sha256(p):
                errs.append(f"{p.name} 在审核之后改过，要重新审核")
        # 不同提供方要审的内容不同（如 Omni 会追加英文句、一定出声音），换了提供方就要重审
        reviewed = rv.get("provider")
        if model and reviewed and reviewed != model.get("provider"):
            errs.append(f"审核是按 {rv.get('model') or reviewed}（{provider_name(reviewed)}）审的，这次要用 "
                        f"{model['alias']}（{provider_name(model['provider'])}）提交，两家要审的内容不同："
                        f"先按 {model['alias']} 重审（review.py shot {rel(sd)} --model {model['alias']}）")
        elif model and not reviewed:
            print(f"提醒：审核记录里没写按哪个模型审的。用 {model['alias']} 提交前，确认审过 "
                  f"{provider_name(model['provider'])} 的专项（prompts/07）。", file=sys.stderr)
    return errs


def cmd_submit(a):
    sd = Path(a.shot).resolve()
    fd = film_of(sd)
    # 同一片子的并行提交必须看到上一笔在途预估，等待成片时释放锁。
    with budget_lock(fd, exclusive=a.approve):
        tid = submit_shot(a, sd, fd)
    if tid and not a.no_wait:
        wait(sd, tid, a.poll)


def extract_omni_task_id(stdout: str) -> str | None:
    """只接受标准 JSON 中的 id / response_id 或明确的 v1_ 令牌，拒绝把任意尾行文本误当成任务 ID。"""
    data = parse_json_output(stdout)
    cand = data.get("id") or data.get("response_id")
    if isinstance(cand, str) and re.fullmatch(r"v1_[A-Za-z0-9_\-]+", cand.strip()):
        return cand.strip()
    # CLI 输出可能混有单独的提示行；错误正文里提到的旧任务 ID 不能作为回执。
    ids = re.findall(r"^\s*(v1_[A-Za-z0-9_\-]+)\s*$", stdout or "", re.M)
    return ids[0] if len(ids) == 1 else None


def check_video_duplicate(sd: Path, inputs: dict) -> None:
    """在预算锁内核对同镜头的在途请求。旧账本没有哈希时尽量读取当时的请求摘要。"""
    for tid, task in shot_tasks(sd).items():
        if task.get("status") not in PENDING:
            continue
        if any(k in task and task[k] != v for k, v in inputs.items()):
            continue
        if "hashes" not in task:
            ext = "uncertain" if is_placeholder(tid) else "request"
            request = load_json(sd / "tasks" / f"{tid}.{ext}.json", {}).get("request", {})
            images = request.get("inputs") or request.get("content", [])[1:]
            if images and [i.get("sha256") for i in images] != [inputs["hashes"][k] for k in ("first", "last")]:
                continue
            prompt = request.get("prompt")
            if request.get("content"):
                prompt = request["content"][0].get("text")
            if prompt is not None and prompt != (sd / "prompt.txt").read_text(encoding="utf-8").strip():
                continue
        hint = (placeholder_hint(sd, tid, task) if is_placeholder(tid)
                else f"请先用 video_gen.py wait {rel(sd)} {tid} 核实状态。")
        die(f"同一镜头已有相同或无法排除重复的在途任务 {tid}，禁止重复提交。{hint}", 2)


def send_omni(files: dict, request: dict) -> str | None:
    cli_args = [
        "video", "--stdin", "-m", request["model"],
        "-i", str(files["first"]), "-i", str(files["last"]),
        "--aspect-ratio", request["aspect_ratio"], "--resolution", request["resolution"],
        "--body", json.dumps({"response_format": {"duration": request["duration"]}}),
        "--async", "--no-interactive", "-o", "json",
    ]
    r = gemini_cli(cli_args, timeout=180, input_text=request["prompt_sent"], raise_on_timeout=True)
    return extract_omni_task_id(r.stdout)


def ark_request(files: dict, prompt: str, inputs: dict, images: list[dict]) -> tuple[dict, dict]:
    """完整请求仅用于传输，落盘的摘要只含提示词和图片哈希。"""
    from PIL import Image
    content = [{"type": "text", "text": prompt}]
    body = {"model": inputs["model"], "content": content, "resolution": inputs["resolution"], "ratio": "adaptive",
            "duration": inputs["duration"], "generate_audio": inputs["audio"], "watermark": False,
            "return_last_frame": True}
    if inputs["seed"] is not None:
        body["seed"] = inputs["seed"]
    for role in ("first", "last"):
        with Image.open(files[role]) as im:
            fmt = (im.format or "PNG").lower()
        b64 = base64.b64encode(files[role].read_bytes()).decode()
        content.append({"type": "image_url", "image_url": {"url": f"data:image/{fmt};base64,{b64}"},
                        "role": f"{role}_frame"})
    size_mb = len(json.dumps(body)) / 1e6
    if size_mb > 60:
        die(f"请求体 {size_mb:.1f} MB，超过接口 64 MB 上限，先把图压小")
    return body, {**body, "content": [content[0], *images]}


def submit_shot(a, sd: Path, fd: Path) -> str | None:
    film = load_film(fd)
    model, res, ratio, est = cmd_quote(a)
    errs = preflight(sd, film, model, a)
    budget = film.get("budget_yuan")
    if type(budget) not in (int, float) or not math.isfinite(budget) or budget < 0:
        die("film.json 的 budget_yuan 必须是非负有限金额，0 表示不允许花费", 2)
    confirmed, pending = spent_yuan(fd)
    after = round(confirmed + pending + est["yuan"], 2)
    print(f"预算：¥{budget}　已花 ¥{confirmed}　生成中 ¥{pending}　提交后合计 ¥{after}")
    if not math.isfinite(after) or not math.isfinite(est["yuan"]) or est["yuan"] <= 0:
        errs.append("无法核实本次费用，请检查报价和账本")
    elif budget == 0:
        errs.append("预算为 0，不允许付费提交")
    elif after > budget:
        errs.append(f"超预算（{after} > {budget}），停下来问用户")
    if errs:
        print("✗ 不能提交：")
        for e in errs:
            print("  - " + e)
        sys.exit(2)
    if not a.approve:
        print("（只报价，没有提交。用户同意后加 --approve --approved-by \"用户原话\" 再运行）")
        return
    check_approval(a.approved_by)

    files = shot_files(sd)
    omni = model["provider"] == "gemini"
    hashes = {k: sha256(p) for k, p in files.items()}
    inputs = {"provider": model["provider"], "model": model["id"], "duration": a.duration,
              "resolution": res, "hashes": hashes, "audio": a.audio, "seed": a.seed}
    check_video_duplicate(sd, inputs)
    prompt = files["prompt"].read_text(encoding="utf-8").strip()
    images = [{"role": f"{k}_frame", "file": files[k].name, "sha256": hashes[k]} for k in ("first", "last")]
    if omni:
        slim = {"provider": "gemini", "model": model["id"], "aspect_ratio": ratio,
                "resolution": res, "duration": f"{a.duration}s", "prompt": prompt,
                "prompt_sent": omni_prompt(prompt), "inputs": images}
    else:
        body, slim = ark_request(files, prompt, inputs, images)

    tasks = sd / "tasks"
    tasks.mkdir(exist_ok=True)
    uid = f"unknown-{'omni' if omni else 'ark'}-{uuid.uuid4().hex}"
    entry = {**inputs, "shot": shot_name(sd), "estimate_yuan": est["yuan"], "approved_by": a.approved_by}
    if omni:
        entry.update(estimate_usd=est["usd"], usd_to_cny=est["usd_to_cny"])
    # 发请求前落账。即使进程被中断或回执无法保存，也保留预算与本次批准依据。
    ledger_append(fd, {**entry, "task_id": uid, "status": "unknown"})
    record = {"submitted": now(), "approved_by": a.approved_by, "request": slim}
    try:
        if omni:
            tid = send_omni(files, slim)
        else:
            resp = http("POST", f"{base_url()}/contents/generations/tasks", body)
            tid = resp.get("id") if isinstance(resp, dict) else None
        if not isinstance(tid, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", tid) or is_placeholder(tid):
            die("提交回执缺少有效任务 ID")
        if tid in ledger_tasks(fd):
            die("服务返回了账本中已有的任务 ID，需核对本次请求")
    except (SystemExit, subprocess.TimeoutExpired, OSError, HTTPException, ValueError) as exc:
        code = exc.code if isinstance(exc, SystemExit) else 1
        if code in (2, 3, 4):
            ledger_append(fd, {"task_id": uid, "status": "failed", "exit_code": code})
            log_decision(fd, f"{shot_name(sd)} {model['alias']} 未提交或已明确拒绝，释放预估 ¥{est['yuan']}（{uid}）")
            raise
        reason = "提交超时" if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)) else "未取得可靠的提交回执"
        save_json(tasks / f"{uid}.uncertain.json", {**record, "reason": reason})
        log_decision(fd, f"{shot_name(sd)} {model['alias']} {reason}，冻结预算 ¥{est['yuan']}（{uid}），待核实")
        die(f"{reason}，不要直接重提。\n" + placeholder_hint(sd, uid, entry))

    ledger_append(fd, {**entry, "task_id": tid, "status": "submitted", "reservation_id": uid})
    try:
        save_json(tasks / f"{tid}.request.json", record)
    except OSError:
        print(f"提醒：任务 {tid} 已入账，未能保存请求摘要，请用原 ID 继续 wait，勿重提", file=sys.stderr)
    log_decision(fd, f"{shot_name(sd)} 提交 {provider_name(model['provider'])}：{model['alias']} {res} {a.duration}s，"
                     f"预估 ¥{est['yuan']}，任务 {tid}，批准依据：{a.approved_by}")
    print(f"✓ 已提交，任务 {tid}")
    return tid


PLACEHOLDER_PREFIX = "unknown-"


def is_placeholder(tid: str) -> bool:
    return tid.startswith(PLACEHOLDER_PREFIX)


def shot_tasks(sd: Path) -> dict[str, dict]:
    """这个镜头在账本里的每个任务（同一任务的多条记录合并成最新状态）。"""
    return {tid: t for tid, t in ledger_tasks(film_of(sd)).items() if t.get("shot") == shot_name(sd)}


def placeholder_hint(sd: Path, tid: str, t: dict) -> str:
    console = "火山方舟控制台" if t.get("provider") == "ark" or tid.startswith("unknown-ark-") else "Google AI Studio"
    return (f"{tid} 是提交时没拿到任务 ID 的占位记录（冻结预估 ¥{t.get('estimate_yuan')}），不能用 wait 查询。"
            f"先到{console}核实。查到真实任务后运行 video_gen.py wait {rel(sd)} <任务ID> --placeholder {tid}，"
            f"确认未建单且未扣费才用 video_gen.py void {rel(sd)} {tid} --note \"核实依据\" 释放预算。")


def recovery_candidate(sd: Path, tid: str, provider: str, placeholder: str | None,
                       tasks: dict[str, dict]) -> str | None:
    """已知任务继续原来的轮询。只给本镜头新找回的真实 ID 匹配同服务商的未决占位。"""
    if tid in tasks:
        task = tasks[tid]
        if task.get("shot") != shot_name(sd) or (placeholder and task.get("reservation_id") != placeholder):
            die("任务 ID 与镜头或占位记录不一致，请核对后再查", 2)
        if task.get("status") == "voided":
            die(f"{tid} 已作废，如与服务商回执不符请先核对账单", 2)
        return None
    candidates = [k for k, t in tasks.items() if is_placeholder(k) and t.get("status") == "unknown"
                  and t.get("shot") == shot_name(sd) and t.get("provider") == provider]
    if placeholder:
        if placeholder not in candidates:
            die("占位 ID 与镜头、服务商或待核实状态不一致", 2)
        return placeholder
    if len(candidates) > 1:
        die(f"有多笔待核实记录，请核对后用 --placeholder 指定其中一笔：{', '.join(candidates)}", 2)
    return candidates[0] if candidates else None


def bind_recovery(sd: Path, tid: str, uid: str | None, meta: dict) -> None:
    """收到有效查询回执才关联。沿用原预估与审批，后续缺 usage 时仍能按预估入账。"""
    if meta.get("id") and meta["id"] != tid:
        die("查询回执的任务 ID 不一致，保留原账本，请核实")
    if not uid:
        return
    fd = film_of(sd)
    with budget_lock(fd, exclusive=True):
        tasks = ledger_tasks(fd)
        original = tasks.get(uid, {})
        if tasks.get(tid, {}).get("reservation_id") == uid:
            return
        if tid in tasks or original.get("status") != "unknown" or not original.get("estimate_yuan"):
            die("任务或占位状态已变化，先核对账本", 2)
        if meta.get("model") and original.get("model") and meta["model"] != original["model"]:
            die("任务回执模型与占位记录不一致，保留冻结金额，请核实", 2)
        entry = {k: v for k, v in original.items() if k not in ("time", "note")}
        ledger_append(fd, {**entry, "task_id": tid, "reservation_id": uid, "recovered": True, "status": "submitted"})
        log_decision(fd, f"{shot_name(sd)} 找回任务 {tid}，承接占位 {uid} 的预估 ¥{entry['estimate_yuan']}")
        print(f"✓ {uid} 已关联 {tid}，预估仅计一次，无须再作废占位")


def record_result(fd: Path, entry: dict) -> dict:
    """只在写入终态时与提交、作废共用预算锁，轮询和下载不持锁。"""
    with budget_lock(fd, exclusive=True):
        previous = ledger_tasks(fd).get(entry["task_id"], {})
        if previous.get("status") == "voided":
            die(f"{entry['task_id']} 已作废，未自动改账，请核对最新回执及账单", 2)
        if previous.get("shot") and entry.get("shot") and previous["shot"] != entry["shot"]:
            die("任务已登记在另一个镜头，未自动改账，请核对任务 ID", 2)
        if ((previous.get("status") == "succeeded" and entry.get("status") != "succeeded")
                or (previous.get("billed") and not (entry.get("status") == "succeeded" or entry.get("billed")))):
            die("该任务已有结算记录，忽略冲突状态，请核对账本", 2)
        if entry.get("status") == "succeeded" and entry.get("cost_yuan") is None:
            # 重复下载可能拿不到 usage，优先保留已经核算的费用，其次沿用提交时的预估。
            if previous.get("cost_yuan") is not None:
                entry.update(cost_yuan=previous["cost_yuan"], cost_usd=previous.get("cost_usd"),
                             cost_basis=previous.get("cost_basis", "usage"))
                for field in ("tokens", "input_tokens"):
                    if field in previous:
                        entry[field] = previous[field]
            else:
                entry.update(cost_yuan=previous.get("estimate_yuan"), cost_usd=previous.get("estimate_usd"),
                             cost_basis="estimate")
            if entry["cost_yuan"] is None:
                die("已下载，但回执缺少用量且账本没有原预估，请核实任务 ID、占位记录和账单，勿重复提交")
        ledger_append(fd, entry)
        return entry


def latest_task(sd: Path) -> str | None:
    """最近一个能查询的任务 ID；跳过占位记录，并提示还没处理的占位。"""
    events = ledger_read(film_of(sd))
    tasks = {tid: t for tid, t in merge_tasks(events).items() if t.get("shot") == shot_name(sd)}
    for tid, t in tasks.items():
        if is_placeholder(tid) and t.get("status") == "unknown":
            print("提示：" + placeholder_hint(sd, tid, t), file=sys.stderr)
    for e in reversed(events):
        tid = e.get("task_id")
        if tid in tasks and not is_placeholder(tid) and tasks[tid].get("status") != "voided":
            return tid
    return None


def download(url: str, dst: Path) -> None:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "FilmForge/1.0"})
        with urllib.request.urlopen(req, timeout=600) as r, open(dst, "wb") as f:
            while chunk := r.read(1 << 20):
                f.write(chunk)
    except (OSError, HTTPException, ValueError) as exc:
        die(f"下载失败（{type(exc).__name__}），请用原任务 ID 重新 wait，不要重复提交")


def omni_usage_cost(meta: dict) -> tuple[int | None, int, float | None, float | None]:
    usage = meta.get("usage") or {}
    out_tok = usage.get("total_output_tokens")
    if out_tok is None:
        out_tok = usage.get("output_tokens")
    in_tok = usage.get("total_input_tokens")
    if in_tok is None:
        in_tok = usage.get("input_tokens") or 0
    mcfg = (OMNI.get("models") or {}).get("omni", {})
    rate = float(OMNI.get("usd_to_cny", 7.25))
    if (out_tok is not None and int(out_tok) > 0) or int(in_tok) > 0:
        raw_usd = (int(out_tok or 0) * float(mcfg.get("usd_per_million_output_tokens", 12.0)) / 1e6
                   + int(in_tok) * float(mcfg.get("usd_per_million_input_tokens", 1.5)) / 1e6)
        return int(out_tok or 0), int(in_tok), round(raw_usd, 4), round(raw_usd * rate, 2)
    return (int(out_tok) if out_tok is not None else None), int(in_tok), None, None


def wait_omni(sd: Path, tid: str, poll: int = 10, placeholder: str | None = None) -> None:
    fd = film_of(sd)
    last_status = None
    t0 = time.time()
    while True:
        r = gemini_cli(["agent", "status", tid, "--no-interactive", "--jq", "{id, status, model, usage, error}"],
                       timeout=120, terminal_status_ok=True)
        meta = parse_json_output(r.stdout)
        st = meta.get("status")
        if not isinstance(st, str) or not st:
            die(f"无法解析 Gemini 任务状态：{sanitize_cli_text(r.stdout)[:300]}")
        if st in OMNI_TERMINAL | OMNI_HALT | PENDING:
            bind_recovery(sd, tid, placeholder, meta)
            placeholder = None
        if st != last_status:
            print(f"  [{time.strftime('%H:%M:%S')}] {sanitize_cli_text(st)}", flush=True)
            last_status = st
        if st in OMNI_TERMINAL or st in OMNI_HALT:
            break
        if time.time() - t0 > 3 * 3600:
            die(f"等了 3 小时还没完成，之后再用 video_gen.py wait {rel(sd)} {tid} 继续", 1)
        time.sleep(poll)

    tasks_dir = sd / "tasks"
    tasks_dir.mkdir(exist_ok=True)
    out_tok, in_tok, cost_usd, cost_yuan = omni_usage_cost(meta)
    if st != "completed":
        if not meta.get("error"):
            # 失败终态的 --jq 结果里 error 是 null，真正的原因在 CLI 的 stderr JSON 里
            detail = cli_error_detail(r.stderr)
            if detail:
                meta["error"] = detail
        meta = safe_result(meta)
        save_json(tasks_dir / f"{tid}.result.json", meta)
        err = meta.get("error") or {"status": st}
        text = sanitize_cli_text(json.dumps(err, ensure_ascii=False))
        ambiguous = st in ("incomplete", "budget_exceeded", "requires_action", "requires_continuation")
        if cost_yuan is not None and cost_yuan > 0:
            # 非 completed 终态但接口已回报实际消耗 token，按实际消耗计入已花账本
            record_result(fd, {
                "task_id": tid, "shot": shot_name(sd), "provider": "gemini",
                "status": "failed", "raw_status": st, "billed": True,
                "tokens": out_tok, "input_tokens": in_tok,
                "cost_usd": cost_usd, "cost_yuan": cost_yuan, "error": err,
            })
            log_decision(fd, f"{shot_name(sd)} 任务 {tid} {st}：{text[:200]}（已产生 token，计入 ¥{cost_yuan}，以账单为准）")
        elif ambiguous:
            # 官方未承诺此类状态免计费且未返回 usage，保留 unknown 预估占用以防少记
            record_result(fd, {
                "task_id": tid, "shot": shot_name(sd), "provider": "gemini",
                "status": "unknown", "raw_status": st, "error": err,
            })
            log_decision(fd, f"{shot_name(sd)} 任务 {tid} 终态 {st}（计费未知，保留预估占用，请核对账单；"
                             f"确认未扣费后用 video_gen.py void 作废）：{text[:200]}")
        else:
            record_result(fd, {"task_id": tid, "shot": shot_name(sd), "provider": "gemini",
                               "status": st, "raw_status": st, "error": err})
            log_decision(fd, f"{shot_name(sd)} 任务 {tid} {st}：{text[:200]}（失败不计费）")

        if gemini_arrears(text):
            die("Gemini 账户欠费、未开通付费层或触达花费上限：停止，不充值。先把已有片段粗剪给用户看。", 3)
        if gemini_rate_limit(text):
            die(f"Gemini 任务触发频率或配额限流（非欠费，稍后重试）：{text}", 4)
        if st == "budget_exceeded":
            die(f"任务达到单次交互 token/推理预算上限（budget_exceeded，非账户欠费）：{text}", 1)
        if "safety" in omni_error_codes(err):
            die(f"任务被 Google 安全过滤（safety），已记账：不要原样重提。先改提示词或首尾帧，"
                f"重新审核、报价并取得用户同意后再提交。\n{text}", 1)
        die(f"任务 {st}：{text}", 1)

    takes = sd / "takes"
    takes.mkdir(exist_ok=True)
    n = len(list(takes.glob("take*.mp4"))) + 1
    dst = versioned(takes / f"take{n}.mp4")
    dl = gemini_cli(["video", "--resume", tid, "--out", str(dst), "--no-interactive", "-o", "json"], timeout=600)
    dl_meta = parse_json_output(dl.stdout)
    if dl_meta.get("path"):
        actual = Path(dl_meta["path"])
        if actual.exists():
            dst = actual
    if not dst.exists():
        die(f"Gemini 任务已完成但未找到下载的视频文件：{rel(dst)}")
    save_json(tasks_dir / f"{tid}.result.json", safe_result({**meta, "download": dl_meta}))

    if not out_tok:
        cost_usd = cost_yuan = None
    result = record_result(fd, {
        "task_id": tid, "shot": shot_name(sd), "provider": "gemini", "status": "succeeded",
        "tokens": out_tok, "input_tokens": in_tok,
        "cost_basis": "usage",
        "cost_usd": cost_usd, "cost_yuan": cost_yuan, "file": rel(dst),
    })
    cost_usd, cost_yuan = result["cost_usd"], result["cost_yuan"]
    note_tag = "暂按预估，以账单为准" if result["cost_basis"] == "estimate" else "以账单为准"
    usd_str = f"${cost_usd:.2f} ≈ " if cost_usd is not None else ""
    log_decision(fd, f"{shot_name(sd)} 生成完成：{rel(dst)}，{out_tok} token ≈ {usd_str}¥{cost_yuan}（{note_tag}）")
    print(f"✓ 已下载 {rel(dst)}　{out_tok} token ≈ {usd_str}¥{cost_yuan}")
    print("  提醒：我看不到动态、听不到声音。先抽帧检查（post.py frames），动态和声音要用户亲自看、听。")


def wait(sd: Path, tid: str, poll: int = 10, placeholder: str | None = None) -> None:
    fd = film_of(sd)
    if tid.startswith("image-"):
        die("图片任务无需视频轮询，费用核对请用 gemini_image.py settle", 2)
    if is_placeholder(tid) or not re.fullmatch(r"[a-zA-Z0-9_-]+", tid):
        die("请指定有效的真实视频任务 ID", 2)
    tasks = ledger_tasks(fd)
    provider = tasks.get(tid, {}).get("provider") or ("gemini" if tid.startswith("v1_") else "ark")
    placeholder = recovery_candidate(sd, tid, provider, placeholder, tasks)
    if provider == "gemini":
        wait_omni(sd, tid, poll, placeholder)
        return
    last_status = None
    t0 = time.time()
    while True:
        r = http("GET", f"{base_url()}/contents/generations/tasks/{tid}")
        st = r.get("status")
        if not isinstance(st, str) or not st:
            die("无法解析 Seedance 任务状态，请核实后用原任务 ID 继续 wait")
        if st in TERMINAL | PENDING:
            bind_recovery(sd, tid, placeholder, r)
            placeholder = None
        if st != last_status:
            print(f"  [{time.strftime('%H:%M:%S')}] {st}", flush=True)
            last_status = st
        if st in TERMINAL:
            break
        if time.time() - t0 > 3 * 3600:
            die(f"等了 3 小时还没完成，之后再用 video_gen.py wait {rel(sd)} {tid} 继续", 1)
        time.sleep(poll)

    (sd / "tasks").mkdir(exist_ok=True)
    save_json(sd / "tasks" / f"{tid}.result.json", safe_result(r))
    if st != "succeeded":
        err = safe_result(r.get("error") or {})
        text = json.dumps(err, ensure_ascii=False)
        record_result(fd, {"task_id": tid, "shot": shot_name(sd), "status": st, "error": err})
        log_decision(fd, f"{shot_name(sd)} 任务 {tid} {st}：{text[:200]}（失败不计费）")
        if any(m in text for m in CFG["arrears_markers"]):
            die("欠费/余额不足：停止，不充值。先把已有片段粗剪给用户看。", 3)
        die(f"任务 {st}：{text}")

    takes = sd / "takes"
    takes.mkdir(exist_ok=True)
    n = len(list(takes.glob("take*.mp4"))) + 1
    ext = ".mov" if r.get("output_format") == "mov" else ".mp4"
    dst = versioned(takes / f"take{n}{ext}")
    if not (r.get("content") or {}).get("video_url"):
        die("Seedance 已返回成功但没有视频地址，请核实后用原任务 ID 继续 wait")
    download(r["content"]["video_url"], dst)
    lf = (r.get("content") or {}).get("last_frame_url")
    if lf:
        download(lf, versioned(takes / f"{dst.stem}_lastframe.jpg"))
    usage = (r.get("usage") or {}).get("completion_tokens")
    model_id = r.get("model", "")
    alias = next((k for k, m in CFG["models"].items() if m["id"] == model_id), None)
    cost = None
    if usage and alias:
        price = CFG["models"][alias]["yuan_per_million_tokens"].get(r.get("resolution", "720p"))
        if price:
            cost = round(usage * price / 1e6, 2)
    result = record_result(fd, {"task_id": tid, "shot": shot_name(sd), "status": "succeeded", "tokens": usage,
                                "cost_yuan": cost, "cost_basis": "usage", "file": rel(dst), "seed": r.get("seed"),
                                "duration_returned": r.get("duration")})
    cost = result["cost_yuan"]
    note_tag = "暂按预估，以账单为准" if result["cost_basis"] == "estimate" else "以账单为准"
    log_decision(fd, f"{shot_name(sd)} 生成完成：{rel(dst)}，{usage} token ≈ ¥{cost}（{note_tag}）")
    print(f"✓ 已下载 {rel(dst)}　{usage} token ≈ ¥{cost}")
    print("  提醒：我看不到动态、听不到声音。先抽帧检查（post.py frames），动态和声音要用户亲自看、听。")


def cmd_wait(a):
    sd = Path(a.shot).resolve()
    placeholder = getattr(a, "placeholder", None)
    if placeholder and not a.task:
        die("--placeholder 需要同时指定核实过的真实任务 ID", 2)
    if a.task and is_placeholder(a.task):
        die(placeholder_hint(sd, a.task, shot_tasks(sd).get(a.task, {})), 2)
    tid = a.task or latest_task(sd)
    if not tid:
        die("这个镜头没有可以查询的提交记录")
    wait(sd, tid, a.poll, placeholder)


def cmd_void(a):
    """把核实过的「状态未知」记录标成作废，释放它冻结的预算。只改账本，不碰任何接口。"""
    sd = Path(a.shot).resolve()
    fd = film_of(sd)
    with budget_lock(fd, exclusive=True):
        void_task(a, sd, fd)


def void_task(a, sd: Path, fd: Path) -> None:
    t = shot_tasks(sd).get(a.task)
    if not t:
        die(f"{shot_name(sd)} 的账本里没有 {a.task}", 2)
    linked = t.get("status") == "linked"
    if t.get("status") != "unknown" and not linked:
        die(f"{a.task} 的状态是 {t.get('status')}：只有状态未知（unknown）的记录可以作废。"
            f"正常任务用 video_gen.py wait 查结果。", 2)
    note = (a.note or "").strip()
    if not note:
        die("--note 必填：写明怎么核实的（比如「AI Studio 用量页没有这次请求」「账单未扣费」）", 2)
    ledger_append(fd, {"task_id": a.task, "shot": shot_name(sd), "provider": t.get("provider"),
                       "status": "voided", "billed": False, "voided_from": t.get("raw_status") or "unknown",
                       "void_note": note})
    # 兼容原有 wait → void 操作，已关联的费用归真实任务，归档占位不释放第二次。
    action = f"费用已转至 {t['linked_to']}，仅归档占位" if linked else f"释放冻结预估 ¥{t.get('estimate_yuan')}"
    log_decision(fd, f"{shot_name(sd)} 作废状态未知的记录 {a.task}（{action}）：{note}")
    confirmed, pending = spent_yuan(fd)
    print(f"✓ 已作废 {a.task}，{action}。现在已确认 ¥{confirmed}，生成中 ¥{pending}")


def cmd_spend(a):
    fd = resolve_film(a.film)
    film = load_film(fd)
    tasks = ledger_tasks(fd)
    confirmed, pending = task_totals(tasks)
    print(f"预算 ¥{film.get('budget_yuan')}　已入账 ¥{confirmed}　在途或待核实 ¥{pending}　"
          f"剩余 ¥{round(float(film.get('budget_yuan') or 0) - confirmed - pending, 2)}")
    for tid, t in tasks.items():
        if t.get("status") == "linked":
            continue
        actual = t.get("cost_yuan")
        if actual is None and t.get("status") == "succeeded":
            actual = t.get("estimate_yuan")
        actual_str = f"¥{actual}" if actual is not None else "¥-"
        if t.get("cost_usd") is not None:
            usd_str = f"{t['cost_usd']:.5f}" if t.get("kind") == "image" else f"{t['cost_usd']:.2f}"
            actual_str += f" (${usd_str})"
        label = "生图" if t.get("kind") == "image" else t.get("shot", "视频")
        basis = {"usage": "用量折算", "bill": "已核账", "estimate": "暂按预估"}.get(t.get("cost_basis"), "实际")
        print(f"  {label:<6} {t.get('status'):<10} 预估 ¥{t.get('estimate_yuan')}  {basis} {actual_str}"
              f"  {t.get('file') or t.get('output', '')}  {tid}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common_args(p):
        p.add_argument("shot", help="镜头目录，如 films/片名/04_shots/S01")
        p.add_argument("--duration", type=int, required=True, help="生成秒数（整数）")
        p.add_argument("--model", choices=list(all_models()), help="默认用 film.json 的 default_model")
        p.add_argument("--resolution", help="默认 720p（后期再放大到 1080p）")

    p = sub.add_parser("quote", help="报价")
    common_args(p)
    p.set_defaults(func=cmd_quote)

    p = sub.add_parser("review", help="登记提交前审核结论（记下文件哈希）")
    p.add_argument("shot")
    p.add_argument("--verdict", required=True, choices=["通过", "不通过"])
    p.add_argument("--note", default="")
    p.add_argument("--reviewer", default="", help="谁审的，如「claude 子 agent」「codex 交叉审稿」")
    p.add_argument("--report", default="", help="审核报告路径（可选）")
    p.add_argument("--model", choices=list(all_models()),
                   help="按哪个模型审的（建议写上；提交时换了另一家的模型会要求重审）")
    p.set_defaults(func=cmd_review)

    p = sub.add_parser("submit", help="提交生成（不带 --approve 只报价）")
    common_args(p)
    p.add_argument("--seed", type=int)
    p.add_argument("--audio", dest="audio", action="store_true", default=True, help="生成同期声（默认）")
    p.add_argument("--no-audio", dest="audio", action="store_false")
    p.add_argument("--approve", action="store_true")
    p.add_argument("--approved-by", default="", help="用户同意本笔报价的原话")
    p.add_argument("--no-wait", action="store_true")
    p.add_argument("--poll", type=int, default=10)
    p.set_defaults(func=cmd_submit)

    p = sub.add_parser("wait", help="等结果并下载")
    p.add_argument("shot")
    p.add_argument("task", nargs="?")
    p.add_argument("--placeholder", help="找回真实任务时指定对应的待核实占位 ID，有多笔同服务商占位时必填")
    p.add_argument("--poll", type=int, default=10)
    p.set_defaults(func=cmd_wait)

    p = sub.add_parser("void", help="核实后作废一条状态未知的记录，释放冻结的预算（只改账本）")
    p.add_argument("shot")
    p.add_argument("task", help="账本里状态为 unknown 的任务 ID，如 unknown-omni-…")
    p.add_argument("--note", required=True, help="怎么核实的；账单显示扣了钱就不要作废")
    p.set_defaults(func=cmd_void)

    p = sub.add_parser("spend", help="花费汇总")
    p.add_argument("film")
    p.set_defaults(func=cmd_spend)

    a = ap.parse_args()
    a.func(a)


if __name__ == "__main__":
    main()
