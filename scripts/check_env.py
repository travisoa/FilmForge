#!/usr/bin/env python3
"""环境自检：Codex、Claude 审稿（可选）、ffmpeg、Python 依赖、ARK / Gemini API Key、中文字体、配音和 Colab（可选）。只读，不改任何东西。

  python3 scripts/check_env.py
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VENV_PY = ROOT / ".venv" / "bin" / "python"
results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str):
    results.append((name, ok, detail))


def sh(cmd: list[str]) -> tuple[int, str]:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        return r.returncode, (r.stdout + r.stderr).strip()
    except (FileNotFoundError, subprocess.TimeoutExpired) as e:
        return 127, str(e)


# Codex
codex = shutil.which("codex")
if codex:
    _, ver = sh(["codex", "--version"])
    code, login = sh(["codex", "login", "status"])
    _, feats = sh(["codex", "features", "list"])
    img = any(line.split()[:1] == ["image_generation"] and line.split()[-1] == "true" for line in feats.splitlines())
    check("Codex（画师）", code == 0 and img, f"{ver}；{login.splitlines()[0] if login else '未登录'}；"
          f"image_generation {'已开启' if img else '未开启'}")
else:
    check("Codex（画师）", False, "没装 codex 命令")

# Claude Code（review.py 交叉审稿 / 自审兜底用，可选）
if shutil.which("claude"):
    _, cver = sh(["claude", "--version"])
    ccode, cauth = sh(["claude", "auth", "status"])
    try:
        logged_in = ccode == 0 and json.loads(cauth).get("loggedIn") is True
    except json.JSONDecodeError:
        logged_in = False
    check("Claude 审稿（可选）", logged_in, f"{cver}；{'已登录' if logged_in else '未登录：请用户本人运行 claude auth login'}")
else:
    check("Claude 审稿（可选）", False, "没装 claude 命令（review.py 交给 Claude 审稿时才需要）")

# ffmpeg
for tool in ("ffmpeg", "ffprobe"):
    p = shutil.which(tool)
    if p:
        _, v = sh([tool, "-version"])
        check(tool, True, v.splitlines()[0] if v else p)
    else:
        check(tool, False, "没装：brew install ffmpeg")

# Python
if VENV_PY.exists():
    code, out = sh([str(VENV_PY), "-c", "import PIL, numpy, sys; print(sys.version.split()[0], 'Pillow', PIL.__version__, 'numpy', numpy.__version__)"])
    check("项目 Python（.venv）", code == 0, out if code == 0 else "缺依赖：.venv/bin/pip install -r requirements.txt")
else:
    check("项目 Python（.venv）", False, "没有 .venv：python3 -m venv .venv && .venv/bin/pip install -r requirements.txt")

# ARK API Key（只看有没有，不读值）
cfg = json.loads((ROOT / "config" / "seedance.json").read_text(encoding="utf-8"))
svc = cfg["keychain_service"]
if os.environ.get("ARK_API_KEY"):
    check("ARK API Key（Seedance）", True, "环境变量 ARK_API_KEY 已设置")
else:
    code, _ = sh(["security", "find-generic-password", "-a", os.environ.get("USER", ""), "-s", svc])
    check("ARK API Key（Seedance）", code == 0,
          f"钥匙串条目 {svc} 已存在" if code == 0 else
          f'没找到。请用户自己运行：security add-generic-password -a "$USER" -s {svc} -U -w')

# Gemini API（Omni 视频模型 + Gemini TTS 配音，可选；只看有没有登录凭证，不读明文 Key）
gcli = shutil.which("gemini-api") or str(Path.home() / ".local/bin/gemini-api")
if Path(gcli).exists():
    _, gver = sh([gcli, "--version"])
    ver_line = gver.splitlines()[0].strip() if gver else "gemini-api"
    if os.environ.get("GEMINI_API_KEY"):
        check("Gemini API（Omni/TTS，可选）", True, f"{ver_line}；环境变量 GEMINI_API_KEY 已设置（Omni 需 Paid Tier）")
    else:
        code, who = sh([gcli, "whoami", "--no-interactive"])
        has_cred = code == 0 and any(tag in who for tag in ("[keyring]", "[env]", "[config]"))
        check("Gemini API（Omni/TTS，可选）", has_cred,
              f"{ver_line}；已配置凭证（支持 --model omni 与 gemini-api tts）" if has_cred else
              f"{ver_line}；未配置 Key，请用户本人在终端运行：{gcli} auth login")
else:
    check("Gemini API（Omni/TTS，可选）", False, "没装 gemini-api（用 --model omni 或 gemini-api tts 时才需要）")

# 中文字体（草图、总表标签用）
fonts = [Path.home() / "Library/Fonts/msyh.ttc", Path("/System/Library/Fonts/Hiragino Sans GB.ttc"),
         Path("/System/Library/Fonts/STHeiti Medium.ttc")]
f = next((p for p in fonts if p.exists()), None)
check("中文字体", f is not None, str(f) if f else "没找到，草图上的中文会显示不出来")

# 配音：Azure TTS（可选，只查钥匙串条目存在性，不带 -w 读密码）
tts = Path.home() / ".local/bin/azure-tts"
if tts.exists():
    has_az = bool(os.environ.get("AZURE_SPEECH_KEY")) or sh(["security", "find-generic-password", "-s", "azure-speech-key"])[0] == 0
    check("配音 azure-tts（可选）", has_az,
          f"{tts}；钥匙串 azure-speech-key 已配置" if has_az else
          '脚本已装，缺密钥：security add-generic-password -a "$USER" -s azure-speech-key -U -w')
else:
    check("配音 azure-tts（可选）", False, "没装（Azure 旁白配音才需要）")

# 配音：MiniMax TTS（可选，只查钥匙串条目存在性，不带 -w 读密码）
mtts = Path.home() / ".local/bin/minimax-tts"
if mtts.exists():
    mcfg_file = Path.home() / ".config/minimax-speech/config"
    mhost = os.environ.get("MINIMAX_API_HOST", "")
    if not mhost and mcfg_file.exists():
        for line in mcfg_file.read_text(encoding="utf-8").splitlines():
            if line.strip().startswith("MINIMAX_API_HOST="):
                mhost = line.split("=", 1)[1].strip()
    mhost = mhost or "https://api.minimax.io"
    has_mm = bool(os.environ.get("MINIMAX_API_KEY")) or sh(["security", "find-generic-password", "-s", "minimax-api-key"])[0] == 0
    check("配音 minimax-tts（可选）", has_mm,
          f"{mtts}（{mhost}；钥匙串 minimax-api-key 已配置）" if has_mm else
          f'脚本已就绪（{mhost}），待录入密钥：security add-generic-password -a "$USER" -s minimax-api-key -U -w')
else:
    check("配音 minimax-tts（可选）", False, "没装（MiniMax 配音才需要）")

# Colab（deliver --sr 的 AI 超分）。没登录时 colab 会等授权码，所以 stdin 给空，让它直接失败
colab = shutil.which("colab") or str(Path.home() / ".local/bin/colab")
if Path(colab).exists():
    try:
        r = subprocess.run([colab, "usage"], input="", capture_output=True, text=True, timeout=60)
        text = r.stdout + r.stderr
        bal = next((line.strip() for line in text.splitlines() if "balance" in line.lower()), "")
        check("Colab AI 超分（可选）", r.returncode == 0 and bool(bal),
              bal if r.returncode == 0 and bal else "没登录：请用户本人在终端运行 colab usage 完成授权")
    except subprocess.TimeoutExpired:
        check("Colab AI 超分（可选）", False, "colab usage 超时（网络或代理问题）")
else:
    check("Colab AI 超分（可选）", False, "没装（deliver --sr 才需要）：uv tool install google-colab-cli")


def dwidth(s: str) -> int:
    import unicodedata
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in s)


width = max(dwidth(n) for n, _, _ in results) + 2
bad = 0
for name, ok, detail in results:
    optional = "可选" in name
    mark = "✓" if ok else ("·" if optional else "✗")
    bad += 0 if ok or optional else 1
    print(f"{mark} {name}{' ' * (width - dwidth(name))}{detail}")
print()
print("环境齐全，可以开工。" if bad == 0 else f"还缺 {bad} 项，补上再开工（Key 要用户自己填，不要发到对话里）。")
sys.exit(1 if bad else 0)
