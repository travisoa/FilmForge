"""各脚本共用的小工具：路径、版本化保存、片子配置、花费账本、审核记录。

约定：
- 新版本存新文件，不覆盖、不删除旧文件（versioned()）。
- 每部片子一个目录 films/<片名>/，里面有 film.json、ledger.jsonl、审核记录.md。
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FILMS = Path(os.environ["VC_FILMS_DIR"]).resolve() if os.environ.get("VC_FILMS_DIR") else ROOT / "films"  # 测试时可改
CONFIG = ROOT / "config"


def die(msg: str, code: int = 1) -> None:
    sys.stdout.flush()
    print(f"✗ {msg}", file=sys.stderr)
    sys.exit(code)


def now() -> str:
    return _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def versioned(path: str | Path) -> Path:
    """path 不存在就原样返回；存在就返回 name_v2.ext、name_v3.ext……中第一个空位。"""
    p = Path(path)
    if not p.exists():
        return p
    stem, suffix = p.stem, p.suffix
    base = stem
    # 已经带 _vN 的，从 N+1 往后找
    if "_v" in stem:
        head, _, tail = stem.rpartition("_v")
        if tail.isdigit():
            base = head
    n = 2
    while True:
        cand = p.with_name(f"{base}_v{n}{suffix}")
        if not cand.exists():
            return cand
        n += 1


def sha256(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load_json(path: str | Path, default=None):
    p = Path(path)
    if not p.exists():
        return default
    return json.loads(p.read_text(encoding="utf-8"))


def save_json(path: str | Path, data) -> None:
    Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def seedance_config() -> dict:
    return load_json(CONFIG / "seedance.json")


def omni_config() -> dict:
    return load_json(CONFIG / "omni.json", {})


def video_models() -> list[str]:
    """所有已配置的视频生成模型别名（Seedance + Gemini Omni）。"""
    out = list((seedance_config() or {}).get("models", {}))
    for k in (omni_config() or {}).get("models", {}):
        if k not in out:
            out.append(k)
    return out


# ---------- 片子目录 ----------

def find_film_dir(start: str | Path) -> Path | None:
    """从 start 往上找含 film.json 的目录。"""
    p = Path(start).resolve()
    if p.is_file():
        p = p.parent
    for cand in [p, *p.parents]:
        if (cand / "film.json").exists():
            return cand
        if cand == ROOT:
            break
    return None


def resolve_film(name_or_path: str) -> Path:
    p = Path(name_or_path)
    if (p / "film.json").exists():
        return p.resolve()
    q = FILMS / name_or_path
    if (q / "film.json").exists():
        return q
    die(f"找不到片子：{name_or_path}（应为 films/ 下的片名或含 film.json 的目录）")


def load_film(film_dir: Path) -> dict:
    return load_json(film_dir / "film.json", {})


# ---------- 账本与审核记录 ----------

def ledger_path(film_dir: Path) -> Path:
    return film_dir / "ledger.jsonl"


def ledger_append(film_dir: Path, entry: dict) -> None:
    entry = {"time": now(), **entry}
    with open(ledger_path(film_dir), "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def ledger_read(film_dir: Path) -> list[dict]:
    p = ledger_path(film_dir)
    if not p.exists():
        return []
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            out.append(json.loads(line))
    return out


def spent_yuan(film_dir: Path) -> tuple[float, float]:
    """返回 (已确认花费, 已提交但还没出结果的预估花费)。"""
    tasks: dict[str, dict] = {}
    for e in ledger_read(film_dir):
        tid = e.get("task_id")
        if not tid:
            continue
        tasks.setdefault(tid, {}).update(e)
    confirmed = pending = 0.0
    for t in tasks.values():
        st = t.get("status")
        if st == "succeeded" or t.get("billed"):
            raw = t.get("cost_yuan")
            if raw is None:
                raw = t.get("estimate_yuan", 0)
            confirmed += float(raw or 0)
        elif st in ("submitted", "queued", "running", "in_progress", "unknown"):
            pending += float(t.get("estimate_yuan", 0) or 0)
        # 明确无产生费用的 failed / cancelled / expired 不计费
    return round(confirmed, 2), round(pending, 2)


def log_decision(film_dir: Path, text: str) -> None:
    """追加一条到 审核记录.md（所有决定和花费都记在这里，用户回来可以推翻）。"""
    p = film_dir / "审核记录.md"
    with open(p, "a", encoding="utf-8") as f:
        f.write(f"- {now()}　{text}\n")


# ---------- 外部命令 ----------

def need(cmd: str) -> str:
    path = shutil.which(cmd)
    if not path:
        die(f"缺少命令 {cmd}，先运行 scripts/check_env.py 看怎么装")
    return path


def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, check=True, **kw)


def rel(p: str | Path) -> str:
    """尽量显示成相对项目根目录的路径。"""
    try:
        return str(Path(p).resolve().relative_to(ROOT))
    except ValueError:
        return str(p)


def env_flag(name: str) -> bool:
    return os.environ.get(name, "").lower() in ("1", "true", "yes")


def pad(s: str, width: int) -> str:
    """按终端显示宽度补空格（中文算两格）。"""
    import unicodedata
    w = sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in s)
    return s + " " * max(width - w, 1)


_FONT_CANDIDATES = [
    Path.home() / "Library/Fonts/msyh.ttc",
    Path("/System/Library/Fonts/Hiragino Sans GB.ttc"),
    Path("/System/Library/Fonts/STHeiti Medium.ttc"),
    Path("/System/Library/Fonts/PingFang.ttc"),
]


def cjk_font(size: int):
    """能显示中文的字体（Pillow ImageFont）。"""
    from PIL import ImageFont
    for p in _FONT_CANDIDATES:
        if p.exists():
            try:
                return ImageFont.truetype(str(p), size)
            except OSError:
                continue
    return ImageFont.load_default(size=size)
