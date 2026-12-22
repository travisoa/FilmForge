#!/usr/bin/env python3
"""Gemini 单张生图或局部编辑。默认只做本地检查与报价，不调用 CLI。

  gemini_image.py --prompt p.txt --out films/片名/03_style/samples/样帧.png [--ref 图.png ...]
  gemini_image.py --prompt - --out characters/角色/设定_特写.png --aspect 3:4 --budget 5
  gemini_image.py settle <影片或角色目录> <图片任务ID> --cost-yuan 0 --note 核实依据

逐张获批后加 --approve --approved-by "本笔批准原话"。建角色时可直接用 --ref
指定该角色的真人参考照，片内使用锁定设定图。不会自动重试。
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import math
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

from PIL import Image, ImageChops, ImageOps

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (PENDING, ROOT, budget_lock, character_owner, check_approval, die, find_film_dir,  # noqa: E402
                    gate_check, gemini_arrears, gemini_bin, gemini_rate_limit, ledger_append, ledger_read,
                    ledger_tasks, load_film, log_decision, merge_tasks, omni_config, photo_owners, rel,
                    sha256, spent_yuan, task_totals, versioned)

CONFIG = omni_config()
MODEL = CONFIG["image"]
CHARACTERS = ROOT / "characters"
HEADER = "Generate exactly one final image. Do not include a contact sheet unless requested.\n"


def account(out: Path) -> tuple[Path, bool]:
    """片内只能走影片预算。项目级角色建库不借用任意影片的预算。"""
    folder = find_film_dir(out.parent)
    if folder:
        return folder, False
    for parent in out.parents:
        if parent.parent == CHARACTERS and parent.is_dir():
            return parent, True
    die("--out 须在含 film.json 的影片或已建立的 characters/<角色名>/ 目录内", 2)


def is_character_ref(path: Path) -> bool:
    if photo_owners(path) or character_owner(path) is not None:
        return True
    chars = CHARACTERS.resolve()
    return any(p.is_relative_to(chars) for p in (path.absolute(), path.resolve()))


def static_photo(im: Image.Image, dst: Path) -> Path:
    """手机照片常是 MPO（JPEG 主图后附景深或增益图）。取主图按显示方向转存，不带拍摄信息。"""
    im.seek(0)
    ImageOps.exif_transpose(im).convert("RGB").save(dst, format="JPEG", quality=95, subsampling=0, exif=b"",
                                                    icc_profile=im.info.get("icc_profile"))
    return dst


def validate_inputs(a, folder: Path, character: bool, tmp: Path) -> None:
    """a.ref 保留原文件供记账与还原，a.send 是实际提交的文件，MPO 在 tmp 中转为静态 JPEG。"""
    if photo_owners(a.out) or a.out.suffix.lower() != ".png" or a.out.is_dir() or a.out.is_symlink():
        die("--out 请指定 ref/ 外的 PNG 文件，不能是符号链接", 2)
    if a.prompt != "-" and photo_owners(Path(a.prompt)):
        die("不能把 ref/ 文件作为提示词", 2)
    a.photos = [p for p in a.ref if photo_owners(p)]
    if a.photos and (not character or any(photo_owners(p) != [folder]
                                          or not p.resolve().is_relative_to(folder) for p in a.photos)):
        die("参考照片只能用于建立该角色，片内请使用已锁定的设定图", 2)
    ref_pool = a.ref[1:] if a.mask else a.ref
    a.character_refs = [p for p in ref_pool if is_character_ref(p)]
    if len(a.photos) > 4 or len(a.character_refs) > 4 or len(a.ref) > 14:
        die("最多 14 张参考图，其中角色参考最多 4 张", 2)
    if a.mask and (not a.ref or photo_owners(a.mask)):
        die("--mask 需要首个 --ref 作底图，蒙版不能来自参考照目录", 2)
    a.ref = [p.resolve() for p in a.ref]
    a.send = []
    for i, p in enumerate(a.ref, 1):
        with Image.open(p) as im:
            if im.format == "MPO":
                a.send.append(static_photo(im, tmp / f"ref-{i}.jpg"))
                print(f"  {rel(p)} 是手机多图照片（MPO），只取主图转成 JPEG 提交，原文件不变")
                continue
            if im.format not in {"PNG", "JPEG", "WEBP"} or getattr(im, "is_animated", False):
                die("只接受静态 PNG、JPEG 或 WebP 参考图", 2)
            im.load()
        a.send.append(p)
    if a.mask:
        a.mask = a.mask.resolve()
        with Image.open(a.ref[0]) as base, Image.open(a.mask) as mask:
            w, h = ImageOps.exif_transpose(base).size
            if mask.format != "PNG" or mask.size != (w, h) or getattr(mask, "is_animated", False):
                die("蒙版须为与底图按 EXIF 方向显示后同尺寸的静态 PNG", 2)
            if min(w, h) < 512 or w * h > 2048**2 or max(w, h) > 8 * min(w, h):
                die("蒙版底图短边至少 512，面积至多 2K，长短边比不超过 8:1", 2)
            colors = {c for _, c in mask.convert("RGBA").getcolors(2) or []}
            if (255, 255, 255, 255) not in colors or colors - {(0, 0, 0, 255), (255, 255, 255, 255)}:
                die("请用不透明黑白 PNG 蒙版，白色修改，黑色保留，至少需一个白点", 2)
        if a.aspect or a.image_size in ("4K", "8K"):
            die("蒙版沿用底图构图，勿传 --aspect，也不支持 4K / 8K 编辑", 2)
    max_bytes = int(CONFIG.get("max_inline_bytes", 14_000_000))
    total_bytes = sum(p.stat().st_size for p in (*a.send, *([a.mask] if a.mask else [])))
    if total_bytes > max_bytes:
        die(f"参考图与蒙版合计 {total_bytes / 1e6:.1f} MB，超过 Gemini 内联上限 {max_bytes / 1e6:.0f} MB，请先压小或精简参考图", 2)
    a.image_size = a.image_size or ("2K" if a.mask else "1K")
    if not a.mask and not a.aspect:
        a.aspect = "1:1" if character else load_film(folder).get("ratio", "16:9")
    if a.aspect and a.aspect not in MODEL["ratios"]:
        die(f"不支持画幅 {a.aspect}", 2)


def price(inputs: int, images: int, text: int) -> dict:
    rates = MODEL["usd_per_million"]
    usd = (inputs * rates["input"] + images * rates["image"] + text * rates["text"]) / 1e6
    # 逐笔向上取整到分，避免小额费用在片内预算中被低估。
    return {"usd": round(usd, 8), "yuan": math.ceil(usd * CONFIG["usd_to_cny"] * 100) / 100}


def usage_price(usage: dict) -> dict | None:
    """只有明确给出分模态的用量才按回执换算，否则保留预估。"""
    if not isinstance(usage, dict) or not isinstance(usage.get("output_tokens_by_modality"), list):
        return None
    inputs = usage.get("total_input_tokens")
    thoughts = 0 if usage.get("total_thought_tokens") is None else usage.get("total_thought_tokens")
    counts = {"image": 0, "text": 0}
    for item in usage["output_tokens_by_modality"]:
        if not isinstance(item, dict):
            return None
        kind, tokens = item.get("modality"), item.get("tokens")
        if kind not in counts or type(tokens) is not int or tokens < 0:
            return None
        counts[kind] += tokens
    if not counts["image"] or any(type(n) is not int or n < 0 for n in (inputs, thoughts)):
        return None
    if usage.get("total_output_tokens", sum(counts.values())) != sum(counts.values()):
        return None
    return price(inputs, counts["image"], counts["text"] + thoughts)


def command(a) -> list[str]:
    cmd = [gemini_bin(), "image", "--stdin", "-m", MODEL["id"], "--api-version", "v1beta",
           "--image-size", a.image_size, "--output-mime-type", "image/png", "--no-interactive",
           "--raw-response", "-o", "json", "--auto-continue=false", "--body", '{"store":false}']
    for p in a.send:
        cmd += ["--input", str(p)]
    if a.mask:
        cmd += ["--mask", str(a.mask)]
    if a.aspect:
        cmd += ["--aspect-ratio", a.aspect]
    if a.background:
        cmd += ["--background", a.background]
    return cmd


def save_image(a, response: dict, candidate: Path) -> tuple[Path, str]:
    parts = [part for step in response.get("steps", []) if step.get("type") == "model_output"
             for part in step.get("content", []) if part.get("type") == "image"]
    if response.get("status") != "completed" or len(parts) != 1:
        raise ValueError("未返回单张成图")
    raw = base64.b64decode(parts[0]["data"], validate=True)
    note = ""
    with Image.open(io.BytesIO(raw)) as im:
        if im.format != "PNG" or getattr(im, "is_animated", False):
            raise ValueError("返回格式不符")
        im.load()
        # 付费结果即使不符合蒙版/透明度要求也留作后期修复，不占用正式帧文件名。
        def keep_candidate(reason: str):
            with candidate.open("xb") as f:
                f.write(raw)
            raise ValueError(reason)

        result = im
        if a.mask:
            with Image.open(a.ref[0]) as base, Image.open(a.mask) as mask:
                original = ImageOps.exif_transpose(base).convert("RGBA")
                edited = im.convert("RGBA")
                resized = im.size != original.size
                if resized:
                    # 接口按 1K / 2K 档位出图，常与底图同画幅但像素数不同。画幅变了说明构图已动，不能硬拉伸。
                    if abs(im.width * original.height / (im.height * original.width) - 1) > 0.005:
                        keep_candidate("底图画幅变化")
                    edited = edited.resize(original.size, Image.LANCZOS)
                    note = f"返回 {im.width}×{im.height}，已缩放到底图尺寸。"
                # 对全部通道复查，服务端若改动选区外像素，按原始黑白蒙版还原。
                fixed = Image.composite(edited, original, mask.convert("L"))
                result = fixed
                restored = ImageChops.difference(fixed, edited).getbbox(alpha_only=False)
                if resized or restored:
                    buf = io.BytesIO()
                    fixed.save(buf, format="PNG")
                    raw = buf.getvalue()
                if restored:
                    note += "已按底图还原蒙版外像素"
        if a.background == "transparent":
            low, high = result.convert("RGBA").getchannel("A").getextrema()
            if low == 255 or high == 0:
                keep_candidate("缺少有效透明通道")
        dst = versioned(a.out)
        with dst.open("xb") as f:
            f.write(raw)
        print(f"✓ {rel(dst)}  {result.width}×{result.height}  {note}")
        return dst, note


def submit(a, folder: Path, prompt: str, est: dict, budget: float | None) -> None:
    inputs = {"kind": "image", "provider": "gemini", "model": MODEL["id"],
              "output": rel(a.out), "image_size": a.image_size, "aspect": a.aspect, "background": a.background,
              "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
              "refs_sha256": [sha256(p) for p in a.ref], "mask_sha256": sha256(a.mask) if a.mask else None}
    for task in ledger_tasks(folder).values():
        if task.get("status") in PENDING and all(task.get(k) == v for k, v in inputs.items()):
            die(f"同一输出和生图材料已有待核实任务 {task['task_id']}，请先核对账单并用 gemini_image.py settle 登记", 2)
    cmd = command(a)
    tid = "image-" + uuid.uuid4().hex
    a.out.parent.mkdir(parents=True, exist_ok=True)
    archive = a.out.parent / "_gemini"
    archive.mkdir(exist_ok=True)
    (archive / f"{tid}.prompt.txt").write_text(prompt, encoding="utf-8")
    entry = {"task_id": tid, **inputs,
             "approved_by": a.approved_by, "budget_yuan": budget,
             "estimate_yuan": est["yuan"], "estimate_usd": est["usd"], "usd_to_cny": CONFIG["usd_to_cny"]}
    # 先占用预算。进程中断、超时、回执不完整时都不能静默释放或自动重试。
    ledger_append(folder, {**entry, "status": "unknown"})
    log_decision(folder, f"Gemini 生图 {tid} {rel(a.out)} 预估 ¥{est['yuan']}，批准依据：{a.approved_by}")
    hint = f"{tid} 已冻结预估 ¥{est['yuan']}，请先核对账单再用 gemini_image.py settle 登记，不要重提"
    try:
        proc = subprocess.run(cmd, input=prompt, text=True, capture_output=True, timeout=a.timeout)
    except (subprocess.TimeoutExpired, UnicodeError):
        die(f"调用超时或回执无法解码。{hint}")
    except OSError:
        ledger_append(folder, {"task_id": tid, "status": "failed"})
        die("未能启动 gemini-api，请检查本机安装", 2)
    if proc.returncode:
        # 服务错误可能带密钥、原始图片或正文，不打印也不持久化。
        err_blob = f"{proc.stderr or ''}\n{proc.stdout or ''}"
        if gemini_arrears(err_blob):
            ledger_append(folder, {"task_id": tid, "status": "failed", "exit_code": 3})
            log_decision(folder, f"Gemini 生图 {tid} 付费层或余额异常，释放预估 ¥{est['yuan']}")
            die("Gemini 付费层或余额异常，已释放本次预估，停止提交，不充值", 3)
        if gemini_rate_limit(err_blob):
            ledger_append(folder, {"task_id": tid, "status": "failed", "exit_code": 4})
            log_decision(folder, f"Gemini 生图 {tid} 触发限流，释放预估 ¥{est['yuan']}")
            die("Gemini 限流，已释放本次预估，等待配额恢复后再试", 4)
        if proc.returncode in (2, 3):
            ledger_append(folder, {"task_id": tid, "status": "failed", "exit_code": 2})
            log_decision(folder, f"Gemini 生图 {tid} 参数或身份验证失败，释放预估 ¥{est['yuan']}")
            die("gemini-api 参数或身份验证失败，请检查 CLI 版本和登录状态", 2)
        die(f"gemini-api 请求失败。{hint}")
    candidate = archive / f"{tid}.candidate.png"
    try:
        response = json.loads(proc.stdout)
        dst, note = save_image(a, response, candidate)
        cost = usage_price(response.get("usage") or {})
    except (OSError, ValueError, TypeError, KeyError, AttributeError, Image.DecompressionBombError):
        if candidate.is_file():
            log_decision(folder, f"Gemini 生图 {tid} 未通过输出检查，保留候选 {rel(candidate)}，费用待核实")
            die(f"未通过蒙版尺寸或透明度检查。候选保存至 {rel(candidate)}。{hint}")
        die(f"未能核实或保存完整 PNG，请核对返回格式、透明度与蒙版尺寸。{hint}")
    settled = cost or est
    result = {"task_id": tid, "status": "succeeded", "file": rel(dst), "sha256": sha256(dst),
              "cost_basis": "usage" if cost else "estimate",
              "cost_yuan": settled["yuan"], "cost_usd": settled["usd"], "note": note}
    ledger_append(folder, result)
    charge = f"用量折算 ¥{cost['yuan']}" if cost else f"用量不完整，暂按预估 ¥{est['yuan']} 入账"
    log_decision(folder, f"Gemini 生图 {tid} 完成 {rel(dst)}，{charge}。{note}")
    print(f"{tid}  {charge}")
    if budget is not None and sum(spent_yuan(folder)) > budget:
        print("本次实际费用超过预留，累计已超预算。停止后续付费任务并核对账单。", file=sys.stderr)


def check_budget_and_quote(a, folder: Path, character: bool, est: dict, film: dict) -> float | None:
    budget = a.budget if character else film.get("budget_yuan")
    events = ledger_read(folder)
    if character and budget is None:
        # 不为跨片角色另设必填预算。已明确约定累计上限时，后续默认沿用。
        budget = next((e["budget_yuan"] for e in reversed(events)
                       if e.get("kind") == "image" and e.get("budget_yuan") is not None), None)
    confirmed, pending = task_totals(merge_tasks(events))
    cap = f"¥{budget}" if budget is not None else "未设置累计上限"
    print(f"账本 {rel(folder)}  已入账 ¥{confirmed}  在途或待核实 ¥{pending}  预算 {cap}")
    if not character or budget is not None:
        if type(budget) not in (int, float) or not math.isfinite(budget) or budget <= 0:
            die("付费预算须为正数，片内取 film.json，角色库可指定 --budget", 2)
    after = round(confirmed + pending + est["yuan"], 2)
    if not math.isfinite(after) or est["yuan"] <= 0 or (budget is not None and after > budget):
        die(f"超预算或无法核实费用，预计累计 ¥{after}，停止提交", 2)
    if budget is not None:
        print(f"提交后预计剩余 ¥{budget - after:.2f}")
    return budget


def run(a, folder: Path, character: bool) -> None:
    gate_check(a.out)
    with tempfile.TemporaryDirectory(prefix="gemini-image-") as tmp:
        validate_inputs(a, folder, character, Path(tmp))
        quote_or_submit(a, folder, character)


def quote_or_submit(a, folder: Path, character: bool) -> None:
    a.out = a.out.resolve()
    raw = sys.stdin.read() if a.prompt == "-" else Path(a.prompt).read_text(encoding="utf-8")
    if not raw.strip() or a.timeout <= 0:
        die("提示词不能为空，超时时间须为正数", 2)
    prompt = HEADER + raw.strip()
    est = price(len(prompt.encode()) + (len(a.ref) + bool(a.mask)) * MODEL["estimated_tokens_per_input_image"],
                MODEL["output_tokens"][a.image_size], MODEL["estimated_text_and_thought_tokens"])
    print(f"{MODEL['id']}  {a.image_size}  {a.aspect or '蒙版编辑'}  参考图 {len(a.ref)} 张"
          f"（角色参考 {len(a.character_refs)} 张，原始参考照 {len(a.photos)} 张）  "
          f"单张预估 ${est['usd']:.5f} ≈ ¥{est['yuan']:.2f}")
    print("包含输入与文本/思考预留，实际金额以 Google 账单为准。")
    film = load_film(folder)
    if not character and (a.budget is not None or film.get("image_route") == "codex"):
        die("片内遵循 film.json 生图分工与总预算，不能在此覆盖", 2)
    if character and a.budget is not None and (not math.isfinite(a.budget) or a.budget <= 0):
        die("付费预算须为正数，片内取 film.json，角色库可指定 --budget", 2)
    if not a.approve:
        check_budget_and_quote(a, folder, character, est, film)
        print("仅报价。逐张确认后再加 --approve --approved-by。")
        return
    check_approval(a.approved_by)
    if character and a.budget is not None and round(est["yuan"], 2) > a.budget:
        die(f"超预算或无法核实费用，预计累计 ¥{round(est['yuan'], 2)}，停止提交", 2)
    with budget_lock(folder, exclusive=True):
        budget = check_budget_and_quote(a, folder, character, est, film)
        submit(a, folder, prompt, est, budget)


def settle(argv) -> None:
    ap = argparse.ArgumentParser(description="按已核实账单更正生图费用，未扣费填 0。只追加本地记录。")
    ap.add_argument("folder", type=Path)
    ap.add_argument("task")
    ap.add_argument("--cost-yuan", type=float, required=True)
    ap.add_argument("--note", required=True)
    a = ap.parse_args(argv)
    folder = a.folder.resolve()
    if not a.note.strip() or not math.isfinite(a.cost_yuan) or a.cost_yuan < 0:
        die("须提供核实依据和非负有限金额", 2)
    if not (folder / "ledger.jsonl").is_file() or account(folder / "image.png")[0] != folder:
        die("请指定影片目录或角色目录", 2)
    with budget_lock(folder, exclusive=True):
        task = ledger_tasks(folder).get(a.task, {})
        if task.get("kind") != "image" or task.get("status") not in ("unknown", "succeeded") \
                or task.get("cost_basis") == "bill":
            die("只能核对尚未结算的生图记录", 2)
        status = "succeeded" if task.get("file") else ("billed" if a.cost_yuan else "voided")
        ledger_append(folder, {"task_id": a.task, "status": status, "cost_basis": "bill",
                               "cost_yuan": a.cost_yuan, "cost_usd": None, "billed": a.cost_yuan > 0,
                               "note": a.note})
        log_decision(folder, f"核对 Gemini 生图 {a.task} ¥{a.cost_yuan}，依据：{a.note}")
        print(f"✓ 已登记 {a.task} ¥{a.cost_yuan}")


def main():
    if sys.argv[1:2] == ["settle"]:
        return settle(sys.argv[2:])
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--prompt", required=True, help="提示词文件，- 表示从标准输入读")
    ap.add_argument("--out", type=Path, required=True, help="PNG 目标，已有文件自动分版")
    ap.add_argument("--ref", type=Path, action="append", default=[], help="可重复，蒙版编辑时首张作底图")
    ap.add_argument("--mask", type=Path, help="与底图同尺寸的黑白 PNG，白改黑留")
    ap.add_argument("--aspect", "--aspect-ratio", choices=MODEL["ratios"])
    ap.add_argument("--image-size", choices=MODEL["output_tokens"], help="默认 1K，蒙版默认 2K")
    ap.add_argument("--background", choices=["auto", "transparent", "opaque"])
    ap.add_argument("--budget", type=float, help="可选的角色累计预算（元），后续沿用。片内直接读影片预算")
    ap.add_argument("--approve", action="store_true")
    ap.add_argument("--approved-by", help="本次报价的批准原话")
    ap.add_argument("--timeout", type=int, default=300)
    a = ap.parse_args()
    try:
        folder, character = account(a.out.resolve())
        run(a, folder, character)
    except (OSError, UnicodeError, ValueError, Image.DecompressionBombError) as exc:
        die(f"本地文件或参数异常（{type(exc).__name__}），请检查输入及账本", 2)


if __name__ == "__main__":
    main()
