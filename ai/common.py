"""配置、交易日历、时间与文件写入。"""
import bisect
import datetime as dt
import json
import os
import re
import tempfile
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
ET = ZoneInfo("America/New_York")
DEFAULT_MODEL = "claude-sonnet-5-6"
DEFAULT_TRANSLATE_MODEL = "gemini-3.5-flash-lite"
DEFAULT_FALLBACK_MODEL = "gemini-3.8-flash"
DATE_RX = re.compile(r"\d{4}-\d{2}-\d{2}")


class Stop(Exception):
    """结束本次运行：code 为退出码（0 正常跳过；1 放弃；2 配置或密钥问题）。"""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def log(message):
    print(f"ai: {message}", flush=True)


def now_et():
    return dt.datetime.now(ET)


def load_config(path):
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        raise Stop(0, "配置不存在，不调用接口")
    except OSError as e:
        raise Stop(2, f"配置不可读（{type(e).__name__}）")
    try:
        cfg = json.loads(raw)
        if cfg.get("enabled") is not True:
            raise Stop(0, "未启用（enabled 不为 true），不调用接口")
        out = {k: os.path.expanduser(cfg[k]) for k in ("source_dir", "payload_file", "data_dir", "key_file")}
        out["model"] = cfg.get("model") or DEFAULT_MODEL
        if not all(isinstance(v, str) and v for v in out.values()):
            raise ValueError
        out["translate"] = cfg.get("translate")
    except Stop:
        raise
    except (ValueError, KeyError, TypeError, AttributeError):
        raise Stop(2, "配置内容无效")
    return out


class Calendar:
    """仓库冻结日历（fwd/nyse_sessions.json）减去有效休市登记，只读。"""

    def __init__(self, sessions):
        self.days = list(sessions)
        self.set = set(self.days)

    @classmethod
    def load(cls):
        days = json.loads((ROOT / "fwd" / "nyse_sessions.json").read_text(encoding="utf-8"))["sessions"]
        closures = json.loads((ROOT / "fwd" / "closures.json").read_text(encoding="utf-8"))
        if closures:  # 有登记时按记录器同一口径核验（时间戳证据），只剔除有效项
            from types import SimpleNamespace
            from fwd import closures as CL
            from fwd.config import load_params
            from fwd.daily import load_trust
            from fwd.evaluate import load_compromised
            params = load_params()
            roots, inter = load_trust(SimpleNamespace(params=params))
            shut, _ = CL.local_valid(params, roots, inter, compromised=load_compromised(params)[0])
            days = [d for d in days if d not in shut]
        return cls(days)

    def shift(self, d, n=1):
        """d（交易日）之后第 n 个交易日；n 为负时向前。"""
        i = bisect.bisect_left(self.days, d)
        if i >= len(self.days) or self.days[i] != d or not 0 <= i + n < len(self.days):
            raise Stop(1, f"{d} 超出交易日历范围或不是交易日")
        return self.days[i + n]

    def prev(self, d):
        return self.shift(d, -1)

    def between(self, start, end):
        return self.days[bisect.bisect_left(self.days, start):bisect.bisect_right(self.days, end)]


def next_week_friday(d):
    day = dt.date.fromisoformat(d)
    return str(day + dt.timedelta(days=11 - day.weekday()))


def atomic_write(path, data: bytes, exclusive=False):
    """临时文件 + 原子替换；exclusive 时目标已存在则抛 FileExistsError。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o640)
        if exclusive:
            os.link(tmp, path)
        else:
            os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def dumps(obj) -> bytes:
    return (json.dumps(obj, ensure_ascii=False, indent=1, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")


def read_days(data_dir, before):
    """早于 before 的成功结果（旧到新）；损坏的文件跳过。"""
    out = []
    directory = Path(data_dir) / "days"
    for p in sorted(directory.glob("*.json")) if directory.is_dir() else []:
        if not DATE_RX.fullmatch(p.stem) or p.stem >= before:
            continue
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            if d["date"] == p.stem:
                out.append(d)
        except (OSError, ValueError, KeyError, TypeError):
            log(f"忽略损坏的结果文件 {p.name}")
    return out
