#!/usr/bin/env python3
"""记录器公开克隆发布安全外层守卫（审计第一批 M02）。

只使用 Python 标准库，以基础解释器 `-I -X utf8` 运行，不导入 `fwd`。
提供五个子命令：
  precheck       日常运行记录器前预检；通过则落盘 RUNNING.json，失败则保全证据并写 NO_PUSH.json
  postcheck      日常运行记录器后复检；通过则先写背书再归档 RUNNING.json，失败则写 NO_PUSH.json
  release        人工解除（固定 4 步：两道核验 → 原子写解除记录 → 删 RUNNING.json → 移走 NO_PUSH.json）
  rollback-check 回退前完整只读预检（严格不写任何文件）
  status         只读诊断入口
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import errno
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
from typing import Any
from zoneinfo import ZoneInfo

# ---------------------------------------------------------------- 常量

EXIT_OK = 0
EXIT_GUARD_FAIL = 76

DEFAULT_STATE_DIR = "/srv/mw/state/rec_site_guard"
DEFAULT_GIT_TIMEOUT = 30.0
DEFAULT_EVIDENCE_SINGLE_LIMIT = 64 * 1024 * 1024   # 64 MiB
DEFAULT_EVIDENCE_TOTAL_LIMIT = 512 * 1024 * 1024   # 512 MiB
COPY_CHUNK_SIZE = 64 * 1024

ET_TZ = ZoneInfo("America/New_York")
UTC_TZ = dt.timezone.utc

# 正式解除记录文件名格式写死（R5-N01）
RELEASE_ID_RE = re.compile(r"^R-\d{8}T\d{6}Z-[0-9a-f]{8}$")
RELEASE_FILENAME_RE = re.compile(r"^R-\d{8}T\d{6}Z-[0-9a-f]{8}\.json$")
HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
DATE_STR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# 来源 kind 到文件扩展名的映射（与 fwd/sources.py:173 EXT 一致，独立定义不导入 fwd）
SOURCE_KIND_EXT = {
    "yahoo_chart": "json",
    "cboe_csv": "csv",
    "fred_csv": "csv",
}

# 公开仓库允许的文件模式（公开仓库现存 486 个文件全部为 100644，无 100755）
ALLOWED_FILE_MODES = frozenset({"100644"})

# 公开仓库根目录现存跟踪文件（逐个列名，无根目录点文件）
ROOT_TRACKED_FILES = frozenset({"README.md"})

# fwd/trust/ 当前跟踪文件（相对于 {ad}/trust/，逐个列名）
TRUST_REL_FILES = frozenset({
    "globalsign/intermediates/GlobalSign_Offline_R45_Timestamping_CA_2025.pem",
    "globalsign/intermediates/GlobalSign_Timestamping_Root_R45_cross_R6.pem",
    "globalsign/roots/GlobalSign_Root_CA_R6.pem",
    "sslcom/intermediates/SSLcom_Timestamping_Issuing_RSA_CA_R1.pem",
    "sslcom/roots/SSLcom_Root_CA_RSA.pem",
})

# market-risk 备份文件（相对于 {ad}/market_risk/，逐个列名，源自 fwd/config.py:default_env）
MARKET_RISK_REL_FILES = frozenset({
    "market_risk_v2_0_AB_forward.csv",
    "market_risk_v2_0_AB_forward.meta.json",
    "prices_forward.csv",
})

# 历史已存在路径清单（R3-N07）：仅用于存量仓库对照，绝不放宽未推提交中的 A/M 检查
# 键为相对于 attest_dir 的路径，值为历史来源说明
HISTORICAL_EXISTING_PATHS = {
    "snapshots/bootstrap/vix_first.csv": (
        "公开仓库提交 4e2705ac（2026-11-02）首次提交；对应主仓库 0bf04347 "
        "将 VIX 由 cboe_csv 切换为 yahoo_chart 之前按 cboe_csv 写入的初始化快照（见 fwd/store.py:111）"
    ),
}

# 否决规则后缀（优先于白名单）
DENIED_SUFFIXES = (".tmp", ".part", ".swp", ".lock", ".env", ".bak", ".orig", ".pyc")

# 传输与身份验证禁止设置的环境变量（与 fwd/__main__.py:376 一致）
FORBIDDEN_TRANSPORT_ENV_VARS = (
    "GIT_SSL_NO_VERIFY",
    "GIT_SSL_CAINFO",
    "GIT_SSL_CAPATH",
    "HTTPS_PROXY",
    "https_proxy",
    "ALL_PROXY",
    "all_proxy",
)

# 证据保全：敏感文件名/路径判定规则（保守拦截，绝不复制内容或生成含其内容的差异）
SENSITIVE_EXACT_NAMES = frozenset({
    ".env",
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".git-credentials",
    ".htpasswd",
    "authorized_keys",
    "known_hosts",
})
SENSITIVE_SUBSTRINGS = (
    "key",
    "token",
    "secret",
    "credential",
    "password",
    "passwd",
    "private",
)
SENSITIVE_EXTENSIONS = (
    ".pem",
    ".p12",
    ".pfx",
    ".p8",
    ".jks",
    ".keystore",
    ".key",
    ".env",
)


# ---------------------------------------------------------------- 时间与工具函数

def _now_utc_et() -> tuple[str, str]:
    now_u = dt.datetime.now(UTC_TZ)
    now_e = now_u.astimezone(ET_TZ)
    return (
        now_u.strftime("%Y-%m-%dT%H:%M:%SZ"),
        now_e.isoformat(timespec="seconds"),
    )


def _stamp_compact_utc() -> str:
    return dt.datetime.now(UTC_TZ).strftime("%Y%m%dT%H%M%SZ")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(COPY_CHUNK_SIZE)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _canon_json_bytes(obj: Any) -> bytes:
    return (json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def _pretty_json_bytes(obj: Any) -> bytes:
    return (json.dumps(obj, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")


def _is_valid_iso_date(s: str) -> bool:
    if not DATE_STR_RE.match(s):
        return False
    try:
        dt.date.fromisoformat(s)
        return True
    except ValueError:
        return False


def _is_hex40(s: Any) -> bool:
    return isinstance(s, str) and bool(HEX40_RE.match(s))


def _norm_repo_url(url: str) -> str:
    u = url.strip()
    while u.endswith("/"):
        u = u[:-1]
    if u.endswith(".git"):
        u = u[:-4]
    return u


def _fsync_dir(dir_path: str) -> None:
    fd = os.open(dir_path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _ensure_private_dir(dir_path: str) -> None:
    if os.path.lexists(dir_path):
        st = os.lstat(dir_path)
        if not stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode):
            raise RuntimeError(f"路径不是普通目录：{dir_path}")
        if stat.S_IMODE(st.st_mode) != 0o700:
            raise PermissionError(f"目录权限非 0700（{oct(stat.S_IMODE(st.st_mode))}），拒绝自动修改：{dir_path}")
        return
    os.mkdir(dir_path, 0o700)
    os.chmod(dir_path, 0o700)
    _fsync_dir(os.path.dirname(os.path.abspath(dir_path)))


def _write_tmp_file(tmp_dir: str, prefix: str, data: bytes) -> str:
    """在 <state_dir>/tmp/ 下创建 0600 临时文件，写入并 fsync 后返回路径。"""
    _ensure_private_dir(tmp_dir)
    for _ in range(16):
        name = f"{prefix}.{_stamp_compact_utc()}.{secrets.token_hex(6)}.tmp"
        tmp_path = os.path.join(tmp_dir, name)
        try:
            fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            continue
        try:
            os.fchmod(fd, 0o600)
            view = memoryview(data)
            written = 0
            while written < len(view):
                written += os.write(fd, view[written:])
            os.fsync(fd)
        except BaseException:
            os.close(fd)
            raise
        os.close(fd)
        return tmp_path
    raise RuntimeError("无法在 tmp/ 中分配唯一临时文件名")


def _atomic_write_replace(state_dir: str, dst_path: str, data: bytes, prefix: str = "state") -> None:
    """临时文件（在 <state_dir>/tmp/）→ fsync → replace → 目录 fsync，文件权限 0600。"""
    tmp_dir = os.path.join(state_dir, "tmp")
    tmp_path = _write_tmp_file(tmp_dir, prefix, data)
    os.replace(tmp_path, dst_path)
    _fsync_dir(os.path.dirname(os.path.abspath(dst_path)))


def _atomic_write_no_overwrite(state_dir: str, dst_path: str, data: bytes, prefix: str = "release") -> None:
    """不覆盖落位：临时文件（在 <state_dir>/tmp/）→ fsync → link → unlink 临时文件 → 目录 fsync。

    若 dst_path 已存在，os.link 抛 FileExistsError，绝不覆盖既有文件。
    """
    tmp_dir = os.path.join(state_dir, "tmp")
    tmp_path = _write_tmp_file(tmp_dir, prefix, data)
    dst_dir = os.path.dirname(os.path.abspath(dst_path))
    _ensure_private_dir(dst_dir)
    try:
        os.link(tmp_path, dst_path)
    except BaseException:
        # 落位前失败（含同号已存在），不覆盖目标
        raise
    try:
        os.unlink(tmp_path)
    except OSError:
        # 正式文件已落位，临时文件清理失败不破坏正式记录
        pass
    _fsync_dir(dst_dir)


# ---------------------------------------------------------------- Git 调用封装

class GitError(RuntimeError):
    """Git 执行异常、超时或返回码不符合口径。"""


def _git_env() -> dict[str, str]:
    """继承当前进程环境，只额外设置 GIT_TERMINAL_PROMPT=0 与 GIT_NO_REPLACE_OBJECTS=1。
    严禁设置 GIT_CONFIG_NOSYSTEM、GIT_CONFIG_GLOBAL、GIT_CONFIG_COUNT 等改变配置来源的变量。
    """
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    return env


def _git_identity(timeout: float) -> tuple[str | None, str | None]:
    git_path = shutil.which("git")
    real_git = os.path.realpath(git_path) if git_path else None
    version = None
    if git_path:
        try:
            r = subprocess.run(
                [git_path, "--version"],
                capture_output=True,
                text=True,
                timeout=timeout,
                env=_git_env(),
            )
            if r.returncode == 0:
                version = r.stdout.strip()
        except Exception:
            version = None
    return real_git, version


def _run_git(
    site_dir: str,
    args: list[str],
    *,
    timeout: float = DEFAULT_GIT_TIMEOUT,
    allow_rc1: bool = False,
    text: bool = True,
) -> subprocess.CompletedProcess:
    """运行 git 命令。只有配置查询（allow_rc1=True）允许返回 1；其余非 0 或超时均抛 GitError。"""
    cmd = ["git", "--no-optional-locks", "-C", site_dir, *args]
    try:
        r = subprocess.run(
            cmd,
            capture_output=True,
            text=text,
            timeout=timeout,
            env=_git_env(),
        )
    except subprocess.TimeoutExpired as exc:
        raise GitError(f"git 命令超时（>{timeout}s）：{' '.join(args)}") from exc
    except OSError as exc:
        raise GitError(f"无法执行 git（{' '.join(args)}）：{exc}") from exc

    allowed = (0, 1) if allow_rc1 else (0,)
    if r.returncode not in allowed:
        err_msg = r.stderr.strip() if text else r.stderr.decode("utf-8", errors="replace").strip()
        raise GitError(f"git 失败（rc={r.returncode}，{' '.join(args)}）：{err_msg[:300]}")
    return r


# ---------------------------------------------------------------- 配置读取

def _load_configs(local_path: str, params_path: str) -> tuple[dict[str, Any], list[str]]:
    """只读读取 fwd/local.json 与 fwd/fwd_params.json，返回配置字典与错误列表。"""
    errors: list[str] = []
    cfg: dict[str, Any] = {}

    if not os.path.isfile(local_path):
        errors.append(f"本机配置文件不存在：{local_path}")
    else:
        try:
            with open(local_path, encoding="utf-8") as f:
                local = json.load(f)
            if not isinstance(local, dict):
                errors.append("local.json 根对象必须是 JSON 对象")
            else:
                site_dir = local.get("site_dir")
                if not isinstance(site_dir, str) or not site_dir.strip():
                    errors.append("local.json 缺少有效的 site_dir")
                else:
                    cfg["site_dir"] = site_dir
        except Exception as exc:
            errors.append(f"读取 local.json 失败：{type(exc).__name__}: {exc}")

    if not os.path.isfile(params_path):
        errors.append(f"参数配置文件不存在：{params_path}")
    else:
        try:
            with open(params_path, encoding="utf-8") as f:
                params = json.load(f)
            if not isinstance(params, dict):
                errors.append("fwd_params.json 根对象必须是 JSON 对象")
            else:
                sr = params.get("site_repo")
                if not isinstance(sr, dict):
                    errors.append("fwd_params.json 缺少 site_repo 对象")
                else:
                    for key in ("url", "branch", "attest_dir"):
                        val = sr.get(key)
                        if not isinstance(val, str) or not val.strip():
                            errors.append(f"fwd_params.json site_repo 缺少有效的 {key}")
                        else:
                            cfg[f"site_{key}"] = val.strip()
                # 来源表
                sources = params.get("sources")
                if not isinstance(sources, dict) or not sources:
                    errors.append("fwd_params.json 缺少有效的 sources 表")
                else:
                    src_exts: dict[str, str] = {}
                    for name, spec in sources.items():
                        if not isinstance(name, str) or not name or not isinstance(spec, dict):
                            errors.append(f"fwd_params.json sources.{name!r} 结构无效")
                            continue
                        kind = spec.get("kind")
                        if kind not in SOURCE_KIND_EXT:
                            errors.append(f"fwd_params.json sources.{name}.kind 未知：{kind!r}")
                            continue
                        src_exts[name] = SOURCE_KIND_EXT[kind]
                    cfg["source_exts"] = src_exts
                # TSA 列表
                tsa_list = params.get("tsa")
                if not isinstance(tsa_list, list) or not tsa_list:
                    errors.append("fwd_params.json 缺少有效的 tsa 列表")
                else:
                    tsa_names: list[str] = []
                    for item in tsa_list:
                        if not isinstance(item, dict) or not isinstance(item.get("name"), str) or not item["name"]:
                            errors.append("fwd_params.json tsa 条目缺少有效 name")
                            continue
                        tsa_names.append(item["name"])
                    cfg["tsa_names"] = tsa_names
        except Exception as exc:
            errors.append(f"读取 fwd_params.json 失败：{type(exc).__name__}: {exc}")

    return cfg, errors


# ---------------------------------------------------------------- 路径白名单（二-4）

class PathWhitelist:
    """现行生产路径白名单与历史已存在路径清单（分开核对）。"""

    def __init__(self, attest_dir: str, source_exts: dict[str, str], tsa_names: list[str]):
        self.attest_dir = attest_dir.strip("/")
        self.source_exts = dict(source_exts)
        self.tsa_names = sorted(set(tsa_names))
        ad = re.escape(self.attest_dir)
        tsa_alt = "|".join(re.escape(t) for t in self.tsa_names)

        # 精确匹配集合（现行允许）
        exact: set[str] = set(ROOT_TRACKED_FILES)
        exact.update({
            f"{self.attest_dir}/rwarn_forward_payloads.jsonl",
            f"{self.attest_dir}/rwarn_forward_receipts.csv",
            f"{self.attest_dir}/day_list.csv",
            f"{self.attest_dir}/snapshots/index.jsonl",
            f"{self.attest_dir}/calendar/closures.json",
        })
        for rel in TRUST_REL_FILES:
            exact.add(f"{self.attest_dir}/trust/{rel}")
        for rel in MARKET_RISK_REL_FILES:
            exact.add(f"{self.attest_dir}/market_risk/{rel}")
        for name, ext in self.source_exts.items():
            exact.add(f"{self.attest_dir}/snapshots/bootstrap/{name}_first.{ext}")
        self.exact_paths = frozenset(exact)

        # 历史已存在路径（仅作存量核对，不用于新提交放行）
        self.historical_paths = frozenset(
            f"{self.attest_dir}/{rel}" for rel in HISTORICAL_EXISTING_PATHS
        )

        # 日期类正则（捕获组 1 为 YYYY-MM-DD）
        self.re_attest = re.compile(rf"^{ad}/attest/([0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}})\.attest\.json$")
        tsa_file_pat = (
            rf"(?:{tsa_alt})_[1-9][0-9]*"
            rf"(?:\.tsq|\.tsr|_resp_certs\.pem|_crl(?:0|[1-9][0-9]*)\.crl|_chain_used\.pem|\.verify\.json)"
        )
        self.re_tsa = re.compile(rf"^{ad}/tsa/([0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}})/{tsa_file_pat}$")
        self.re_cal_evid = re.compile(rf"^{ad}/calendar/evidence/([0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}})/{tsa_file_pat}$")
        self.re_clock = re.compile(
            rf"^{ad}/clock/([0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}})/(?:start|freeze)_(?:{tsa_alt})_[1-9][0-9]*\.(?:tsq|tsr)$"
        )
        src_alts = "|".join(
            f"{re.escape(name)}_[0-9a-f]{{12}}\\.{re.escape(ext)}"
            for name, ext in sorted(self.source_exts.items())
        )
        self.re_daily_snap = re.compile(rf"^{ad}/snapshots/([0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}})/(?:{src_alts})$")

    def deny_reason(self, path: str) -> str | None:
        """否决规则（优先于白名单）。返回拒绝原因，None 表示未被否决。"""
        if not path or path.startswith("/") or "\\" in path:
            return f"路径格式非法：{path!r}"
        parts = path.split("/")
        for seg in parts:
            if not seg or seg in (".", ".."):
                return f"路径含非法段：{path!r}"
            if seg.startswith("."):
                # 根目录无点文件例外
                return f"路径含以点开头的段：{path!r}"
        if path.endswith("~"):
            return f"路径以 ~ 结尾：{path!r}"
        lower = path.lower()
        for suf in DENIED_SUFFIXES:
            if lower.endswith(suf):
                return f"路径命中否决后缀 {suf}：{path!r}"
        return None

    def match_current(self, path: str) -> tuple[bool, str]:
        """按现行生产允许规则核对（用于未推提交 A/M）。返回 (是否允许, 命中类别或拒绝原因)。"""
        denied = self.deny_reason(path)
        if denied is not None:
            return False, denied
        if path in self.exact_paths:
            return True, "exact"
        for label, regex in (
            ("attest", self.re_attest),
            ("tsa", self.re_tsa),
            ("clock", self.re_clock),
            ("daily_snapshot", self.re_daily_snap),
            ("calendar_evidence", self.re_cal_evid),
        ):
            m = regex.fullmatch(path)
            if m:
                if not _is_valid_iso_date(m.group(1)):
                    return False, f"路径中的日期无效：{path!r}"
                return True, label
        return False, f"路径不在现行白名单内：{path!r}"

    def match_existing_inventory(self, path: str) -> tuple[bool, str]:
        """按“现行规则 或 历史已存在路径清单”核对存量文件（不用于放行未推提交）。"""
        ok, label = self.match_current(path)
        if ok:
            return True, f"current:{label}"
        denied = self.deny_reason(path)
        if denied is not None:
            return False, denied
        if path in self.historical_paths:
            return True, "historical_existing"
        return False, f"存量路径既不匹配现行规则也不在历史清单内：{path!r}"


# ---------------------------------------------------------------- 状态目录与文件校验（二-1、二-2）

def _validate_init_json(path: str) -> tuple[dict[str, Any] | None, str | None]:
    if not os.path.lexists(path):
        return None, "INIT.json 不存在"
    try:
        st = os.lstat(path)
    except OSError as exc:
        return None, f"无法 stat INIT.json：{exc}"
    if not stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode):
        return None, "INIT.json 不是普通文件"
    try:
        with open(path, "rb") as f:
            raw = f.read()
        obj = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        return None, f"INIT.json 不可读或无法解析：{type(exc).__name__}: {exc}"
    if not isinstance(obj, dict):
        return None, "INIT.json 内容不是 JSON 对象"
    for key in ("created_at", "created_by", "deploy_commit"):
        val = obj.get(key)
        if not isinstance(val, str) or not val.strip():
            return None, f"INIT.json 缺少有效字段 {key}"
    return obj, None


def _validate_running_bytes(raw: bytes) -> tuple[dict[str, Any] | None, str | None]:
    try:
        obj = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        return None, f"RUNNING.json 无法解析：{type(exc).__name__}: {exc}"
    if not isinstance(obj, dict):
        return None, "RUNNING.json 不是 JSON 对象"
    if obj.get("schema") != "rec-guard-running/1":
        return None, f"RUNNING.json schema 无效：{obj.get('schema')!r}"
    for key in ("run_id", "started_at_utc", "started_at_et", "origin_ref"):
        if not isinstance(obj.get(key), str) or not obj[key].strip():
            return None, f"RUNNING.json 缺少有效字段 {key}"
    if not _is_hex40(obj.get("pre_head")):
        return None, "RUNNING.json pre_head 不是 40 位十六进制提交号"
    if not _is_hex40(obj.get("origin_sha")):
        return None, "RUNNING.json origin_sha 不是 40 位十六进制提交号"
    if not isinstance(obj.get("args_summary"), str):
        return None, "RUNNING.json 缺少 args_summary 字符串"
    return obj, None


def _validate_no_push_bytes(raw: bytes) -> tuple[dict[str, Any] | None, str | None]:
    try:
        obj = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        return None, f"NO_PUSH.json 无法解析：{type(exc).__name__}: {exc}"
    if not isinstance(obj, dict):
        return None, "NO_PUSH.json 不是 JSON 对象"
    if obj.get("schema") != "rec-guard-no-push/1":
        return None, f"NO_PUSH.json schema 无效：{obj.get('schema')!r}"
    for key in ("first_triggered_utc", "first_triggered_et"):
        if not isinstance(obj.get(key), str) or not obj[key].strip():
            return None, f"NO_PUSH.json 缺少有效字段 {key}"
    events = obj.get("events")
    if not isinstance(events, list) or not events:
        return None, "NO_PUSH.json events 必须为非空列表"
    for idx, ev in enumerate(events):
        if not isinstance(ev, dict):
            return None, f"NO_PUSH.json events[{idx}] 不是对象"
        for k in ("triggered_at_utc", "triggered_at_et", "stage"):
            if not isinstance(ev.get(k), str) or not ev[k].strip():
                return None, f"NO_PUSH.json events[{idx}] 缺少有效字段 {k}"
        if not isinstance(ev.get("reasons"), list):
            return None, f"NO_PUSH.json events[{idx}] reasons 不是列表"
    return obj, None


def _validate_endorsements_file(path: str) -> tuple[list[dict[str, Any]], set[str], str | None]:
    """读取并严格校验 endorsements.jsonl。任一行损坏即报错，绝不跳过。"""
    if not os.path.lexists(path):
        return [], set(), None
    try:
        st = os.lstat(path)
    except OSError as exc:
        return [], set(), f"无法 stat endorsements.jsonl：{exc}"
    if not stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode):
        return [], set(), "endorsements.jsonl 不是普通文件"
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except OSError as exc:
        return [], set(), f"无法读取 endorsements.jsonl：{exc}"
    if not raw:
        return [], set(), None
    if not raw.endswith(b"\n"):
        return [], set(), "endorsements.jsonl 末尾缺少换行符（疑似截断）"
    lines = raw.split(b"\n")[:-1]
    records: list[dict[str, Any]] = []
    endorsed: set[str] = set()
    for lineno, line in enumerate(lines, 1):
        if not line.strip():
            return [], set(), f"endorsements.jsonl 第 {lineno} 行为空行"
        try:
            obj = json.loads(line.decode("utf-8"))
        except Exception as exc:
            return [], set(), f"endorsements.jsonl 第 {lineno} 行无法解析：{type(exc).__name__}: {exc}"
        if not isinstance(obj, dict):
            return [], set(), f"endorsements.jsonl 第 {lineno} 行不是 JSON 对象"
        if obj.get("schema") != "rec-guard-endorsement/1" or obj.get("kind") != "run":
            return [], set(), f"endorsements.jsonl 第 {lineno} 行 schema/kind 无效"
        for k in ("run_id", "created_at_utc", "created_at_et"):
            if not isinstance(obj.get(k), str) or not obj[k].strip():
                return [], set(), f"endorsements.jsonl 第 {lineno} 行缺少 {k}"
        if not _is_hex40(obj.get("pre_head")) or not _is_hex40(obj.get("post_head")):
            return [], set(), f"endorsements.jsonl 第 {lineno} 行 pre_head/post_head 无效"
        commits = obj.get("endorsed_commits")
        if not isinstance(commits, list) or not all(_is_hex40(c) for c in commits):
            return [], set(), f"endorsements.jsonl 第 {lineno} 行 endorsed_commits 无效"
        pre_chk = obj.get("precheck")
        post_chk = obj.get("postcheck")
        if not (isinstance(pre_chk, dict) and pre_chk.get("passed") is True and isinstance(pre_chk.get("range"), str)):
            return [], set(), f"endorsements.jsonl 第 {lineno} 行 precheck 未明确通过"
        if not (
            isinstance(post_chk, dict)
            and post_chk.get("passed") is True
            and isinstance(post_chk.get("range"), str)
            and isinstance(post_chk.get("commits"), list)
            and post_chk.get("commits") == commits
        ):
            return [], set(), f"endorsements.jsonl 第 {lineno} 行 postcheck 未明确通过或范围不一致"
        records.append(obj)
        endorsed.update(commits)
    return records, endorsed, None


def _validate_release_record(filename: str, path: str) -> tuple[dict[str, Any] | None, str | None]:
    """按 R5-N01、R5-N02 严格校验单条 released/<release_id>.json。"""
    if not RELEASE_FILENAME_RE.match(filename):
        return None, f"released/ 出现不符合命名格式的文件：{filename!r}"
    try:
        st = os.lstat(path)
    except OSError as exc:
        return None, f"无法 stat {filename}：{exc}"
    if not stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode):
        return None, f"released/{filename} 不是普通文件"
    try:
        with open(path, "rb") as f:
            raw = f.read()
        obj = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        return None, f"released/{filename} 不可读或无法解析：{type(exc).__name__}: {exc}"
    if not isinstance(obj, dict):
        return None, f"released/{filename} 不是 JSON 对象"
    if obj.get("schema") != "rec-guard-release/1":
        return None, f"released/{filename} schema 无效：{obj.get('schema')!r}"

    # (a) 解除号与文件名一致
    expected_id = filename[:-5]  # 去掉 .json
    if obj.get("release_id") != expected_id:
        return None, f"released/{filename} 解除号与文件名不一致：{obj.get('release_id')!r} != {expected_id!r}"

    for k in ("operator", "released_at_utc", "released_at_et", "ref_path", "ref_sha256", "origin_ref"):
        if not isinstance(obj.get(k), str) or not obj[k].strip():
            return None, f"released/{filename} 缺少有效字段 {k}"
    if not _is_hex40(obj.get("head")) or not _is_hex40(obj.get("origin_sha")):
        return None, f"released/{filename} head/origin_sha 无效"

    # (b) 两道技术核验结果均明确为通过
    v1 = obj.get("verification_1")
    v2 = obj.get("verification_2")
    if not (isinstance(v1, dict) and v1.get("passed") is True):
        return None, f"released/{filename} 第一道核验未明确通过"
    if not (isinstance(v2, dict) and v2.get("passed") is True):
        return None, f"released/{filename} 第二道核验未明确通过"

    # (c) 批准清单、被背书提交列表、两道核验的提交范围逐个、同序一致
    reviewed = obj.get("reviewed_commits")
    endorsed = obj.get("endorsed_commits")
    v1_commits = v1.get("commits")
    v2_commits = v2.get("commits")
    for label, lst in (
        ("reviewed_commits", reviewed),
        ("endorsed_commits", endorsed),
        ("verification_1.commits", v1_commits),
        ("verification_2.commits", v2_commits),
    ):
        if not isinstance(lst, list) or not all(_is_hex40(c) for c in lst):
            return None, f"released/{filename} {label} 不是有效的提交号列表"
    if not (reviewed == endorsed == v1_commits == v2_commits):
        return None, f"released/{filename} 批准清单、被背书提交列表与两道核验提交范围不一致"

    # (d) 保存的原 NO_PUSH.json（及残留 RUNNING.json，如有）原始字节可解码且 SHA-256 一致
    orig_np = obj.get("original_no_push")
    if not isinstance(orig_np, dict):
        return None, f"released/{filename} 缺少 original_no_push"
    np_b64 = orig_np.get("raw_b64")
    np_sha = orig_np.get("sha256")
    if not isinstance(np_b64, str) or not isinstance(np_sha, str):
        return None, f"released/{filename} original_no_push 缺少 raw_b64/sha256"
    try:
        np_bytes = base64.b64decode(np_b64.encode("ascii"), validate=True)
    except Exception as exc:
        return None, f"released/{filename} original_no_push.raw_b64 解码失败：{exc}"
    if _sha256_bytes(np_bytes) != np_sha:
        return None, f"released/{filename} original_no_push SHA-256 不符"
    _, np_err = _validate_no_push_bytes(np_bytes)
    if np_err is not None:
        return None, f"released/{filename} 保存的原 NO_PUSH.json 无效：{np_err}"

    orig_run = obj.get("original_running")
    if orig_run is not None:
        if not isinstance(orig_run, dict):
            return None, f"released/{filename} original_running 结构无效"
        r_b64 = orig_run.get("raw_b64")
        r_sha = orig_run.get("sha256")
        if not isinstance(r_b64, str) or not isinstance(r_sha, str):
            return None, f"released/{filename} original_running 缺少 raw_b64/sha256"
        try:
            r_bytes = base64.b64decode(r_b64.encode("ascii"), validate=True)
        except Exception as exc:
            return None, f"released/{filename} original_running.raw_b64 解码失败：{exc}"
        if _sha256_bytes(r_bytes) != r_sha:
            return None, f"released/{filename} original_running SHA-256 不符"
        _, r_err = _validate_running_bytes(r_bytes)
        if r_err is not None:
            return None, f"released/{filename} 保存的原 RUNNING.json 无效：{r_err}"

    return obj, None


def _inspect_state_dir(state_dir: str) -> dict[str, Any]:
    """全面只读核验状态目录及全部状态文件。绝不写入、绝不修复、绝不跳过坏行。"""
    result: dict[str, Any] = {
        "ok": True,
        "state_dir": state_dir,
        "errors": [],
        "init": None,
        "running_exists": False,
        "running_obj": None,
        "running_raw": None,
        "no_push_exists": False,
        "no_push_obj": None,
        "no_push_raw": None,
        "run_endorsements": [],
        "release_records": [],
        "endorsed_commits": set(),
        "tmp_entries": [],
    }

    def fail(msg: str) -> None:
        result["ok"] = False
        result["errors"].append(msg)

    if not os.path.lexists(state_dir):
        fail(f"状态目录不存在：{state_dir}")
        return result
    try:
        st = os.lstat(state_dir)
    except OSError as exc:
        fail(f"无法 stat 状态目录：{exc}")
        return result
    if not stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode):
        fail(f"状态目录不是普通目录：{state_dir}")
        return result
    if st.st_uid != os.getuid():
        fail(f"状态目录属主不符：uid={st.st_uid}，期望={os.getuid()}")
    mode = stat.S_IMODE(st.st_mode)
    if mode != 0o700:
        fail(f"状态目录权限不符：{oct(mode)}，期望 0o700")

    # INIT.json
    init_obj, init_err = _validate_init_json(os.path.join(state_dir, "INIT.json"))
    if init_err:
        fail(init_err)
    else:
        result["init"] = init_obj

    # RUNNING.json
    running_path = os.path.join(state_dir, "RUNNING.json")
    if os.path.lexists(running_path):
        result["running_exists"] = True
        try:
            rst = os.lstat(running_path)
            if not stat.S_ISREG(rst.st_mode) or stat.S_ISLNK(rst.st_mode):
                fail("RUNNING.json 不是普通文件")
            else:
                with open(running_path, "rb") as f:
                    raw = f.read()
                obj, err = _validate_running_bytes(raw)
                if err:
                    fail(err)
                else:
                    result["running_obj"] = obj
                    result["running_raw"] = raw
        except OSError as exc:
            fail(f"读取 RUNNING.json 失败：{exc}")

    # NO_PUSH.json
    no_push_path = os.path.join(state_dir, "NO_PUSH.json")
    if os.path.lexists(no_push_path):
        result["no_push_exists"] = True
        try:
            nst = os.lstat(no_push_path)
            if not stat.S_ISREG(nst.st_mode) or stat.S_ISLNK(nst.st_mode):
                fail("NO_PUSH.json 不是普通文件")
            else:
                with open(no_push_path, "rb") as f:
                    raw = f.read()
                obj, err = _validate_no_push_bytes(raw)
                if err:
                    fail(err)
                else:
                    result["no_push_obj"] = obj
                    result["no_push_raw"] = raw
        except OSError as exc:
            fail(f"读取 NO_PUSH.json 失败：{exc}")

    # endorsements.jsonl
    run_recs, run_commits, end_err = _validate_endorsements_file(os.path.join(state_dir, "endorsements.jsonl"))
    if end_err:
        fail(end_err)
    else:
        result["run_endorsements"] = run_recs
        result["endorsed_commits"].update(run_commits)

    # released/
    released_dir = os.path.join(state_dir, "released")
    if os.path.lexists(released_dir):
        try:
            rdst = os.lstat(released_dir)
            if not stat.S_ISDIR(rdst.st_mode) or stat.S_ISLNK(rdst.st_mode):
                fail("released/ 不是普通目录")
            else:
                for fn in sorted(os.listdir(released_dir)):
                    full = os.path.join(released_dir, fn)
                    rec, rerr = _validate_release_record(fn, full)
                    if rerr:
                        fail(rerr)
                    elif rec is not None:
                        result["release_records"].append(rec)
                        result["endorsed_commits"].update(rec["endorsed_commits"])
        except OSError as exc:
            fail(f"读取 released/ 失败：{exc}")

    # tmp/（只列文件名供诊断，不读取内容、不计入背书、不算损坏）
    tmp_dir = os.path.join(state_dir, "tmp")
    if os.path.isdir(tmp_dir) and not os.path.islink(tmp_dir):
        try:
            result["tmp_entries"] = sorted(os.listdir(tmp_dir))
        except OSError:
            pass

    return result


# ---------------------------------------------------------------- 绑定与 Git 检查（二-3）

def _check_repo_binding(cfg: dict[str, Any], git_timeout: float) -> dict[str, Any]:
    """核对第 3 条全部绑定要求。

    返回字典包含：
      identity_ok: 顶层路径、分支、origin 拉取与推送地址全部通过（证据保全前置条件）
      ok:          全部绑定检查通过（含 remote.origin.vcs、传输/代理/CA、origin/<branch> 祖先、refs/replace/*）
      errors:      失败原因列表
      head:        当前 HEAD SHA（若可读）
      origin_ref:  refs/remotes/origin/<branch>
      origin_sha:  origin/<branch> SHA（若可读）
    """
    site_dir = cfg["site_dir"]
    url = cfg["site_url"]
    branch = cfg["site_branch"]
    origin_ref = f"refs/remotes/origin/{branch}"

    res: dict[str, Any] = {
        "ok": True,
        "identity_ok": False,
        "errors": [],
        "head": None,
        "origin_ref": origin_ref,
        "origin_sha": None,
    }

    def fail(msg: str) -> None:
        res["ok"] = False
        res["errors"].append(msg)

    if not os.path.isdir(site_dir):
        fail(f"site_dir 不存在或不是目录：{site_dir}")
        return res

    # 1. 顶层路径
    top_ok = False
    try:
        r = _run_git(site_dir, ["rev-parse", "--show-toplevel"], timeout=git_timeout)
        top_real = os.path.realpath(r.stdout.strip())
        site_real = os.path.realpath(site_dir)
        if top_real != site_real:
            fail(f"site_dir 不是仓库顶层：top={top_real} != site_dir={site_real}")
        else:
            top_ok = True
    except GitError as exc:
        fail(f"核对仓库顶层失败：{exc}")

    # 2. 分支（拒绝分离 HEAD）
    branch_ok = False
    try:
        r = _run_git(site_dir, ["symbolic-ref", "-q", "HEAD"], timeout=git_timeout)
        got_ref = r.stdout.strip()
        want_ref = f"refs/heads/{branch}"
        if got_ref != want_ref:
            fail(f"当前分支不符：{got_ref!r} != {want_ref!r}")
        else:
            branch_ok = True
    except GitError as exc:
        fail(f"核对分支失败（可能为分离 HEAD）：{exc}")

    # 3. origin 全部拉取与推送地址
    want_url = _norm_repo_url(url)
    remotes_ok = True
    for kind, args in (
        ("拉取", ["remote", "get-url", "--all", "origin"]),
        ("推送", ["remote", "get-url", "--push", "--all", "origin"]),
    ):
        try:
            r = _run_git(site_dir, args, timeout=git_timeout)
            urls = [u.strip() for u in r.stdout.splitlines() if u.strip()]
            if not urls:
                fail(f"origin {kind}地址为空")
                remotes_ok = False
            elif not all(_norm_repo_url(u) == want_url for u in urls):
                fail(f"origin {kind}地址与登记不符")
                remotes_ok = False
        except GitError as exc:
            fail(f"核对 origin {kind}地址失败：{exc}")
            remotes_ok = False

    res["identity_ok"] = bool(top_ok and branch_ok and remotes_ok)

    # 4. 拒绝 remote.origin.vcs
    try:
        r = _run_git(site_dir, ["config", "--get-all", "remote.origin.vcs"], timeout=git_timeout, allow_rc1=True)
        if r.returncode == 0:
            fail(f"不允许设置 remote.origin.vcs：{r.stdout.strip()!r}")
    except GitError as exc:
        fail(f"核对 remote.origin.vcs 失败：{exc}")

    # 5. 传输与身份验证配置（独立重写 fwd/__main__.py:338-379）
    def cfg_urlmatch(key: str, typ: str | None = None) -> str | None:
        args = ["config"]
        if typ:
            args.append(f"--type={typ}")
        args.extend(["--get-urlmatch", key, url])
        try:
            r = _run_git(site_dir, args, timeout=git_timeout, allow_rc1=True)
            return r.stdout.strip() if r.returncode == 0 else None
        except GitError as exc:
            fail(f"读取 {key} 失败：{exc}")
            return None

    ssl_verify = cfg_urlmatch("http.sslVerify", "bool")
    if ssl_verify is not None and ssl_verify != "true":
        fail(f"http.sslVerify={ssl_verify}（关闭了证书验证）")

    http_proxy = cfg_urlmatch("http.proxy")
    if http_proxy is not None:
        fail("不允许设置 http.proxy")

    try:
        r = _run_git(site_dir, ["config", "--get", "remote.origin.proxy"], timeout=git_timeout, allow_rc1=True)
        if r.returncode == 0:
            fail("不允许设置 remote.origin.proxy")
    except GitError as exc:
        fail(f"读取 remote.origin.proxy 失败：{exc}")

    inst_root: str | None = None
    try:
        r = _run_git(site_dir, ["--exec-path"], timeout=git_timeout)
        exec_path = r.stdout.strip()
        if exec_path:
            q = os.path.dirname(os.path.dirname(os.path.abspath(exec_path)))
            if os.path.basename(q).lower() in ("mingw64", "mingw32", "clangarm64"):
                q = os.path.dirname(q)
            q = os.path.normcase(q)
            if os.path.dirname(q) != q:
                inst_root = q
    except GitError as exc:
        fail(f"获取 git --exec-path 失败：{exc}")

    for ca_key in ("http.sslCAInfo", "http.sslCAPath"):
        ca_val = cfg_urlmatch(ca_key)
        if ca_val:
            inside = False
            if os.path.isabs(ca_val) and inst_root:
                try:
                    inside = os.path.commonpath([os.path.normcase(os.path.abspath(ca_val)), inst_root]) == inst_root
                except ValueError:
                    inside = False
            if not inside:
                fail(f"{ca_key}={ca_val!r} 不在 Git 安装目录 {inst_root!r} 内或为相对路径")

    for env_key in FORBIDDEN_TRANSPORT_ENV_VARS:
        if os.environ.get(env_key):
            fail(f"禁止设置传输环境变量 {env_key}")

    # 6. HEAD 与 refs/remotes/origin/<branch> 及祖先关系（不 fetch）
    try:
        r = _run_git(site_dir, ["rev-parse", "--verify", "HEAD^{commit}"], timeout=git_timeout)
        res["head"] = r.stdout.strip()
    except GitError as exc:
        fail(f"读取 HEAD 失败：{exc}")

    try:
        r = _run_git(site_dir, ["rev-parse", "--verify", f"{origin_ref}^{{commit}}"], timeout=git_timeout)
        res["origin_sha"] = r.stdout.strip()
    except GitError as exc:
        fail(f"远端追踪引用 {origin_ref} 不存在：{exc}")

    if res["head"] and res["origin_sha"]:
        try:
            _run_git(site_dir, ["merge-base", "--is-ancestor", origin_ref, "HEAD"], timeout=git_timeout)
        except GitError as exc:
            fail(f"{origin_ref} 不是 HEAD 的祖先（历史分叉）：{exc}")

    # 7. 替换引用 refs/replace/* 必须为空
    try:
        r = _run_git(site_dir, ["for-each-ref", "refs/replace/"], timeout=git_timeout)
        if r.stdout.strip():
            fail(f"存在禁止的替换引用 refs/replace/：{r.stdout.strip()[:200]}")
    except GitError as exc:
        fail(f"检查 refs/replace/ 失败：{exc}")

    return res


def _check_worktree_clean(site_dir: str, git_timeout: float) -> tuple[bool, list[dict[str, str]], str | None]:
    """检查工作区与暂存区是否干净（git status --porcelain=v1 -z --untracked-files=all）。"""
    try:
        r = _run_git(
            site_dir,
            ["status", "--porcelain=v1", "-z", "--untracked-files=all"],
            timeout=git_timeout,
            text=False,
        )
    except GitError as exc:
        return False, [], str(exc)
    raw = r.stdout
    if not raw:
        return True, [], None
    entries = _parse_porcelain_z(raw)
    return False, entries, None


def _parse_porcelain_z(raw: bytes) -> list[dict[str, str]]:
    """解析 `git status --porcelain=v1 -z` 输出，保留状态码与路径（含改名/复制源路径）。"""
    out: list[dict[str, str]] = []
    parts = raw.split(b"\x00")
    i = 0
    while i < len(parts):
        item = parts[i]
        if not item:
            i += 1
            continue
        text = item.decode("utf-8", errors="surrogateescape")
        if len(text) < 4:
            i += 1
            continue
        xy = text[:2]
        path = text[3:]
        entry = {"xy": xy, "path": path}
        if xy[0] in ("R", "C") or xy[1] in ("R", "C"):
            i += 1
            if i < len(parts):
                entry["orig_path"] = parts[i].decode("utf-8", errors="surrogateescape")
        out.append(entry)
        i += 1
    return out


def _list_commits_topo(site_dir: str, base_ref: str, tip_ref: str, git_timeout: float) -> list[str]:
    r = _run_git(
        site_dir,
        ["rev-list", "--reverse", "--topo-order", f"{base_ref}..{tip_ref}"],
        timeout=git_timeout,
    )
    return [line.strip() for line in r.stdout.splitlines() if line.strip()]


def _check_commits_changes(
    site_dir: str,
    commits: list[str],
    whitelist: PathWhitelist,
    git_timeout: float,
) -> list[str]:
    """对每个提交执行 diff-tree --raw --no-renames -m -z，核对状态（仅 A/M）、模式（仅 100644）、路径白名单。"""
    errors: list[str] = []
    for sha in commits:
        try:
            r = _run_git(
                site_dir,
                ["diff-tree", "--root", "--no-commit-id", "-r", "--raw", "--no-renames", "-m", "-z", sha],
                timeout=git_timeout,
                text=False,
            )
        except GitError as exc:
            errors.append(f"读取提交 {sha[:12]} 改动失败：{exc}")
            continue
        raw = r.stdout
        if not raw:
            continue
        tokens = raw.split(b"\x00")
        i = 0
        while i < len(tokens):
            meta_b = tokens[i]
            if not meta_b:
                i += 1
                continue
            meta = meta_b.decode("utf-8", errors="replace")
            if not meta.startswith(":"):
                errors.append(f"提交 {sha[:12]} diff-tree 输出格式异常：{meta[:80]!r}")
                i += 1
                continue
            fields = meta[1:].split(" ")
            if len(fields) < 5:
                errors.append(f"提交 {sha[:12]} diff-tree 字段不足：{meta[:80]!r}")
                i += 1
                continue
            _old_mode, new_mode, _old_sha, _new_sha, status = fields[:5]
            i += 1
            if i >= len(tokens):
                errors.append(f"提交 {sha[:12]} diff-tree 缺少路径字段")
                break
            path = tokens[i].decode("utf-8", errors="surrogateescape")
            i += 1
            # 若遇到 R/C（尽管 --no-renames），跳过第二路径并报错
            if status and status[0] in ("R", "C"):
                if i < len(tokens):
                    i += 1
                errors.append(f"提交 {sha[:12]} 含禁止状态 {status}（{path}）")
                continue
            if status not in ("A", "M"):
                errors.append(f"提交 {sha[:12]} 含禁止状态 {status}（模式 {new_mode}，路径 {path}）")
                continue
            if new_mode not in ALLOWED_FILE_MODES:
                errors.append(f"提交 {sha[:12]} 文件模式不合规：{new_mode}（路径 {path}）")
                continue
            ok, why = whitelist.match_current(path)
            if not ok:
                errors.append(f"提交 {sha[:12]} 路径不合规（{status} {new_mode}）：{why}")
    return errors


# ---------------------------------------------------------------- 证据保全（二-7）

def _is_sensitive_path(path: str) -> bool:
    """判断相对路径是否属于敏感文件（只记元信息，不保存内容与差异）。"""
    norm = path.replace("\\", "/")
    parts = [p for p in norm.split("/") if p]
    for seg in parts:
        low = seg.lower()
        if low in SENSITIVE_EXACT_NAMES:
            return True
        if low.startswith(".env"):
            return True
        if low.startswith("id_"):
            return True
        for sub in SENSITIVE_SUBSTRINGS:
            if sub in low:
                return True
        for ext in SENSITIVE_EXTENSIONS:
            if low.endswith(ext):
                return True
    return False


def _dir_total_bytes(root: str) -> int:
    if not os.path.isdir(root):
        return 0
    total = 0
    for dp, _, fns in os.walk(root):
        for fn in fns:
            p = os.path.join(dp, fn)
            try:
                st = os.lstat(p)
                if stat.S_ISREG(st.st_mode):
                    total += st.st_size
            except OSError:
                pass
    return total


def _lstat_meta(full_path: str) -> dict[str, Any]:
    try:
        st = os.lstat(full_path)
    except OSError as exc:
        return {"exists": False, "error": str(exc)}
    mode = st.st_mode
    kind = "other"
    meta: dict[str, Any] = {
        "exists": True,
        "mode_octal": oct(stat.S_IMODE(mode)),
        "size": st.st_size,
        "mtime_utc": dt.datetime.fromtimestamp(st.st_mtime, tz=UTC_TZ).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    if stat.S_ISLNK(mode):
        kind = "symlink"
        try:
            meta["symlink_target"] = os.readlink(full_path)
        except OSError as exc:
            meta["symlink_target_error"] = str(exc)
    elif stat.S_ISREG(mode):
        kind = "regular"
    elif stat.S_ISDIR(mode):
        kind = "directory"
    elif stat.S_ISFIFO(mode):
        kind = "fifo"
    elif stat.S_ISSOCK(mode):
        kind = "socket"
    elif stat.S_ISCHR(mode) or stat.S_ISBLK(mode):
        kind = "device"
    meta["kind"] = kind
    return meta


def _parse_diff_name_status_z(raw: bytes) -> list[dict[str, str]]:
    """解析 `git diff --name-status -z` 输出，保留 R/C 的源路径与目标路径。"""
    out: list[dict[str, str]] = []
    tokens = raw.split(b"\x00")
    i = 0
    while i < len(tokens):
        st_b = tokens[i]
        if not st_b:
            i += 1
            continue
        status = st_b.decode("utf-8", errors="replace")
        i += 1
        if status and status[0] in ("R", "C"):
            if i + 1 < len(tokens):
                src = tokens[i].decode("utf-8", errors="surrogateescape")
                dst = tokens[i + 1].decode("utf-8", errors="surrogateescape")
                out.append({"status": status, "src": src, "dst": dst})
                i += 2
            else:
                break
        else:
            if i < len(tokens):
                p = tokens[i].decode("utf-8", errors="surrogateescape")
                out.append({"status": status, "path": p})
                i += 1
            else:
                break
    return out


def _stream_git_diff_to_file(
    site_dir: str,
    diff_args: list[str],
    out_path: str,
    budget_remaining: int,
    git_timeout: float,
) -> dict[str, Any]:
    """流式生成并写入允许路径的 git diff，实时执行容量上限，绝不先生成完整大补丁再截断。"""
    cmd = ["git", "--no-optional-locks", "-C", site_dir, *diff_args]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=_git_env())
    h = hashlib.sha256()
    bytes_read = 0
    truncated = False
    fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.fchmod(fd, 0o600)
        assert proc.stdout is not None
        while True:
            to_read = min(COPY_CHUNK_SIZE, budget_remaining - bytes_read + 1)
            if to_read <= 0:
                truncated = True
                proc.kill()
                break
            chunk = proc.stdout.read(to_read)
            if not chunk:
                break
            if bytes_read + len(chunk) > budget_remaining:
                allowed = budget_remaining - bytes_read
                if allowed > 0:
                    os.write(fd, chunk[:allowed])
                    bytes_read += allowed
                truncated = True
                proc.kill()
                break
            os.write(fd, chunk)
            h.update(chunk)
            bytes_read += len(chunk)
        os.fsync(fd)
    finally:
        os.close(fd)
    try:
        _, stderr_b = proc.communicate(timeout=git_timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        _, stderr_b = proc.communicate()
        return {
            "ok": False,
            "error": "diff 超时",
            "bytes_read": bytes_read,
            "truncated": True,
            "sha256": None,
            "hash_note": "完整哈希未取得",
        }
    if truncated:
        return {
            "ok": True,
            "bytes_read": bytes_read,
            "truncated": True,
            "sha256": None,
            "hash_note": "完整哈希未取得",
        }
    if proc.returncode != 0:
        return {
            "ok": False,
            "error": stderr_b.decode("utf-8", errors="replace").strip()[:200],
            "bytes_read": bytes_read,
            "truncated": False,
            "sha256": None,
            "hash_note": "完整哈希未取得",
        }
    return {
        "ok": True,
        "bytes_read": bytes_read,
        "truncated": False,
        "sha256": h.hexdigest(),
    }


def _stream_copy_regular_file(src_path: str, dst_path: str, budget_remaining: int) -> dict[str, Any]:
    """流式复制未跟踪普通文件，实时执行容量上限（R4-N04）。"""
    st = os.lstat(src_path)
    file_size = st.st_size
    h = hashlib.sha256()
    bytes_read = 0
    truncated = False
    fd_out = os.open(dst_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.fchmod(fd_out, 0o600)
        with open(src_path, "rb") as fin:
            while True:
                if bytes_read >= budget_remaining:
                    # 检查是否还有剩余字节
                    peek = fin.read(1)
                    if peek:
                        truncated = True
                    break
                want = min(COPY_CHUNK_SIZE, budget_remaining - bytes_read)
                chunk = fin.read(want)
                if not chunk:
                    break
                os.write(fd_out, chunk)
                h.update(chunk)
                bytes_read += len(chunk)
        os.fsync(fd_out)
    finally:
        os.close(fd_out)

    if truncated:
        return {
            "size": file_size,
            "bytes_read": bytes_read,
            "truncated": True,
            "sha256": None,
            "hash_note": "完整哈希未取得",
        }
    return {
        "size": file_size,
        "bytes_read": bytes_read,
        "truncated": False,
        "sha256": h.hexdigest(),
    }


def _collect_evidence(
    state_dir: str,
    cfg: dict[str, Any] | None,
    binding: dict[str, Any] | None,
    reasons: list[str],
    git_timeout: float,
) -> dict[str, Any]:
    """预检失败时的证据保全（二-7）。保全失败不影响后续禁推处置。"""
    single_limit = int(os.environ.get("MW_REC_GUARD_EVIDENCE_SINGLE_LIMIT", DEFAULT_EVIDENCE_SINGLE_LIMIT))
    total_limit = int(os.environ.get("MW_REC_GUARD_EVIDENCE_TOTAL_LIMIT", DEFAULT_EVIDENCE_TOTAL_LIMIT))

    evid_root = os.path.join(state_dir, "evidence")
    now_utc, now_et = _now_utc_et()
    evid_info: dict[str, Any] = {
        "ok": True,
        "dir": None,
        "limit_reached": False,
        "error": None,
    }

    try:
        _ensure_private_dir(evid_root)
        existing_total = _dir_total_bytes(evid_root)
        if existing_total >= total_limit:
            evid_info["limit_reached"] = True
            evid_info["note"] = "证据已达上限"
            return evid_info

        run_dir_name = f"{_stamp_compact_utc()}-{secrets.token_hex(4)}"
        evid_dir = os.path.join(evid_root, run_dir_name)
        _ensure_private_dir(evid_dir)
        evid_info["dir"] = evid_dir

        budget = min(single_limit, total_limit - existing_total)

        summary: dict[str, Any] = {
            "captured_at_utc": now_utc,
            "captured_at_et": now_et,
            "reasons": list(reasons),
            "identity_confirmed": bool(binding and binding.get("identity_ok")),
            "limit_reached": False,
            "status_entries": [],
            "unpushed_commits": [],
            "sensitive_or_excluded_meta": [],
            "untracked_files": [],
            "worktree_diff": None,
            "staged_diff": None,
        }

        # 身份或边界未确认：只记录核对失败本身，不枚举、不复制任何现场文件
        if not (cfg and binding and binding.get("identity_ok")):
            summary_path = os.path.join(evid_dir, "summary.json")
            data = _pretty_json_bytes(summary)
            fd = os.open(summary_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                os.fchmod(fd, 0o600)
                os.write(fd, data)
                os.fsync(fd)
            finally:
                os.close(fd)
            _fsync_dir(evid_dir)
            return evid_info

        site_dir = cfg["site_dir"]
        site_real = os.path.realpath(site_dir)

        # 未推提交清单（只读）
        if binding.get("origin_sha") and binding.get("head"):
            try:
                summary["unpushed_commits"] = _list_commits_topo(
                    site_dir, binding["origin_ref"], "HEAD", git_timeout
                )
            except GitError:
                pass

        # 先枚举路径：status + 工作区 diff --name-status + 暂存区 diff --cached --name-status
        status_entries: list[dict[str, str]] = []
        try:
            r_st = _run_git(
                site_dir,
                ["status", "--porcelain=v1", "-z", "--untracked-files=all"],
                timeout=git_timeout,
                text=False,
            )
            status_entries = _parse_porcelain_z(r_st.stdout)
            summary["status_entries"] = status_entries
        except GitError as exc:
            summary["status_error"] = str(exc)

        wt_items: list[dict[str, str]] = []
        st_items: list[dict[str, str]] = []
        try:
            r_wt = _run_git(site_dir, ["diff", "--name-status", "-z"], timeout=git_timeout, text=False)
            wt_items = _parse_diff_name_status_z(r_wt.stdout)
        except GitError as exc:
            summary["worktree_diff_list_error"] = str(exc)
        try:
            r_sc = _run_git(site_dir, ["diff", "--cached", "--name-status", "-z"], timeout=git_timeout, text=False)
            st_items = _parse_diff_name_status_z(r_sc.stdout)
        except GitError as exc:
            summary["staged_diff_list_error"] = str(exc)

        # 收集所有删除路径与新增/未跟踪路径，用于不依赖 Git 的删除+新增保守识别（R4-N04）
        deleted_paths: set[str] = set()
        added_or_untracked_paths: set[str] = set()

        for ent in status_entries:
            xy = ent["xy"]
            p = ent["path"]
            if xy == "??":
                added_or_untracked_paths.add(p)
            if xy[0] == "D" or xy[1] == "D":
                deleted_paths.add(p)
            if xy[0] == "A" or xy[1] == "A":
                added_or_untracked_paths.add(p)
        for item in wt_items + st_items:
            st_code = item["status"]
            if st_code.startswith("D") and "path" in item:
                deleted_paths.add(item["path"])
            elif st_code.startswith("A") and "path" in item:
                added_or_untracked_paths.add(item["path"])

        any_deleted_sensitive = any(_is_sensitive_path(p) for p in deleted_paths)
        any_added_sensitive = any(_is_sensitive_path(p) for p in added_or_untracked_paths)
        # 若删除+新增组合中任一侧含敏感文件，两侧全部只记元信息（R4-N04）
        redact_all_del_add_pair = bool(
            deleted_paths and added_or_untracked_paths and (any_deleted_sensitive or any_added_sensitive)
        )

        # 判定哪些路径禁止输出差异或复制内容
        blocked_paths: set[str] = set()
        if redact_all_del_add_pair:
            blocked_paths.update(deleted_paths)
            blocked_paths.update(added_or_untracked_paths)

        for ent in status_entries:
            p = ent["path"]
            orig = ent.get("orig_path")
            if _is_sensitive_path(p) or (orig and _is_sensitive_path(orig)):
                blocked_paths.add(p)
                if orig:
                    blocked_paths.add(orig)

        for item in wt_items + st_items:
            if "src" in item and "dst" in item:
                if _is_sensitive_path(item["src"]) or _is_sensitive_path(item["dst"]):
                    blocked_paths.add(item["src"])
                    blocked_paths.add(item["dst"])
            elif "path" in item:
                if _is_sensitive_path(item["path"]):
                    blocked_paths.add(item["path"])

        def safe_full_path(rel_path: str) -> str | None:
            if not rel_path or os.path.isabs(rel_path):
                return None
            # 检查路径段不含 ..
            if ".." in rel_path.split("/"):
                return None
            candidate = os.path.join(site_real, rel_path)
            parent_real = os.path.realpath(os.path.dirname(candidate))
            try:
                if os.path.commonpath([parent_real, site_real]) != site_real:
                    return None
            except ValueError:
                return None
            return candidate

        # 过滤出工作区与暂存区允许生成差异的路径
        def filter_diff_paths(items: list[dict[str, str]]) -> list[str]:
            allowed: list[str] = []
            for item in items:
                if "src" in item and "dst" in item:
                    if item["src"] in blocked_paths or item["dst"] in blocked_paths:
                        continue
                    # 检查目标路径是否非普通文件（符号链接/特殊文件）
                    fp_dst = safe_full_path(item["dst"])
                    if fp_dst and os.path.lexists(fp_dst):
                        m = _lstat_meta(fp_dst)
                        if m.get("kind") != "regular":
                            blocked_paths.add(item["dst"])
                            continue
                    allowed.extend([item["src"], item["dst"]])
                elif "path" in item:
                    p = item["path"]
                    if p in blocked_paths:
                        continue
                    fp = safe_full_path(p)
                    if fp and os.path.lexists(fp):
                        m = _lstat_meta(fp)
                        if m.get("kind") != "regular":
                            blocked_paths.add(p)
                            continue
                    allowed.append(p)
            return sorted(set(allowed))

        wt_allowed = filter_diff_paths(wt_items)
        st_allowed = filter_diff_paths(st_items)

        # 记录所有被拦截（敏感/配对/符号链接/特殊文件）的路径元信息
        for p in sorted(blocked_paths):
            fp = safe_full_path(p)
            meta = _lstat_meta(fp) if fp else {"exists": False, "error": "越界或非法路径"}
            summary["sensitive_or_excluded_meta"].append({"path": p, "meta": meta})

        # 只对允许路径分别生成工作区差异与暂存区差异（R3-N08）
        if wt_allowed and budget > 0:
            wt_path = os.path.join(evid_dir, "worktree.diff")
            wt_res = _stream_git_diff_to_file(
                site_dir, ["diff", "--binary", "--", *wt_allowed], wt_path, budget, git_timeout
            )
            summary["worktree_diff"] = {"file": "worktree.diff", "paths": wt_allowed, **wt_res}
            budget = max(0, budget - wt_res.get("bytes_read", 0))
            if wt_res.get("truncated"):
                summary["limit_reached"] = True
                evid_info["limit_reached"] = True
        elif wt_allowed:
            summary["limit_reached"] = True
            evid_info["limit_reached"] = True

        if st_allowed and budget > 0:
            st_path = os.path.join(evid_dir, "staged.diff")
            st_res = _stream_git_diff_to_file(
                site_dir, ["diff", "--cached", "--binary", "--", *st_allowed], st_path, budget, git_timeout
            )
            summary["staged_diff"] = {"file": "staged.diff", "paths": st_allowed, **st_res}
            budget = max(0, budget - st_res.get("bytes_read", 0))
            if st_res.get("truncated"):
                summary["limit_reached"] = True
                evid_info["limit_reached"] = True
        elif st_allowed:
            summary["limit_reached"] = True
            evid_info["limit_reached"] = True

        # 复制允许的未跟踪普通文件
        untracked_dir = os.path.join(evid_dir, "untracked")
        untracked_dir_created = False
        copy_idx = 0
        for ent in status_entries:
            if ent["xy"] != "??":
                continue
            p = ent["path"]
            if p in blocked_paths:
                continue
            fp = safe_full_path(p)
            if not fp:
                summary["untracked_files"].append({"path": p, "skipped": "越界或非法路径"})
                continue
            meta = _lstat_meta(fp)
            if meta.get("kind") != "regular":
                summary["untracked_files"].append({"path": p, "meta": meta, "copied": False})
                continue
            if budget <= 0:
                summary["limit_reached"] = True
                evid_info["limit_reached"] = True
                summary["untracked_files"].append({
                    "path": p,
                    "meta": meta,
                    "copied": False,
                    "size": meta.get("size"),
                    "bytes_read": 0,
                    "sha256": None,
                    "hash_note": "完整哈希未取得",
                })
                continue
            if not untracked_dir_created:
                _ensure_private_dir(untracked_dir)
                untracked_dir_created = True
            copy_idx += 1
            safe_name = f"{copy_idx:04d}_{hashlib.sha256(p.encode('utf-8', errors='surrogateescape')).hexdigest()[:12]}.bin"
            dst = os.path.join(untracked_dir, safe_name)
            c_res = _stream_copy_regular_file(fp, dst, budget)
            budget = max(0, budget - c_res.get("bytes_read", 0))
            if c_res.get("truncated"):
                summary["limit_reached"] = True
                evid_info["limit_reached"] = True
            summary["untracked_files"].append({
                "path": p,
                "meta": meta,
                "copied": True,
                "copy_file": f"untracked/{safe_name}",
                **c_res,
            })

        summary_path = os.path.join(evid_dir, "summary.json")
        s_data = _pretty_json_bytes(summary)
        fd = os.open(summary_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, s_data)
            os.fsync(fd)
        finally:
            os.close(fd)
        _fsync_dir(evid_dir)
    except Exception as exc:
        evid_info["ok"] = False
        evid_info["error"] = f"证据保全失败：{type(exc).__name__}: {exc}"

    return evid_info


# ---------------------------------------------------------------- 禁推标记写入

def _write_or_append_no_push(
    state_dir: str,
    stage: str,
    reasons: list[str],
    head: str | None,
    origin_ref: str | None,
    origin_sha: str | None,
    evidence_info: dict[str, Any] | None = None,
    residual_running: dict[str, Any] | None = None,
) -> tuple[bool, str | None]:
    """写入或向既有有效 NO_PUSH.json 追加一条触发事件。

    若既有 NO_PUSH.json 损坏不可解析，绝不覆盖，保留现场并返回失败。
    """
    no_push_path = os.path.join(state_dir, "NO_PUSH.json")
    now_utc, now_et = _now_utc_et()

    ev_reasons = list(reasons)
    if evidence_info:
        if evidence_info.get("limit_reached"):
            ev_reasons.append("证据已达上限")
        if not evidence_info.get("ok") and evidence_info.get("error"):
            ev_reasons.append(str(evidence_info["error"]))

    event = {
        "triggered_at_utc": now_utc,
        "triggered_at_et": now_et,
        "stage": stage,
        "reasons": ev_reasons,
        "head": head,
        "origin_ref": origin_ref,
        "origin_sha": origin_sha,
        "evidence_dir": evidence_info.get("dir") if evidence_info else None,
        "residual_running": residual_running,
    }

    existing_obj: dict[str, Any] | None = None
    if os.path.lexists(no_push_path):
        try:
            st = os.lstat(no_push_path)
            if not stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode):
                return False, "既有 NO_PUSH.json 不是普通文件，拒绝覆盖"
            with open(no_push_path, "rb") as f:
                raw = f.read()
            obj, err = _validate_no_push_bytes(raw)
            if err or obj is None:
                return False, f"既有 NO_PUSH.json 损坏，拒绝覆盖：{err}"
            existing_obj = obj
        except OSError as exc:
            return False, f"读取既有 NO_PUSH.json 失败：{exc}"

    if existing_obj is not None:
        existing_obj["events"].append(event)
        payload = existing_obj
    else:
        payload = {
            "schema": "rec-guard-no-push/1",
            "first_triggered_utc": now_utc,
            "first_triggered_et": now_et,
            "events": [event],
        }

    try:
        _atomic_write_replace(state_dir, no_push_path, _pretty_json_bytes(payload), prefix="no_push")
        return True, None
    except Exception as exc:
        return False, f"写入 NO_PUSH.json 失败：{type(exc).__name__}: {exc}"


# ---------------------------------------------------------------- 五大核心入口

def _run_readonly_precheck_core(
    state_dir: str,
    local_path: str,
    params_path: str,
    git_timeout: float,
) -> dict[str, Any]:
    """执行预检的全部 7 项只读核验，不写任何文件。供 precheck 与 rollback-check 共用。"""
    reasons: list[str] = []
    state = _inspect_state_dir(state_dir)
    if not state["ok"]:
        reasons.extend(state["errors"])

    if state["no_push_exists"]:
        reasons.append("存在禁推标记 NO_PUSH.json")
    if state["running_exists"]:
        if state["running_obj"]:
            reasons.append(f"存在残留 RUNNING.json（run_id={state['running_obj'].get('run_id')}）")
        else:
            reasons.append("存在残留且损坏的 RUNNING.json")

    cfg, cfg_errs = _load_configs(local_path, params_path)
    if cfg_errs:
        reasons.extend(cfg_errs)

    binding: dict[str, Any] | None = None
    unpushed: list[str] = []
    if not cfg_errs:
        binding = _check_repo_binding(cfg, git_timeout)
        if not binding["ok"]:
            reasons.extend(binding["errors"])

        if binding.get("identity_ok"):
            clean, entries, clean_err = _check_worktree_clean(cfg["site_dir"], git_timeout)
            if clean_err:
                reasons.append(f"检查工作区干净度失败：{clean_err}")
            elif not clean:
                desc = ", ".join(f"{e['xy']}:{e['path']}" for e in entries[:10])
                more = f" 等共 {len(entries)} 项" if len(entries) > 10 else ""
                reasons.append(f"工作区或暂存区不干净：{desc}{more}")

        if binding["ok"] and binding["head"] and binding["origin_sha"]:
            wl = PathWhitelist(cfg["site_attest_dir"], cfg["source_exts"], cfg["tsa_names"])
            try:
                unpushed = _list_commits_topo(cfg["site_dir"], binding["origin_ref"], "HEAD", git_timeout)
            except GitError as exc:
                reasons.append(f"列举未推提交失败：{exc}")
            else:
                ch_errs = _check_commits_changes(cfg["site_dir"], unpushed, wl, git_timeout)
                reasons.extend(ch_errs)
                if state["ok"]:
                    endorsed = state["endorsed_commits"]
                    missing = [c for c in unpushed if c not in endorsed]
                    if missing:
                        reasons.append(
                            f"存在未背书的未推提交（{len(missing)} 个）："
                            + ", ".join(c[:12] for c in missing[:5])
                        )

    return {
        "ok": len(reasons) == 0,
        "reasons": reasons,
        "state": state,
        "cfg": cfg if not cfg_errs else None,
        "binding": binding,
        "unpushed": unpushed,
    }


def cmd_precheck(args: argparse.Namespace) -> int:
    core = _run_readonly_precheck_core(args.state_dir, args.local_config, args.params_config, args.git_timeout)
    state = core["state"]
    cfg = core["cfg"]
    binding = core["binding"]
    reasons = core["reasons"]

    if core["ok"]:
        git_bin, git_ver = _git_identity(args.git_timeout)
        if not git_bin or not git_ver:
            reasons.append("无法核对 git 路径或版本")
    if not reasons:
        assert binding is not None
        now_utc, now_et = _now_utc_et()
        run_id = f"RUN-{_stamp_compact_utc()}-{secrets.token_hex(4)}"
        running_obj = {
            "schema": "rec-guard-running/1",
            "run_id": run_id,
            "started_at_utc": now_utc,
            "started_at_et": now_et,
            "pre_head": binding["head"],
            "origin_ref": binding["origin_ref"],
            "origin_sha": binding["origin_sha"],
            "pre_unpushed_commits": core["unpushed"],
            "args_summary": args.args_summary,
            "git_bin": git_bin,
            "git_version": git_ver,
        }
        try:
            _atomic_write_replace(
                args.state_dir,
                os.path.join(args.state_dir, "RUNNING.json"),
                _pretty_json_bytes(running_obj),
                prefix="running",
            )
        except Exception as exc:
            reasons.append(f"落盘 RUNNING.json 失败：{type(exc).__name__}: {exc}")
        else:
            print(json.dumps({"stage": "precheck", "ok": True, "run_id": run_id}, ensure_ascii=False))
            return EXIT_OK

    # 预检失败：证据保全（若状态目录存在且可写）+ 写/追加 NO_PUSH.json
    evid_info: dict[str, Any] | None = None
    if os.path.isdir(args.state_dir) and not os.path.islink(args.state_dir):
        st_dir_ok = False
        try:
            st = os.lstat(args.state_dir)
            st_dir_ok = (st.st_uid == os.getuid() and stat.S_IMODE(st.st_mode) == 0o700)
        except OSError:
            st_dir_ok = False
        if st_dir_ok:
            evid_info = _collect_evidence(args.state_dir, cfg, binding, reasons, args.git_timeout)
            _write_or_append_no_push(
                args.state_dir,
                stage="precheck",
                reasons=reasons,
                head=binding["head"] if binding else None,
                origin_ref=binding["origin_ref"] if binding else None,
                origin_sha=binding["origin_sha"] if binding else None,
                evidence_info=evid_info,
                residual_running=state.get("running_obj") if state.get("running_exists") else None,
            )

    print(
        json.dumps(
            {
                "stage": "precheck",
                "ok": False,
                "reasons": reasons,
                "evidence": evid_info,
            },
            ensure_ascii=False,
        ),
        file=sys.stderr,
    )
    return EXIT_GUARD_FAIL


def cmd_postcheck(args: argparse.Namespace) -> int:
    reasons: list[str] = []
    state = _inspect_state_dir(args.state_dir)
    if not state["ok"]:
        reasons.extend(state["errors"])

    running_obj = state["running_obj"]
    if not state["running_exists"] or running_obj is None:
        reasons.append("后检时缺少有效的 RUNNING.json")

    if state["no_push_exists"]:
        reasons.append("后检时发现禁推标记 NO_PUSH.json 已存在")

    cfg, cfg_errs = _load_configs(args.local_config, args.params_config)
    if cfg_errs:
        reasons.extend(cfg_errs)

    binding: dict[str, Any] | None = None
    new_commits: list[str] = []
    all_unpushed: list[str] = []

    if not cfg_errs:
        binding = _check_repo_binding(cfg, args.git_timeout)
        if not binding["ok"]:
            reasons.extend(binding["errors"])

        if binding.get("identity_ok"):
            clean, entries, clean_err = _check_worktree_clean(cfg["site_dir"], args.git_timeout)
            if clean_err:
                reasons.append(f"后检检查工作区干净度失败：{clean_err}")
            elif not clean:
                desc = ", ".join(f"{e['xy']}:{e['path']}" for e in entries[:10])
                reasons.append(f"后检工作区或暂存区不干净：{desc}")

        if binding["ok"] and binding["head"] and binding["origin_sha"] and running_obj is not None:
            pre_head = running_obj["pre_head"]
            wl = PathWhitelist(cfg["site_attest_dir"], cfg["source_exts"], cfg["tsa_names"])
            try:
                _run_git(cfg["site_dir"], ["merge-base", "--is-ancestor", pre_head, "HEAD"], timeout=args.git_timeout)
            except GitError as exc:
                reasons.append(f"运行前 HEAD（{pre_head[:12]}）不是当前 HEAD 的祖先：{exc}")
            else:
                try:
                    new_commits = _list_commits_topo(cfg["site_dir"], pre_head, "HEAD", args.git_timeout)
                    all_unpushed = _list_commits_topo(cfg["site_dir"], binding["origin_ref"], "HEAD", args.git_timeout)
                except GitError as exc:
                    reasons.append(f"后检列举提交失败：{exc}")
                else:
                    # 1. 新提交 pre_head..HEAD 核对
                    reasons.extend(_check_commits_changes(cfg["site_dir"], new_commits, wl, args.git_timeout))
                    # 2. 全部未推提交 origin/<branch>..HEAD 重核
                    reasons.extend(_check_commits_changes(cfg["site_dir"], all_unpushed, wl, args.git_timeout))
                    # 3. 运行前已存在的未推提交重核背书
                    if state["ok"]:
                        new_set = set(new_commits)
                        endorsed = state["endorsed_commits"]
                        prior_unpushed = [c for c in all_unpushed if c not in new_set]
                        missing = [c for c in prior_unpushed if c not in endorsed]
                        if missing:
                            reasons.append(
                                f"后检发现运行前已有未推提交缺少背书（{len(missing)} 个）："
                                + ", ".join(c[:12] for c in missing[:5])
                            )

    if not reasons:
        assert running_obj is not None and binding is not None
        now_utc, now_et = _now_utc_et()
        run_id = running_obj["run_id"]
        pre_head = running_obj["pre_head"]
        post_head = binding["head"]

        # 顺序固定：1. 先将背书原子追加到 endorsements.jsonl
        end_record = {
            "schema": "rec-guard-endorsement/1",
            "kind": "run",
            "run_id": run_id,
            "pre_head": pre_head,
            "post_head": post_head,
            "endorsed_commits": new_commits,
            "precheck": {
                "passed": True,
                "range": f"{running_obj['origin_sha']}..{pre_head}",
            },
            "postcheck": {
                "passed": True,
                "range": f"{pre_head}..{post_head}",
                "commits": new_commits,
                "all_unpushed_range": f"{binding['origin_sha']}..{post_head}",
                "all_unpushed_count": len(all_unpushed),
            },
            "created_at_utc": now_utc,
            "created_at_et": now_et,
        }
        end_path = os.path.join(args.state_dir, "endorsements.jsonl")
        try:
            existing_bytes = b""
            if os.path.exists(end_path):
                with open(end_path, "rb") as f:
                    existing_bytes = f.read()
            new_bytes = existing_bytes + _canon_json_bytes(end_record)
            _atomic_write_replace(args.state_dir, end_path, new_bytes, prefix="endorsements")
        except Exception as exc:
            reasons.append(f"写入背书 endorsements.jsonl 失败：{type(exc).__name__}: {exc}")
        else:
            # 2. 后归档 RUNNING.json 到 runs/<run_id>.json，然后删除 RUNNING.json 并 fsync 状态目录
            runs_dir = os.path.join(args.state_dir, "runs")
            archive_obj = dict(running_obj)
            archive_obj.update({
                "finished_at_utc": now_utc,
                "finished_at_et": now_et,
                "post_head": post_head,
                "rec_exit_code": args.rec_exit,
                "endorsed_count": len(new_commits),
                "status": "ok",
            })
            try:
                _ensure_private_dir(runs_dir)
                _atomic_write_replace(
                    args.state_dir,
                    os.path.join(runs_dir, f"{run_id}.json"),
                    _pretty_json_bytes(archive_obj),
                    prefix="run_archive",
                )
                os.unlink(os.path.join(args.state_dir, "RUNNING.json"))
                _fsync_dir(args.state_dir)
            except Exception as exc:
                reasons.append(f"归档 RUNNING.json 失败：{type(exc).__name__}: {exc}")
            else:
                print(
                    json.dumps(
                        {
                            "stage": "postcheck",
                            "ok": True,
                            "run_id": run_id,
                            "endorsed_count": len(new_commits),
                            "rec_exit_code": args.rec_exit,
                        },
                        ensure_ascii=False,
                    )
                )
                return EXIT_OK

    # 后检失败：写禁推标记，保留 RUNNING.json
    if os.path.isdir(args.state_dir) and not os.path.islink(args.state_dir):
        try:
            st = os.lstat(args.state_dir)
            if st.st_uid == os.getuid() and stat.S_IMODE(st.st_mode) == 0o700:
                _write_or_append_no_push(
                    args.state_dir,
                    stage="postcheck",
                    reasons=reasons,
                    head=binding["head"] if binding else None,
                    origin_ref=binding["origin_ref"] if binding else None,
                    origin_sha=binding["origin_sha"] if binding else None,
                )
        except OSError:
            pass

    print(
        json.dumps({"stage": "postcheck", "ok": False, "reasons": reasons}, ensure_ascii=False),
        file=sys.stderr,
    )
    return EXIT_GUARD_FAIL


def _read_reviewed_commits(path: str) -> tuple[list[str] | None, str | None]:
    """读取 --reviewed 批准提交清单文件：每行一个 40 位小写十六进制提交号（保留顺序）。"""
    if not os.path.isfile(path):
        return None, f"批准清单文件不存在：{path}"
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except Exception as exc:
        return None, f"读取批准清单文件失败：{type(exc).__name__}: {exc}"
    commits: list[str] = []
    seen: set[str] = set()
    for idx, line in enumerate(lines, 1):
        s = line.strip()
        if not s:
            continue
        if not _is_hex40(s):
            return None, f"批准清单第 {idx} 行不是 40 位小写十六进制提交号：{s!r}"
        if s in seen:
            return None, f"批准清单第 {idx} 行存在重复提交号：{s}"
        seen.add(s)
        commits.append(s)
    return commits, None


def cmd_release(args: argparse.Namespace) -> int:
    """人工解除（固定 4 步，顺序固定，任一步失败即停止，禁推不变）。"""
    operator = (args.by or "").strip()
    ref_path = (args.ref or "").strip()
    reviewed_path = (args.reviewed or "").strip()

    def fail_out(step: str, reasons: list[str]) -> int:
        print(
            json.dumps({"stage": "release", "step": step, "ok": False, "reasons": reasons}, ensure_ascii=False),
            file=sys.stderr,
        )
        return EXIT_GUARD_FAIL

    if not operator:
        return fail_out("args", ["--by 操作人不能为空"])
    if not ref_path or not os.path.isfile(ref_path):
        return fail_out("args", [f"--ref 处置单文件不存在：{ref_path!r}"])
    try:
        ref_sha256 = _sha256_file(ref_path)
    except Exception as exc:
        return fail_out("args", [f"读取处置单文件失败：{type(exc).__name__}: {exc}"])

    reviewed_commits, rev_err = _read_reviewed_commits(reviewed_path)
    if rev_err or reviewed_commits is None:
        return fail_out("args", [rev_err or "批准清单无效"])

    # ---------------- 第 ① 步：两道技术核验 ----------------
    # 核验一：按人工解除矩阵做完整检查
    v1_errors: list[str] = []
    state = _inspect_state_dir(args.state_dir)
    if not state["ok"]:
        v1_errors.extend(state["errors"])

    if not state["no_push_exists"] or state["no_push_obj"] is None or state["no_push_raw"] is None:
        v1_errors.append("禁推标记 NO_PUSH.json 不存在或无效（拒绝重复解除或损坏状态下解除）")

    if state["running_exists"] and (state["running_obj"] is None or state["running_raw"] is None):
        v1_errors.append("残留 RUNNING.json 损坏不可解析")

    cfg, cfg_errs = _load_configs(args.local_config, args.params_config)
    if cfg_errs:
        v1_errors.extend(cfg_errs)

    binding_1: dict[str, Any] | None = None
    unpushed_1: list[str] = []
    wl: PathWhitelist | None = None
    if not cfg_errs:
        wl = PathWhitelist(cfg["site_attest_dir"], cfg["source_exts"], cfg["tsa_names"])
        binding_1 = _check_repo_binding(cfg, args.git_timeout)
        if not binding_1["ok"]:
            v1_errors.extend(binding_1["errors"])

        clean_1, entries_1, clean_err_1 = _check_worktree_clean(cfg["site_dir"], args.git_timeout)
        if clean_err_1:
            v1_errors.append(f"核验一检查工作区失败：{clean_err_1}")
        elif not clean_1:
            v1_errors.append(f"核验一工作区不干净：{len(entries_1)} 项")

        if binding_1["ok"] and binding_1["head"] and binding_1["origin_sha"]:
            try:
                unpushed_1 = _list_commits_topo(cfg["site_dir"], binding_1["origin_ref"], "HEAD", args.git_timeout)
            except GitError as exc:
                v1_errors.append(f"核验一列举未推提交失败：{exc}")
            else:
                if unpushed_1 != reviewed_commits:
                    v1_errors.append(
                        f"核验一当前全部未推提交（{len(unpushed_1)} 个）与 --reviewed 批准清单（{len(reviewed_commits)} 个）不一致"
                    )
                v1_errors.extend(_check_commits_changes(cfg["site_dir"], unpushed_1, wl, args.git_timeout))

    if v1_errors:
        return fail_out("verification_1", v1_errors)

    assert binding_1 is not None and wl is not None
    v1_utc, _ = _now_utc_et()
    verification_1 = {
        "passed": True,
        "range": f"{binding_1['origin_sha']}..{binding_1['head']}",
        "commits": list(unpushed_1),
        "checked_at_utc": v1_utc,
    }

    # 核验二：独立重新执行提交核对、绑定、替换引用与工作区干净检查
    v2_errors: list[str] = []
    binding_2 = _check_repo_binding(cfg, args.git_timeout)
    if not binding_2["ok"]:
        v2_errors.extend(binding_2["errors"])

    clean_2, entries_2, clean_err_2 = _check_worktree_clean(cfg["site_dir"], args.git_timeout)
    if clean_err_2:
        v2_errors.append(f"核验二检查工作区失败：{clean_err_2}")
    elif not clean_2:
        v2_errors.append(f"核验二工作区不干净：{len(entries_2)} 项")

    unpushed_2: list[str] = []
    if binding_2["ok"] and binding_2["head"] and binding_2["origin_sha"]:
        try:
            unpushed_2 = _list_commits_topo(cfg["site_dir"], binding_2["origin_ref"], "HEAD", args.git_timeout)
        except GitError as exc:
            v2_errors.append(f"核验二列举未推提交失败：{exc}")
        else:
            if unpushed_2 != unpushed_1 or unpushed_2 != reviewed_commits:
                v2_errors.append("核验二未推提交范围与核验一或批准清单不一致")
            v2_errors.extend(_check_commits_changes(cfg["site_dir"], unpushed_2, wl, args.git_timeout))

    if v2_errors:
        return fail_out("verification_2", v2_errors)

    v2_utc, _ = _now_utc_et()
    verification_2 = {
        "passed": True,
        "range": f"{binding_2['origin_sha']}..{binding_2['head']}",
        "commits": list(unpushed_2),
        "checked_at_utc": v2_utc,
    }

    # ---------------- 第 ② 步：一次性原子写成解除记录 released/<解除号>.json ----------------
    release_id = f"R-{_stamp_compact_utc()}-{secrets.token_hex(4)}"
    now_utc, now_et = _now_utc_et()

    np_raw: bytes = state["no_push_raw"]
    np_sha = _sha256_bytes(np_raw)
    orig_running_field = None
    run_sha: str | None = None
    if state["running_exists"] and state["running_raw"] is not None:
        run_raw: bytes = state["running_raw"]
        run_sha = _sha256_bytes(run_raw)
        orig_running_field = {
            "sha256": run_sha,
            "raw_b64": base64.b64encode(run_raw).decode("ascii"),
        }

    release_record = {
        "schema": "rec-guard-release/1",
        "release_id": release_id,
        "operator": operator,
        "released_at_utc": now_utc,
        "released_at_et": now_et,
        "ref_path": ref_path,
        "ref_sha256": ref_sha256,
        "head": binding_2["head"],
        "origin_ref": binding_2["origin_ref"],
        "origin_sha": binding_2["origin_sha"],
        "reviewed_commits": list(reviewed_commits),
        "endorsed_commits": list(unpushed_2),
        "original_no_push": {
            "sha256": np_sha,
            "raw_b64": base64.b64encode(np_raw).decode("ascii"),
        },
        "original_running": orig_running_field,
        "verification_1": verification_1,
        "verification_2": verification_2,
    }

    released_dir = os.path.join(args.state_dir, "released")
    release_file_path = os.path.join(released_dir, f"{release_id}.json")
    try:
        _atomic_write_no_overwrite(
            args.state_dir,
            release_file_path,
            _pretty_json_bytes(release_record),
            prefix="release",
        )
    except Exception as exc:
        # 落位前失败或落位后目录 fsync 失败均立即停止，不执行第 ③、④ 步
        return fail_out("write_release_record", [f"写入解除记录失败（停止后续步骤，不删不覆盖现场）：{type(exc).__name__}: {exc}"])

    # ---------------- 第 ③ 步：删除残留 RUNNING.json（如有） ----------------
    if run_sha is not None:
        running_path = os.path.join(args.state_dir, "RUNNING.json")
        try:
            with open(running_path, "rb") as f:
                cur_run_raw = f.read()
        except OSError as exc:
            return fail_out("remove_running", [f"删除前读取 RUNNING.json 失败：{exc}"])
        if _sha256_bytes(cur_run_raw) != run_sha:
            return fail_out("remove_running", ["RUNNING.json 哈希与第 ② 步记录不一致，停止删除"])
        try:
            os.unlink(running_path)
        except OSError as exc:
            return fail_out("remove_running", [f"删除 RUNNING.json 失败：{exc}"])
        try:
            _fsync_dir(args.state_dir)
        except OSError as exc:
            return fail_out("remove_running", [f"删除后目录同步失败（所涉文件：RUNNING.json）：{exc}"])

    # ---------------- 第 ④ 步：最后移走 NO_PUSH.json ----------------
    no_push_path = os.path.join(args.state_dir, "NO_PUSH.json")
    try:
        with open(no_push_path, "rb") as f:
            cur_np_raw = f.read()
    except OSError as exc:
        return fail_out("remove_no_push", [f"删除前读取 NO_PUSH.json 失败：{exc}"])
    if _sha256_bytes(cur_np_raw) != np_sha:
        return fail_out("remove_no_push", ["NO_PUSH.json 哈希与第 ② 步记录不一致（解除期间被追加了新事故），停止并保留标记"])
    try:
        os.unlink(no_push_path)
    except OSError as exc:
        return fail_out("remove_no_push", [f"删除 NO_PUSH.json 失败：{exc}"])
    try:
        _fsync_dir(args.state_dir)
    except OSError as exc:
        return fail_out("remove_no_push", [f"删除后目录同步失败（所涉文件：NO_PUSH.json）：{exc}"])

    print(
        json.dumps(
            {
                "stage": "release",
                "ok": True,
                "release_id": release_id,
                "endorsed_count": len(unpushed_2),
            },
            ensure_ascii=False,
        )
    )
    return EXIT_OK


def cmd_rollback_check(args: argparse.Namespace) -> int:
    """回退前完整只读预检（R5-N03）：严格不创建、不修改、不删除任何文件。"""
    core = _run_readonly_precheck_core(args.state_dir, args.local_config, args.params_config, args.git_timeout)
    if core["ok"]:
        print(
            json.dumps(
                {
                    "stage": "rollback-check",
                    "ok": True,
                    "unpushed_count": len(core["unpushed"]),
                },
                ensure_ascii=False,
            )
        )
        return EXIT_OK
    print(
        json.dumps(
            {
                "stage": "rollback-check",
                "ok": False,
                "reasons": core["reasons"],
            },
            ensure_ascii=False,
        ),
        file=sys.stderr,
    )
    return EXIT_GUARD_FAIL


def cmd_status(args: argparse.Namespace) -> int:
    """只读诊断入口（R5-N01）：如实报告状态目录、RUNNING.json、NO_PUSH.json 与 released/ 正式记录有效性。"""
    state = _inspect_state_dir(args.state_dir)
    released_dir = os.path.join(args.state_dir, "released")
    released_details: list[dict[str, Any]] = []
    if os.path.isdir(released_dir) and not os.path.islink(released_dir):
        for fn in sorted(os.listdir(released_dir)):
            rec, err = _validate_release_record(fn, os.path.join(released_dir, fn))
            released_details.append({
                "file": fn,
                "valid": err is None,
                "release_id": rec["release_id"] if rec else None,
                "endorsed_count": len(rec["endorsed_commits"]) if rec else 0,
                "error": err,
            })

    out = {
        "stage": "status",
        "state_dir": args.state_dir,
        "state_ok": state["ok"],
        "errors": state["errors"],
        "running_exists": state["running_exists"],
        "running_run_id": state["running_obj"]["run_id"] if state["running_obj"] else None,
        "no_push_exists": state["no_push_exists"],
        "no_push_events": len(state["no_push_obj"]["events"]) if state["no_push_obj"] else 0,
        "run_endorsements_count": len(state["run_endorsements"]),
        "released_records": released_details,
        "tmp_entries": state["tmp_entries"],
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return EXIT_OK


# ---------------------------------------------------------------- CLI 入口

def _default_repo_root() -> str:
    return os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))


def build_parser() -> argparse.ArgumentParser:
    root = _default_repo_root()
    default_state = os.environ.get("MW_REC_GUARD_STATE", DEFAULT_STATE_DIR)
    default_local = os.environ.get("MW_REC_GUARD_LOCAL_CONFIG", os.path.join(root, "fwd", "local.json"))
    default_params = os.environ.get("MW_REC_GUARD_PARAMS_CONFIG", os.path.join(root, "fwd", "fwd_params.json"))
    default_timeout = float(os.environ.get("MW_REC_GUARD_GIT_TIMEOUT", str(DEFAULT_GIT_TIMEOUT)))

    p = argparse.ArgumentParser(description="记录器公开克隆发布安全外层守卫（M02）")
    p.add_argument("--state-dir", default=default_state, help="状态目录路径")
    p.add_argument("--local-config", default=default_local, help="只读 fwd/local.json 路径")
    p.add_argument("--params-config", default=default_params, help="只读 fwd/fwd_params.json 路径")
    p.add_argument("--git-timeout", type=float, default=default_timeout, help="单次 git 调用超时秒数")

    sub = p.add_subparsers(dest="cmd", required=True)

    sp_pre = sub.add_parser("precheck", help="日常运行前预检")
    sp_pre.add_argument("--args-summary", default="", help="包装脚本参数摘要")

    sp_post = sub.add_parser("postcheck", help="日常运行后复检")
    sp_post.add_argument("--rec-exit", type=int, default=0, help="记录器退出码")

    sp_rel = sub.add_parser("release", help="人工解除（固定 4 步）")
    sp_rel.add_argument("--by", required=True, help="操作人")
    sp_rel.add_argument("--ref", required=True, help="PM 批准的处置单文件路径")
    sp_rel.add_argument("--reviewed", required=True, help="已核对未推提交清单文件路径")

    sub.add_parser("rollback-check", help="回退前完整只读预检")
    sub.add_parser("status", help="只读状态诊断")

    return p


def main(argv: list[str] | None = None) -> int:
    try:
        parser = build_parser()
        args = parser.parse_args(argv)
        if args.cmd == "precheck":
            return cmd_precheck(args)
        if args.cmd == "postcheck":
            return cmd_postcheck(args)
        if args.cmd == "release":
            return cmd_release(args)
        if args.cmd == "rollback-check":
            return cmd_rollback_check(args)
        if args.cmd == "status":
            return cmd_status(args)
        return EXIT_GUARD_FAIL
    except SystemExit as exc:
        # 参数错误等统一映射为非零（保持 76 作为守卫默认禁推退出码）
        code = exc.code if isinstance(exc.code, int) else EXIT_GUARD_FAIL
        return EXIT_OK if code == 0 else EXIT_GUARD_FAIL
    except BaseException as exc:
        print(
            json.dumps(
                {"stage": "guard", "ok": False, "error": f"未预期异常：{type(exc).__name__}: {exc}"},
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return EXIT_GUARD_FAIL


if __name__ == "__main__":
    sys.exit(main())
