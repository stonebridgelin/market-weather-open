"""W′ 测试用合成世界（不联网）：合成种子与逐日首次取值、合成记录器载荷、合成 TSA、合成公开仓库。"""
from __future__ import annotations
import copy, datetime as dt, json, os, shutil, subprocess
import numpy as np
import pandas as pd

from fwd import canon, config as CF, payload as PL, tsa as TS
from fwd.cal import Calendar, master_calendar
from fwd.compute import compute_frame
from fwd.config import Env
from fwd.tests.tsa_factory import CA, TSA
from fwd.timeutil import ET, FakeClock, at_et, iso

from wprime import constants as K
from wprime.calc import Ctx

SEED_START = "2025-01-02"
END = "2027-03-31"


def ensure_git(monkeypatch):
    if shutil.which("git") is None and os.path.isdir(r"C:\Execute\Git\bin"):
        monkeypatch.setenv("PATH", r"C:\Execute\Git\bin" + os.pathsep + os.environ.get("PATH", ""))


class FakeStore:
    """与 fwd.store.Store 相同的接口子集：seed、obs(name, upto)。seed_end 之后每个观测日的值在
    `avail[name][date]` 时刻首次取得（首次取值为准）。"""

    def __init__(self, seed: dict, after: dict, avail: dict, seed_end: str):
        self.seed = seed
        self.after = after          # name -> Series（seed_end 之后的真值）
        self.avail = avail          # name -> {Timestamp: 首次取得时刻}
        self.seed_end = pd.Timestamp(seed_end)

    def obs(self, name, upto=None):
        a = self.after[name]
        keep = [d for d in a.index if upto is None or self.avail[name][d] <= upto]
        return pd.concat([self.seed[name], a.loc[keep]]).sort_index()


def oas_path(days: pd.DatetimeIndex) -> pd.Series:
    """平稳 → 2026-11 起明显反弹（使 G2 亮）→ 回落。"""
    v = np.full(len(days), 3.00)
    for i, d in enumerate(days):
        if d >= pd.Timestamp("2026-10-20"):
            k = min((d - pd.Timestamp("2026-10-20")).days, 40)
            v[i] = 3.00 + 0.016 * k
        if d >= pd.Timestamp("2026-12-15"):
            v[i] = 3.30
    w = 0.01 * np.sin(np.arange(len(days)) / 3.0)
    return pd.Series(np.round(v + w, 2), index=days)


