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
import re
import shutil
import subprocess
import sys
from contextlib import contextmanager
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
    """保留首次输出的文件名；续版按同目录同后缀的最高版本递增，不回填旧版本。"""
    p = Path(path)
    stem = re.fullmatch(r"(.+)_v([0-9]+)", p.stem)
    exists = p.exists() or p.is_symlink()
    if not exists and (not stem or not p.parent.is_dir()):
        return p
    base = stem[1] if stem else p.stem
    pattern = re.compile(re.escape(base) + r"_v([0-9]+)" + re.escape(p.suffix))
    highest = max((int(m[1]) for f in p.parent.iterdir() if (m := pattern.fullmatch(f.name))), default=0)
    if not exists and int(stem[2]) > highest:
        return p
    n = max(1, highest, int(stem[2]) if stem and exists else 0) + 1
    cand = p.with_name(f"{base}_v{n}{p.suffix}")
    while cand.exists() or cand.is_symlink():
        n += 1
        cand = p.with_name(f"{base}_v{n}{p.suffix}")
    return cand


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


@contextmanager
def account_io_lock(folder: Path, *, exclusive: bool):
    """只在读写账本或影片配置时锁目录。与长时间持有的预算锁分开，查账无需等待生成完成。"""
    import fcntl
    fd = os.open(folder, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield
    finally:
        os.close(fd)


def load_film(film_dir: Path) -> dict:
    if not (film_dir / "film.json").exists():
        return {}
    with account_io_lock(film_dir, exclusive=False):
        return load_json(film_dir / "film.json", {})


def film_ratio(path: str | Path) -> str | None:
    folder = find_film_dir(path)
    return load_film(folder).get("ratio") if folder else None


def parse_ratio(s: str) -> float:
    if not isinstance(s, str) or not re.fullmatch(r"[1-9]\d*:[1-9]\d*", s):
        die(f"画幅须为两个正整数，例如 16:9 或 9:16，当前为 {s}", 2)
    w, h = map(int, s.split(":"))
    return w / h


def parse_size(s: str) -> tuple[int, int]:
    if not re.fullmatch(r"[1-9]\d*[xX][1-9]\d*", s):
        die(f"--size 须写成 宽x高，例如 1280x720，当前为 {s}", 2)
    w, h = map(int, s.lower().split("x"))
    return w, h


def frame_size(ratio: float, resolution: str) -> tuple[int, int]:
    """720p / 1080p 复用项目尺寸表，兼容 21:9 等画幅取整后的细微误差。"""
    sizes = seedance_config()["dimensions"]["2.0"][resolution]
    for name, size in sizes.items():
        if abs(ratio - parse_ratio(name)) < 0.01:
            return tuple(size)
    # 自定义画幅沿用同档横屏的长边，短边取偶数以便 H.264 编码。
    long_edge = sizes["16:9"][0]
    short_edge = max(2, 2 * round(long_edge * min(ratio, 1 / ratio) / 2))
    return (long_edge, short_edge) if ratio >= 1 else (short_edge, long_edge)


def gate_check(out: Path) -> None:
    """两个生图入口共用故事与画风门禁。"""
    out = out.resolve()
    film_dir = find_film_dir(out.parent)
    if film_dir is None:
        # 不在任何片子目录里（比如试画），不设关卡
        return
    gates = load_film(film_dir).get("gates", {})
    if not gates.get("story"):
        die("规矩 1：用户确认故事前不画任何图。先让用户确认，再运行 film.py confirm <片名> story --quote …", 2)
    if "04_shots" in (p.casefold() for p in out.parts) and not gates.get("style"):
        die("规矩 2：用户确认画风前不画正式镜头。先让用户确认画风，再运行 film.py confirm <片名> style --quote …", 2)


def character_owner(path: str | Path) -> Path | None:
    """返回项目级角色目录 characters/<角色名>/（排除片内 03_style/characters/）。"""
    p_in = Path(path)
    for p in (p_in.absolute(), p_in.resolve()):
        for folder in (p, *p.parents):
            if folder.parent.name.casefold() == "characters" and find_film_dir(folder) is None:
                return folder.resolve()
    return None


def photo_owners(path: str | Path) -> list[Path]:
    """返回路径（同时检查原路径与符号链接目标，含 ref/ 目录自身）涉及的所有项目级角色目录。"""
    p_in = Path(path)
    owners: list[Path] = []
    for p in (p_in.absolute(), p_in.resolve()):
        for folder in (p, *p.parents):
            if (folder.name.casefold() == "ref"
                    and folder.parent.parent.name.casefold() == "characters"
                    and find_film_dir(folder.parent) is None):
                owner = folder.parent.resolve()
                if owner not in owners:
                    owners.append(owner)
    return owners


def photo_owner(path: str | Path) -> Path | None:
    """返回角色参考照所属目录；若存在跨角色符号链接，返回真实目标所属角色目录。"""
    owners = photo_owners(path)
    return owners[-1] if owners else None


# ---------- 账本与审核记录 ----------

@contextmanager
def budget_lock(folder: Path, *, exclusive: bool):
    """影片的生图与视频共用同一把锁。独立角色库用本角色的账本作锁。"""
    import fcntl
    config = folder / "film.json"
    with (config.open("rb") if config.exists() else ledger_path(folder).open("ab")) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield


def check_approval(quote: str) -> None:
    approval = (quote or "").strip()
    if (not approval or approval in {"用户原话", "用户确认原话", "本笔批准原话", "用户对本次报价的同意原话"}
            or re.match(r"^(?:代理|agent|AI\s*代理)(?:\s|[:：]|$)", approval, re.I)):
        die("--approved-by 必须写用户同意本笔报价的原话，不能用代理的判断代替", 2)


def ledger_path(film_dir: Path) -> Path:
    return film_dir / "ledger.jsonl"


def ledger_append(film_dir: Path, entry: dict) -> None:
    line = json.dumps({"time": now(), **entry}, ensure_ascii=False) + "\n"
    with account_io_lock(film_dir, exclusive=True):
        with ledger_path(film_dir).open("a", encoding="utf-8") as f:
            f.write(line)


def ledger_read(film_dir: Path) -> list[dict]:
    p = ledger_path(film_dir)
    if not p.exists():
        return []
    with account_io_lock(film_dir, exclusive=False):
        raw = p.read_text(encoding="utf-8")
    return [json.loads(line) for line in raw.splitlines() if line.strip()]


PENDING = {"submitted", "queued", "running", "in_progress", "unknown"}


def ledger_tasks(film_dir: Path) -> dict[str, dict]:
    return merge_tasks(ledger_read(film_dir))


def merge_tasks(events: list[dict]) -> dict[str, dict]:
    """按任务合并追加记录。真实 ID 在同一条记录中接替预占，避免中断时漏算或重复计费。"""
    tasks: dict[str, dict] = {}
    for e in events:
        tid = e.get("task_id")
        if not tid:
            continue
        reserved = e.get("reservation_id")
        if reserved and reserved in tasks and tasks[reserved].get("status") == "unknown":
            tasks[reserved].update(status="linked", linked_to=tid)
        tasks.setdefault(tid, {}).update(e)
    return tasks


def spent_yuan(film_dir: Path) -> tuple[float, float]:
    """返回 (已确认花费, 已提交但还没出结果的预估花费)。"""
    return task_totals(ledger_tasks(film_dir))


def task_totals(tasks: dict[str, dict]) -> tuple[float, float]:
    """从同一份任务明细计算汇总，避免并发结算时两次读账得到不同状态。"""
    confirmed = pending = 0.0
    for t in tasks.values():
        st = t.get("status")
        if st == "succeeded" or t.get("billed"):
            raw = t.get("cost_yuan")
            if raw is None:
                raw = t.get("estimate_yuan", 0)
            confirmed += float(raw or 0)
        elif st in PENDING:
            pending += float(t.get("estimate_yuan", 0) or 0)
        # 明确无产生费用的 failed / cancelled / expired 不计费
    return round(confirmed, 2), round(pending, 2)


def log_decision(film_dir: Path, text: str) -> None:
    """追加一条到 审核记录.md（所有决定和花费都记在这里，用户回来可以推翻）。"""
    p = film_dir / "审核记录.md"
    with open(p, "a", encoding="utf-8") as f:
        f.write(f"- {now()}　{text}\n")


# ---------- 外部命令 ----------

def gemini_bin() -> str:
    for cand in omni_config().get("cli_candidates", ["gemini-api", "~/.local/bin/gemini-api"]):
        if "/" in cand or cand.startswith("~"):
            p = Path(cand).expanduser()
            if p.exists():
                return str(p)
        else:
            found = shutil.which(cand)
            if found:
                return found
    die("找不到 gemini-api 命令：请先安装官方 Gemini API CLI 并运行 gemini-api auth login", 2)


def gemini_arrears(text: str) -> bool:
    low = (text or "").lower()
    return any(m.lower() in low for m in omni_config().get("arrears_markers", []))


def gemini_rate_limit(text: str) -> bool:
    low = (text or "").lower()
    return any(m.lower() in low for m in omni_config().get("rate_limit_markers", []))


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


def display_width(s: str) -> int:
    import unicodedata
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in s)


def pad(s: str, width: int) -> str:
    """按终端显示宽度补空格（中文算两格）。"""
    return s + " " * max(width - display_width(s), 1)


_FONT_CANDIDATES = [
    Path.home() / "Library/Fonts/msyh.ttc",
    Path("/System/Library/Fonts/Hiragino Sans GB.ttc"),
    Path("/System/Library/Fonts/STHeiti Medium.ttc"),
    Path("/System/Library/Fonts/PingFang.ttc"),
]


def cjk_font_paths():
    """自检和渲染使用同一份候选列表，环境自检本身无需安装 Pillow。"""
    return (p for p in _FONT_CANDIDATES if p.is_file())


def cjk_font(size: int):
    """能显示中文的字体（Pillow ImageFont）。"""
    from PIL import ImageFont
    for p in cjk_font_paths():
        try:
            return ImageFont.truetype(str(p), size)
        except OSError:
            continue
    return ImageFont.load_default(size=size)
