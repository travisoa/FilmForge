#!/usr/bin/env python3
"""交叉审稿：把审核材料交给另一个模型（Codex 或 Claude）独立审；拿不到结论时换回导演自己这一方审。

  review.py shot <镜头目录> --director claude|codex [--by auto|codex|claude] [--model omni] [--duration 5]
                 [--file 分镜表.md --file 色表.md] [--image 设定图.png] [--no-register]
  review.py run  --template prompts/02_故事审核.md --file 01_story/故事_v3.md --director claude [-o 报告.md]

规则：
- --by auto（默认）：先交给导演之外的那个模型审（交叉审稿）；它额度不够、没登录、超时或出错时，
  自动换导演自己这一方，开一个全新的只读会话审（自审兜底）。--by codex / --by claude 只用指定的一方。
- 两边都拿不到结论时退出（有一方是额度问题时退出码 4）。导演照旧可以用自己的子 agent 按模板审，
  再用 video_gen.py review 登记，--reviewer 写明是谁审的。
- 审稿方只拿到审核模板和材料原文（图片作附件或给路径），不给对话记录，也不给导演的结论。
  Codex 在空目录里以只读沙箱运行；Claude 以受限模式运行，只能读复制到临时目录里的送审图片，不加载 MCP。
- review.json 记下按哪个模型审的；提交时换成另一家的模型（如按 mini 审、用 omni 提交），video_gen.py 会要求重审。
- shot 默认把结论登记进 review.json（等同 video_gen.py review），并记下审稿模型和报告路径；
  审核期间 prompt.txt / first.png / last.png 被改过就拒绝登记。
- 报告存到 镜头目录/reviews/ 或 -o 指定的位置；结论追加到 审核记录.md。
- 审稿会消耗所选服务的额度，计费方式取决于 CLI 的登录和账户配置。

退出码：0 拿到结论（通过、不通过都是 0，看输出）；1 出错；2 参数或文件问题、审核期间文件被改；
4 两边都没拿到结论，且至少一方是额度用完。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import video_gen  # noqa: E402
from common import ROOT, die, find_film_dir, load_film, log_decision, now, rel, resolve_film, sha256, versioned  # noqa: E402

PROMPTS = ROOT / "prompts"
REVIEWERS = ("codex", "claude")
SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["通过", "不通过"]},
        "issues": {"type": "array", "items": {"type": "string"}},
        "summary": {"type": "string"},
    },
    "required": ["verdict", "issues", "summary"],
    "additionalProperties": False,
}
# 只拿来匹配 CLI 的错误输出（英文），不匹配审稿方写的正文，免得材料里的字眼把普通报错误判成额度用完
QUOTA_MARKERS = ("usage limit", "rate limit", "rate_limit", "quota", "limit reached", "credit balance",
                 "too many requests")
MAX_TEXT_CHARS = 200_000


# ---------- 结论解析 ----------

def parse_verdict(text) -> dict | None:
    """从审稿方的输出里取出 {verdict, issues, summary}；取不到返回 None。"""
    if isinstance(text, dict):
        obj = text
    else:
        s = (text or "").strip()
        if not s:
            return None
        obj = None
        try:
            obj = json.loads(s)
        except json.JSONDecodeError:
            # 正文里夹着 JSON 时，从每个「{」起试着解析一个完整对象，取第一个带结论的
            dec = json.JSONDecoder()
            for m in re.finditer(r"\{", s):
                try:
                    cand, _ = dec.raw_decode(s, m.start())
                except json.JSONDecodeError:
                    continue
                if isinstance(cand, dict) and cand.get("verdict") in ("通过", "不通过"):
                    obj = cand
                    break
    if not isinstance(obj, dict) or obj.get("verdict") not in ("通过", "不通过"):
        return None
    issues = obj.get("issues") or []
    if not isinstance(issues, list):
        issues = [str(issues)]
    return {"verdict": obj["verdict"], "issues": [str(x) for x in issues], "summary": str(obj.get("summary") or "")}


def is_quota(text: str) -> bool:
    low = (text or "").lower()
    return any(m in low for m in QUOTA_MARKERS) or bool(re.search(r"\b429\b", low))


def fail(reviewer: str, reason: str, detail: str, model: str = "") -> dict:
    return {"reviewer": reviewer, "ok": False, "reason": reason, "detail": (detail or "").strip()[-800:],
            "model": model}


# ---------- 两个审稿方 ----------

def cli_version(exe: str) -> str:
    try:
        r = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=30)
        return (r.stdout or r.stderr).strip().splitlines()[0] if (r.stdout or r.stderr).strip() else ""
    except Exception:  # noqa: BLE001  版本号只用于记录
        return ""


def prompt_text(prompt, images: list[tuple[str, Path]]) -> str:
    """prompt 可以是写好的字符串，也可以是「按实际图片路径生成提示词」的函数。"""
    return prompt(images) if callable(prompt) else prompt


def run_codex(prompt, images: list[tuple[str, Path]], timeout: int, effort: str) -> dict:
    exe = shutil.which("codex")
    if not exe:
        return fail("codex", "missing", "找不到 codex 命令")
    version = cli_version(exe)
    text = prompt_text(prompt, images)
    with tempfile.TemporaryDirectory(prefix="review-codex-") as td:
        work = Path(td) / "work"
        work.mkdir()
        schema = Path(td) / "schema.json"
        schema.write_text(json.dumps(SCHEMA, ensure_ascii=False), encoding="utf-8")
        last = Path(td) / "last.txt"
        cmd = [exe, "exec", "--skip-git-repo-check", "-s", "read-only", "--ephemeral", "--json",
               "-C", str(work), "-c", f'model_reasoning_effort="{effort}"',
               "--output-schema", str(schema), "-o", str(last)]
        for _, im in images:
            cmd += ["-i", str(im)]
        cmd.append("-")
        try:
            proc = subprocess.run(cmd, input=text, capture_output=True, text=True, timeout=timeout, cwd=work)
        except subprocess.TimeoutExpired:
            return fail("codex", "timeout", f"超过 {timeout} 秒没结束", version)
        data = parse_verdict(last.read_text(encoding="utf-8")) if last.exists() else None
    errors = []  # 只收 CLI 报的错误事件，不收审稿方写的正文
    for line in (proc.stdout or "").splitlines():
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(ev, dict):
            continue
        item = ev.get("item") if isinstance(ev.get("item"), dict) else {}
        if data is None and item.get("type") == "agent_message":
            data = parse_verdict(item.get("text")) or data
        if ev.get("type") in ("error", "turn.failed") or item.get("type") == "error":
            for v in (ev.get("message"), ev.get("error"), item.get("message")):
                if isinstance(v, dict):
                    v = v.get("message") or json.dumps(v, ensure_ascii=False)
                if v:
                    errors.append(str(v))
    if data is None:
        err_text = "\n".join([*errors, proc.stderr or ""]).strip()
        return fail("codex", "quota" if is_quota(err_text) else "error",
                    f"退出码 {proc.returncode}：{err_text or (proc.stdout or '').strip()}", version)
    return {"reviewer": "codex", "ok": True, "data": data, "model": version, "prompt": text}


def run_claude(prompt, images: list[tuple[str, Path]], timeout: int, effort: str) -> dict:
    exe = shutil.which("claude")
    if not exe:
        return fail("claude", "missing", "找不到 claude 命令")
    cmd = [exe, "-p", "--restricted", "--strict-mcp-config", "--no-session-persistence",
           "--permission-prompts", "none",
           "--output-format", "json", "--json-schema", json.dumps(SCHEMA, ensure_ascii=False)]
    cmd += ["--tools", "Read", "--allowedTools", "Read"] if images else ["--tools", ""]
    with tempfile.TemporaryDirectory(prefix="review-claude-") as td:
        work = Path(td).resolve()
        # 送审图片复制进这个临时工作目录，Claude 只能读这里：看不到原目录里的旧审核结论、
        # 角色目录里的真人参考照片等。目录在审完（含超时、出错）后自动删除。
        copies = []
        for i, (label, src) in enumerate(images, 1):
            dst = work / f"{i:02d}{Path(src).suffix.lower() or '.png'}"
            shutil.copyfile(src, dst)
            copies.append((label, dst))
        text = prompt_text(prompt, copies)
        try:
            proc = subprocess.run(cmd, input=text, capture_output=True, text=True, timeout=timeout, cwd=work)
        except subprocess.TimeoutExpired:
            return fail("claude", "timeout", f"超过 {timeout} 秒没结束")
    try:
        out = json.loads(proc.stdout or "")
    except json.JSONDecodeError:
        out = {}
    model = ",".join((out.get("modelUsage") or {}).keys()) if isinstance(out, dict) else ""
    if not isinstance(out, dict) or out.get("is_error") or out.get("subtype") not in (None, "success"):
        detail = (out.get("result") if isinstance(out, dict) else "") or proc.stderr or proc.stdout or ""
        blob = f"{detail}\n{out.get('api_error_status', '') if isinstance(out, dict) else ''}\n{proc.stderr}"
        return fail("claude", "quota" if is_quota(blob) else "error", f"退出码 {proc.returncode}：{detail}", model)
    data = parse_verdict(out.get("structured_output")) or parse_verdict(out.get("result"))
    if data is None:
        return fail("claude", "error", f"没解析出结论：{str(out.get('result'))[:400]}", model)
    return {"reviewer": "claude", "ok": True, "data": data, "model": model, "prompt": text}


RUNNERS = {"codex": run_codex, "claude": run_claude}


# ---------- 提示词与流程 ----------

def read_text(path: Path) -> str:
    s = path.read_text(encoding="utf-8")
    if len(s) > MAX_TEXT_CHARS:
        s = s[:MAX_TEXT_CHARS] + f"\n……（后面还有 {len(s) - MAX_TEXT_CHARS} 字，已截断）"
    return s


def build_prompt(template: str, texts: list[tuple[str, str]], images: list[tuple[str, Path]],
                 reviewer: str, context: list[str]) -> str:
    lines = [
        "你是独立审核，第一次看到这些材料。只读不改，只挑错；没把握的地方写「可能」。",
        "只根据下面给出的材料判断：不要调用记忆检索、MCP、网络或命令，也不要读材料以外的文件。",
    ]
    if images:
        if reviewer == "codex":
            lines.append("附图按顺序是：" + "；".join(f"{i}. {label}" for i, (label, _) in enumerate(images, 1)) + "。")
        else:
            lines.append("图片用 Read 工具打开下面这些路径查看（只读这些）：")
            lines += [f"- {label}：{p}" for label, p in images]
    lines += ["", "## 审核要求（模板原文；方括号是占位，对应下面给出的实际材料）", template.strip()]
    if context:
        lines += ["", "## 基本信息"] + [f"- {c}" for c in context]
    lines += ["", "## 材料"]
    for label, content in texts:
        lines += [f"### {label}", "<<<材料开始>>>", content.rstrip(), "<<<材料结束>>>", ""]
    lines += ["## 输出",
              "最后只输出一个 JSON 对象：verdict 只能是「通过」或「不通过」；issues 逐条写要改什么或可能的风险，"
              "没有就给空数组；summary 用一两句中文总结。"]
    return "\n".join(lines)


def reviewer_order(by: str, director: str | None) -> list[str]:
    if by in REVIEWERS:
        return [by]
    if director not in REVIEWERS:
        die("--by auto 需要 --director claude|codex（导演是谁，才知道交叉审稿该交给谁）", 2)
    other = "codex" if director == "claude" else "claude"
    return [other, director]


def mode_text(res: dict, director: str | None, attempts: list[dict]) -> str:
    who = res["reviewer"]
    if director and who != director:
        kind = "交叉审稿"
    elif director:
        kind = "自审"
    else:
        kind = "指定审稿"
    failed = [a for a in attempts if not a["ok"]]
    if failed:
        reasons = "，".join(f"{a['reviewer']} {REASON_ZH.get(a['reason'], a['reason'])}" for a in failed)
        kind += f"兜底（{reasons}）"
    return kind


REASON_ZH = {"quota": "额度不够", "missing": "没装", "timeout": "超时", "error": "出错"}


def review(template: str, texts: list[tuple[str, str]], images: list[tuple[str, Path]], context: list[str],
           by: str, director: str | None, timeout: int, effort: str) -> tuple[dict, list[dict], str]:
    attempts: list[dict] = []
    for who in reviewer_order(by, director):
        def build(imgs, who=who):
            return build_prompt(template, texts, imgs, who, context)
        print(f"→ 交给 {who} 审稿（只读、独立会话），通常 1–5 分钟……", flush=True)
        res = RUNNERS[who](build, images, timeout, effort)
        attempts.append(res)
        if res["ok"]:
            return res, attempts, res.get("prompt", "")
        print(f"  {who} 没拿到结论（{REASON_ZH.get(res['reason'], res['reason'])}）：{res['detail'][:300]}",
              file=sys.stderr, flush=True)
    reasons = "；".join(f"{a['reviewer']} {REASON_ZH.get(a['reason'], a['reason'])}" for a in attempts)
    die(f"审稿方都没拿到结论（{reasons}）。可以照旧用自己的子 agent 按模板审，"
        f"再用 video_gen.py review 登记（--reviewer 写明是谁审的）。", 4 if any(a["reason"] == "quota" for a in attempts) else 1)


def write_report(path: Path, title: str, res: dict, attempts: list[dict], director: str | None,
                 materials: list[tuple[str, Path]], prompt: str) -> None:
    d = res["data"]
    lines = [f"# {title}", "",
             f"- 时间：{now()}",
             f"- 结论：**{d['verdict']}**",
             f"- 审稿：{res['reviewer']}（{res.get('model') or '模型未知'}），{mode_text(res, director, attempts)}",
             f"- 导演：{director or '未注明'}"]
    for a in attempts:
        if not a["ok"]:
            lines.append(f"- 未用上：{a['reviewer']} {REASON_ZH.get(a['reason'], a['reason'])}：{a['detail'][:300]}")
    lines += ["", "## 总结", d["summary"] or "（无）", "", "## 问题"]
    lines += [f"{i}. {x}" for i, x in enumerate(d["issues"], 1)] or ["（无）"]
    lines += ["", "## 送审材料"]
    lines += [f"- {label}：`{rel(p)}`（sha256 {sha256(p)[:12]}）" for label, p in materials]
    lines += [f"- 送审提示词 sha256：{hashlib.sha256(prompt.encode('utf-8')).hexdigest()[:12]}", ""]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")


def template_path(name: str) -> Path:
    p = Path(name)
    if p.exists():
        return p.resolve()
    hits = sorted(PROMPTS.glob(f"{name}*.md"))
    if len(hits) == 1:
        return hits[0]
    die(f"找不到审核模板：{name}（给路径，或 prompts/ 下的编号如 02、07、09）", 2)


def existing(paths: list[str], kind: str) -> list[Path]:
    out = []
    for s in paths or []:
        p = Path(s).resolve()
        if not p.exists():
            die(f"{kind}不存在：{s}", 2)
        out.append(p)
    return out


# ---------- 子命令 ----------

def cmd_shot(a):
    sd = Path(a.shot).resolve()
    fd = find_film_dir(sd)
    if not fd:
        die(f"{rel(sd)} 不在任何片子目录里（找不到 film.json）", 2)
    film = load_film(fd)
    files = video_gen.shot_files(sd)
    missing = [p.name for p in files.values() if not p.exists()]
    if missing:
        die(f"缺 {', '.join(missing)}，不能送审", 2)
    before = {k: sha256(p) for k, p in files.items()}
    tpl = template_path(a.template or "07")

    raw_prompt = files["prompt"].read_text(encoding="utf-8")
    alias = a.model or film.get("default_model") or video_gen.CFG["default_model"]
    provider = video_gen.model_info(alias)["provider"]  # 片子默认模型写错了也在这里报错，不花审稿额度
    texts_files: list[tuple[str, Path]] = [("提示词 prompt.txt", files["prompt"])]
    if (sd / "plan.md").exists():
        texts_files.append(("镜头计划 plan.md", sd / "plan.md"))
    texts_files += [(f"补充材料 {p.name}", p) for p in existing(a.file, "补充材料")]
    texts_files.append(("易错对照表", PROMPTS / "06_模型易错对照表.md"))
    texts = [(label, read_text(p)) for label, p in texts_files]
    if provider == "gemini":
        sent = video_gen.omni_prompt(raw_prompt)
        if sent.strip() != raw_prompt.strip():
            texts.insert(1, ("实际发送的提示词（脚本在末尾追加英文句后的全文）", sent))
    images = [("首帧 first.png", files["first"]), ("尾帧 last.png", files["last"])]
    images += [(f"补充图片 {p.name}", p) for p in existing(a.image, "补充图片")]
    context = [f"镜头：{sd.name}", f"模型：{alias}", f"片子画幅：{film.get('ratio', '16:9')}"]
    if a.duration:
        context.append(f"拟提交时长：{a.duration} 秒")

    res, attempts, prompt = review(tpl.read_text(encoding="utf-8"), texts, images, context,
                                   a.by, a.director, a.timeout, a.effort)
    report = versioned(sd / "reviews" / f"{time.strftime('%Y%m%d-%H%M%S')}_{res['reviewer']}.md")
    write_report(report, f"{sd.name} 提交前审核", res, attempts, a.director, texts_files + images, prompt)
    d = res["data"]
    print_result(res, attempts, a.director, report)

    after = {k: sha256(p) for k, p in files.items()}
    if after != before:
        changed = [files[k].name for k in files if after[k] != before[k]]
        die(f"审核期间 {', '.join(changed)} 改过，这次结论对应的是旧版本，不登记。改完后重新送审。", 2)
    if a.no_register:
        print("（按 --no-register 没有登记。要登记就用 video_gen.py review。）")
        return
    reviewer = f"{res['reviewer']}（{res.get('model') or '模型未知'}，{mode_text(res, a.director, attempts)}）"
    note = d["summary"] + (f" 问题 {len(d['issues'])} 条。" if d["issues"] else "")
    video_gen.register_review(sd, d["verdict"], note, reviewer=reviewer, report=rel(report), hashes=before,
                              extra={"review_mode": mode_text(res, a.director, attempts),
                                     "model": alias, "provider": provider})


def cmd_run(a):
    tpl = template_path(a.template)
    files = existing(a.file, "材料")
    images = existing(a.image, "图片")
    if not files and not images:
        die("至少给一个 --file 或 --image", 2)
    fd = resolve_film(a.film) if a.film else find_film_dir((files or images)[0])
    texts_files = [(f"材料 {p.name}", p) for p in files]
    texts = [(label, read_text(p)) for label, p in texts_files]
    imgs = [(f"图片 {p.name}", p) for p in images]
    res, attempts, prompt = review(tpl.read_text(encoding="utf-8"), texts, imgs, [], a.by, a.director,
                                   a.timeout, a.effort)
    if a.out:
        out = versioned(Path(a.out))  # 已有同名报告时存成 _v2、_v3，不覆盖旧报告
    elif fd:
        out = versioned(fd / "reviews" / f"{time.strftime('%Y%m%d-%H%M%S')}_{tpl.stem}_{res['reviewer']}.md")
    else:
        die("不在片子目录里时要用 -o 指定报告路径", 2)
    write_report(out, f"{tpl.stem}", res, attempts, a.director, texts_files + imgs, prompt)
    print_result(res, attempts, a.director, out)
    if fd:
        d = res["data"]
        log_decision(fd, f"{tpl.stem}（审稿：{res['reviewer']}，{mode_text(res, a.director, attempts)}）："
                         f"{d['verdict']}。{d['summary']} 报告 {rel(out)}")


def print_result(res: dict, attempts: list[dict], director: str | None, report: Path) -> None:
    d = res["data"]
    print(f"结论：{d['verdict']}　审稿：{res['reviewer']}（{mode_text(res, director, attempts)}）")
    if d["summary"]:
        print(f"总结：{d['summary']}")
    for i, x in enumerate(d["issues"], 1):
        print(f"  {i}. {x}")
    print(f"报告：{rel(report)}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p):
        p.add_argument("--director", choices=REVIEWERS, help="导演是谁（--by auto 时必填）")
        p.add_argument("--by", default="auto", choices=("auto", *REVIEWERS),
                       help="auto：先交叉审稿，拿不到结论再自审；也可指定只用一方")
        p.add_argument("--file", action="append", default=[], help="补充文本材料，可多次给")
        p.add_argument("--image", action="append", default=[], help="补充图片，可多次给")
        p.add_argument("--timeout", type=int, default=900, help="每一方最多等多少秒，默认 900")
        p.add_argument("--effort", default="medium", help="Codex 推理强度，默认 medium（省额度）")

    p = sub.add_parser("shot", help="提交前审核一个镜头（默认按 prompts/07），并登记结论")
    p.add_argument("shot")
    p.add_argument("--template", help="审核模板，默认 07")
    p.add_argument("--model", choices=list(video_gen.all_models()),
                   help="按哪个视频模型审（可选项来自 config/ 下的模型配置），默认 film.json 的 default_model")
    p.add_argument("--duration", type=int, help="拟提交时长（秒）")
    p.add_argument("--no-register", action="store_true", help="只审不登记")
    common(p)
    p.set_defaults(func=cmd_shot)

    p = sub.add_parser("run", help="按任意审核模板审（故事 02、分镜、成片复核 09 等），只写报告和审核记录")
    p.add_argument("--template", required=True, help="模板路径或编号，如 02、09")
    p.add_argument("--film", help="片名或片子目录（默认从第一个材料往上找）")
    p.add_argument("-o", "--out", help="报告路径，如 01_story/故事审核_v3.md（已存在时自动存成 _v4 等，不覆盖）")
    common(p)
    p.set_defaults(func=cmd_run)

    a = ap.parse_args()
    a.func(a)


if __name__ == "__main__":
    main()