class World:
    def __init__(self, tmp, cal: Calendar | None = None):
        self.P = CF.load_params()
        self.engine, run_mod = CF.import_engine(self.P)
        self.RP = run_mod.PARAMS
        self.cal = cal or Calendar.load()
        days = self.cal.sessions(SEED_START, END)
        r = np.random.default_rng(11)
        spx = pd.Series(5000 * np.exp(np.cumsum(r.normal(0.0003, 0.008, len(days)))), index=days).round(2)
        vix = pd.Series(np.clip(16 + np.cumsum(r.normal(0, 0.5, len(days))), 10, 60), index=days).round(2)
        oas = oas_path(days)
        se = pd.Timestamp(self.P["seed_end"])
        self.truth = dict(spx=spx, vix=vix, oas=oas)
        seed = {k: v[v.index <= se] for k, v in self.truth.items()}
        after = {k: v[v.index > se] for k, v in self.truth.items()}
        avail = {}
        for k, s in after.items():
            m = {}
            for d in s.index:
                if k == "oas":                                        # OAS 次一交易日上午才发布
                    m[d] = at_et(self.cal.next_after(d).date(), "08:00:00")
                else:
                    m[d] = at_et(d.date(), "16:30:00")
            avail[k] = m
        self.store = FakeStore(seed, after, avail, self.P["seed_end"])
        self.fwd_dir = os.path.join(str(tmp), "forward")
        os.makedirs(self.fwd_dir, exist_ok=True)
        self.wdir = os.path.join(self.fwd_dir, "wprime")
        self.env = Env(params=self.P, data_dir=self.fwd_dir)
        # 合成 TSA 与信任根（服务名同记录器登记）
        self.ca = CA()
        self.tsa = TSA(self.ca)
        self.roots = {s["name"]: [self.ca.cert] for s in self.P["tsa"]}
        self.inter = {s["name"]: [] for s in self.P["tsa"]}
        self.gen_shift = dt.timedelta(0)      # 令牌 genTime 相对当前时钟的偏移（测试截止后才取得）
        self.clock = None
        self.site = None
        self.token_dir = os.path.join(str(tmp), "suppA_tokens")

    def ctx(self) -> Ctx:
        return Ctx(P=self.P, engine=self.engine, RP=self.RP, store=self.store, cal=self.cal)

    # ------------------------------------------------ 记录器载荷
    def payload(self, date: str, frozen_at: dt.datetime | None = None, is_backfill=False, L4_override=None,
                override: dict | None = None) -> dict:
        frozen_at = frozen_at or at_et(date, "18:05:30")
        master = master_calendar(self.store.seed["spx"].index, self.cal, self.P["seed_end"], date)
        df = compute_frame(self.engine, self.RP, master, self.store.obs("spx", frozen_at),
                           self.store.obs("vix", frozen_at), self.store.obs("oas", frozen_at))
        r = df.loc[pd.Timestamp(date)]
        L = {k: canon.flag(r[k]) for k in ["L1", "L2", "L3", "L4", "L5"]}
        if L4_override is not None:
            L["L4"] = L4_override
        L.update(override or {})
        inputs = {n: dict(source=n, snapshot_sha256=("%064x" % (abs(hash((n, date))) % (1 << 200))),
                          snapshot_file=f"{date}/{n}.csv", received_at=iso(frozen_at), observation_date=date)
                  for n in ("spx", "vix", "oas")}
        return dict(schema=PL.SCHEMA, date=date, is_backfill=is_backfill, inputs=inputs,
                    snapshot_frozen_at=iso(frozen_at), computed_at=iso(frozen_at), run_started_at=iso(frozen_at),
                    late_start=False, clock_check=None, spx_close=canon.num(r["C"]), **L,
                    n_available=int(r["A"]), n_lit=None if pd.isna(r["n"]) else int(r["n"]), W=canon.flag(r["W"]),
                    W3=canon.flag(r["W3"]), S1=canon.flag(r["S1"]),
                    code=dict(recorder_sha256="r" * 64, engine_sha256=self.P["engine_sha256"], closures_sha256=None,
                              params_sha256="p" * 64, rwarn_params_sha256=self.P["rwarn_params_sha256"]))

    def add_payload(self, date: str, **kw) -> str:
        prev, _, _ = PL.tail(self.fwd_dir, self.P["chain_genesis"])
        p = self.payload(date, **kw)
        p["prev_payload_hash"] = prev
        h, _ = PL.append(self.fwd_dir, p, self.P["chain_genesis"])
        return h

    # ------------------------------------------------ TSA
    def post(self, url, req, timeout):
        return 200, {}, self.tsa.respond(req, gen_time=self.clock.now() + self.gen_shift)

    def make_supplement_token(self, digest_hex: str = K.SUPPLEMENT_A_SHA256, when: dt.datetime | None = None):
        c = FakeClock(when or dt.datetime(2026, 11, 11, 23, 0, tzinfo=dt.timezone.utc))
        old = self.clock
        self.clock = c
        TS.acquire(bytes.fromhex(digest_hex), self.P["tsa"][:1], self.roots, self.inter,
                   c.now() + dt.timedelta(days=1), self.token_dir, c, post=self.post, fetch=lambda u, t: b"",
                   log=lambda m: None)
        self.clock = old

    # ------------------------------------------------ 公开仓库
    def make_site(self, tmp):
        self.site = os.path.join(str(tmp), "site")
        os.makedirs(os.path.join(self.site, "attest"), exist_ok=True)
        g = lambda *a: subprocess.run(["git", "-C", self.site, *a], capture_output=True, check=True)
        g("init", "-q", "-b", "main")
        g("config", "user.email", "fixture"); g("config", "user.name", "t")
        # 审查修复 R1 B01：W′ 公开历史只认登记的网站仓库地址（只设地址，测试从不取回或推送）
        g("remote", "add", "origin", K.WEB_REPO_URL)
        with open(os.path.join(self.site, "attest", "day_list.csv"), "w", encoding="utf-8", newline="") as f:
            f.write("date,attest_hash,payload_hash,chain_tail,n_lines\n")
        g("add", "-A"); g("commit", "-q", "-m", "init")
        return self.site

    def site_commit(self, files: dict, msg="c", remove=()):
        g = lambda *a: subprocess.run(["git", "-C", self.site, *a], capture_output=True, check=True)
        for rel, b in files.items():
            p = os.path.join(self.site, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "wb") as f:
                f.write(b)
        for rel in remove:
            os.remove(os.path.join(self.site, rel))
        g("add", "-A"); g("commit", "-q", "-m", msg, "--allow-empty")

    # ------------------------------------------------ 运行
    def run(self, when: dt.datetime, **kw):
        from wprime.daily import run_daily
        self.clock = FakeClock(when)
        args = dict(wdir=self.wdir, clock=self.clock, ctx=self.ctx(), trust=(self.roots, self.inter), compromised={},
                    tsa_post=self.post, crl_fetch=lambda u, t: b"", site_dir=self.site, site_ref="main",
                    fetch_site=False, token_dir=self.token_dir, echo=False)
        args.update(kw)
        return run_daily(self.env, **args)
