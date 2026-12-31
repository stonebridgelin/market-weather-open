"""T04 附注 D：wx_job 的 history60.json 投影与异常隔离（设计 docs/design/T04_附注D_13单元60日走势图_v3.md 第 3 节、第 7 节第 1 项）。

- 沿用 tests/test_wx_job.py 的合成项目根（替身 wx 包、合成 STORE、合成正式目录），只把替身推理写出的暂存 history.json
  换成本文件控制的内容。不联网，不读真实 STORE，不读 .env。
- 期望值在本文件独立构造（白名单、三键、最后 60 行、源 latest 哈希），不调用被测模块的投影函数来产生期望（CLAUDE.md 第 7 条）。
"""
import datetime as dt
import hashlib
import json
import os
from pathlib import Path

import pytest

import test_wx_job as TW
from test_wx_job import J, UNITS, proj, _inject_synth_marker  # noqa: F401  （fixture）

# 迁移设计 v5 §6.1 / 跨平台静态清单 PM 处置第 3 条：原模块级"非 Windows 跳过"取消；本文件无 Windows 专属用例。

AS_OF = "2026-10-30"           # 替身更新默认追加的日期 = 替身推理的 latest.as_of
BANNED = ["vol20_fc", "vol20_realized_later", "vol_normal", "storm_level", "cold20", "warm20"]
HIST_LINE = '    (site / "history.json").write_text("{}", encoding="utf-8")\n'
HIST_CTL = ('    _h = ctl.get("history_text")\n'
            '    (site / "history.json").write_text("{}" if _h is None else _h, encoding="utf-8")\n')


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def days(end: str, n: int, after: int = 0):
    e = dt.date.fromisoformat(end)
    return [(e - dt.timedelta(days=n - 1 - i)).isoformat() for i in range(n + after)]


def mk_hist(n=80, after=2, as_of=AS_OF, short=None):
    """wx-history/1 结构（同 wx.compute）：每单元 date / close / temp 三数组 + 禁止发布字段；as_of 之后另有 after 行。"""
    units = {}
    for k, u in enumerate(UNITS):
        m = (short or {}).get(u, n)
        d = days(as_of, m, after)
        units[u] = dict(date=d, close=[round(100 + k + i * 0.5, 2) for i in range(len(d))],
                        temp=[((i + k) % 9) - 4 for i in range(len(d))],
                        **{b: [0.123] * len(d) for b in BANNED})
    return {"schema": "wx-history/1", "as_of": as_of, "units": units}


def setup(p, hist):
    """把替身推理改为写出给定的暂存 history.json（字符串原样写出）。"""
    src = (p.wx / "compute.py").read_text(encoding="utf-8")
    assert src.count(HIST_LINE) == 1
    (p.wx / "compute.py").write_text(src.replace(HIST_LINE, HIST_CTL), encoding="utf-8")
    text = hist if isinstance(hist, str) else json.dumps(hist, ensure_ascii=False)
    p.set_control(compute={"history_text": text})


def rows_of(p, rid=None):
    rid = rid or p.last_run().name
    return p.rows_for(rid)


def h60_rows(p):
    return [r for r in rows_of(p) if r["step"] == "history60"]


def assert_isolated_alarm(p, code, before_h60=None):
    """§3 异常隔离：退出码 0、只记 history60 / alarm、旁注照常写出、done ok；history60.json 不变。"""
    assert code == J.EXIT_OK
    hs = h60_rows(p)
    assert [r["result"] for r in hs] == ["alarm"], hs
    rows = rows_of(p)
    assert [r["step"] for r in rows if r["result"] == "alarm"] == ["history60"]
    assert rows[-1]["step"] == "done" and rows[-1]["result"] == "ok"
    meta = json.loads((p.site / "latest.meta.json").read_text(encoding="utf-8"))
    assert meta["status"] == "complete" and meta["latest_sha256"] == sha((p.site / "latest.json").read_bytes())
    f = p.site / "history60.json"
    assert (f.read_bytes() if f.exists() else None) == before_h60
    assert not [x for x in p.site.iterdir() if x.name.endswith(".tmp")]
    return hs[0]["detail"]


# ================================================================ 正常投影
def test_h60_whitelist_rows_and_as_of(proj):
    """§3：行对象恰 3 键、每单元取 date ≤ as_of 的最后 60 行、as_of 与 latest 一致、source_latest_sha256 为提升后
    latest.json 的原字节 SHA；被禁字段注入暂存 history 后不进入输出（负对照：源中确有）。"""
    hist = mk_hist()
    setup(proj, hist)
    assert proj.run() == J.EXIT_OK
    staged = json.loads((proj.last_run() / "staging" / "data" / "history.json").read_text(encoding="utf-8"))
    assert all(b in staged["units"]["SPY"] for b in BANNED)                   # 负对照前提
    raw = (proj.site / "history60.json").read_bytes()
    h = json.loads(raw)
    assert set(h) == {"schema", "as_of", "source_latest_sha256", "units"}
    assert h["schema"] == "wx-history60/1" and h["as_of"] == AS_OF
    assert h["source_latest_sha256"] == sha((proj.site / "latest.json").read_bytes())
    assert json.loads((proj.site / "latest.json").read_text(encoding="utf-8"))["as_of"] == AS_OF
    assert list(h["units"]) == UNITS
    for u in UNITS:
        src = hist["units"][u]
        want = [{"date": d, "close": c, "temp": t} for d, c, t in zip(src["date"], src["close"], src["temp"]) if d <= AS_OF][-60:]
        assert h["units"][u] == want
        assert len(want) == 60 and want[-1]["date"] == AS_OF
        assert all(set(r) == {"date", "close", "temp"} for r in h["units"][u])
    for b in BANNED:
        assert b.encode() not in raw
    assert [r["result"] for r in h60_rows(proj)] == ["ok"]
    assert sha(raw) in h60_rows(proj)[0]["detail"]
    steps = [r["step"] for r in rows_of(proj)]
    assert steps.index("promote") < steps.index("history60") < steps.index("meta")       # 写入顺序


def test_h60_short_series_not_padded_and_nulls_kept(proj):
    """§3、§5 S01：不足 60 行不补齐；空序列保留为空列表；null 原样保留（不插值、不当 0）。"""
    hist = mk_hist(short={"XLU": 7, "XLB": 0})
    for k in ("date", "close", "temp", *BANNED):                             # SPY 去掉 as_of 之后的两行
        hist["units"]["SPY"][k] = hist["units"]["SPY"][k][:-2]
    hist["units"]["SPY"]["close"][-1] = None
    hist["units"]["SPY"]["temp"][-5] = None
    setup(proj, hist)
    assert proj.run() == J.EXIT_OK
    h = json.loads((proj.site / "history60.json").read_text(encoding="utf-8"))
    assert len(h["units"]["XLU"]) == 7 and h["units"]["XLB"] == []
    assert h["units"]["SPY"][-1] == {"date": AS_OF, "close": None, "temp": hist["units"]["SPY"]["temp"][-1]}
    assert h["units"]["SPY"][-5]["temp"] is None


# ================================================================ 源核对负例：失败只记 alarm，旁注照常
def _drop(h, u, k):
    del h["units"][u][k]


NEG = {
    "三数组不等长": lambda h: h["units"]["QQQ"]["temp"].pop(),
    "源 as_of 错配": lambda h: h.update(as_of="2026-10-29"),
    "重复日期": lambda h: h["units"]["IWM"]["date"].__setitem__(5, h["units"]["IWM"]["date"][4]),
    "乱序日期": lambda h: h["units"]["IWM"]["date"].reverse(),
    "非法日期": lambda h: h["units"]["IWM"]["date"].__setitem__(0, "2026-02-30"),
    "字段缺失": lambda h: _drop(h, "SMH", "close"),
    "单元缺失": lambda h: h["units"].pop("XLB"),
    "多出单元": lambda h: h["units"].__setitem__("XLRE", h["units"]["XLB"]),
    "schema 不符": lambda h: h.update(schema="wx-history/2"),
    "temp 越界": lambda h: h["units"]["XLF"]["temp"].__setitem__(3, 5),
    "temp 为布尔": lambda h: h["units"]["XLF"]["temp"].__setitem__(3, True),
    "close 非正": lambda h: h["units"]["XLF"]["close"].__setitem__(3, 0),
    "close 为字符串": lambda h: h["units"]["XLF"]["close"].__setitem__(3, "100"),
}


@pytest.mark.parametrize("case", list(NEG))
def test_h60_source_negative_only_alarm(proj, case):
    """§3 I01 / §7.1：三数组不等长、源 as_of 错配、重复 / 乱序日期、字段缺失、单元缺失等 → 失败，只记 history60 / alarm，
    latest.meta.json 照常写出，sectors 资格（旁注）不受影响。"""
    hist = mk_hist()
    NEG[case](hist)
    setup(proj, hist)
    assert_isolated_alarm(proj, proj.run())


@pytest.mark.parametrize("text", ["{}", "", "not json", '{"schema": "wx-history/1", "as_of": "2026-10-30", "units": NaN}'])
def test_h60_source_unparseable_only_alarm(proj, text):
    """原有替身写出的 "{}"、空文件、非 JSON、非标准常量 → 只记 alarm。"""
    setup(proj, text)
    assert_isolated_alarm(proj, proj.run())


def test_h60_failure_keeps_existing_file(proj):
    """§3：只处理本函数自己的临时文件，不动已有 history60.json（失败时保留上一轮内容，由生成器按 as_of 判不可用）。"""
    setup(proj, mk_hist())
    assert proj.run() == J.EXIT_OK
    old = (proj.site / "history60.json").read_bytes()
    # 第二轮：latest 前进到 10-31，暂存 history 仍是 10-30 → 源 as_of 错配 → 失败；已有 history60.json 原样保留
    proj.set_control(update={"date": "2026-10-31"}, compute={"history_text": json.dumps(mk_hist(as_of=AS_OF))})
    assert_isolated_alarm(proj, proj.run(), before_h60=old)
    assert json.loads((proj.site / "latest.json").read_text(encoding="utf-8"))["as_of"] == "2026-10-31"


def test_h60_missing_staged_history_only_alarm(proj, monkeypatch):
    """暂存 history.json 读取抛 OSError → 只记 alarm。"""
    setup(proj, mk_hist())
    real = Path.read_bytes

    def rb(self):
        if self.name == "history.json":
            raise OSError("测试注入：读暂存 history.json 失败")
        return real(self)
    monkeypatch.setattr(Path, "read_bytes", rb)
    d = assert_isolated_alarm(proj, proj.run())
    assert "OSError" in d


# ================================================================ 写入失败与二次异常（§3 I02）
def _fail_write_after_tmp(tmp, data):
    tmp.write_bytes(data[:10])                                              # 留下自己的残留临时文件
    raise OSError("测试注入：写 history60 临时文件失败")


def test_h60_write_oserror_cleans_tmp(proj, monkeypatch):
    """写入抛 OSError → 清理本函数自己的 .tmp，只记 alarm，旁注照常。"""
    setup(proj, mk_hist())
    monkeypatch.setattr(J, "_h60_write_tmp", _fail_write_after_tmp)
    d = assert_isolated_alarm(proj, proj.run())
    assert "OSError" in d and "清理失败" not in d


def test_h60_replace_oserror_only_alarm(proj, monkeypatch):
    """原子替换抛 OSError → 只记 alarm，临时文件清理，已有文件不变。"""
    setup(proj, mk_hist())
    real = os.replace

    def rep(a, b):
        if str(b).endswith("history60.json"):
            raise OSError("测试注入：替换失败")
        return real(a, b)
    monkeypatch.setattr(J.os, "replace", rep)
    assert_isolated_alarm(proj, proj.run())


def test_h60_write_fail_and_cleanup_fail_meta_still_called(proj, monkeypatch):
    """双重失败①：走势写入失败 + 临时文件清理失败 → 二次异常不逃逸，旁注步骤仍被调用。"""
    setup(proj, mk_hist())
    monkeypatch.setattr(J, "_h60_write_tmp", _fail_write_after_tmp)
    real_unlink = Path.unlink

    def unlink(self, *a, **k):
        if ".h60-" in self.name:
            raise PermissionError("测试注入：清理失败")
        return real_unlink(self, *a, **k)
    monkeypatch.setattr(Path, "unlink", unlink)
    called = []
    real_meta = J._write_meta
    monkeypatch.setattr(J, "_write_meta", lambda *a: (called.append(1), real_meta(*a)))
    code = proj.run()
    assert called == [1] and code == J.EXIT_OK
    d = [r for r in h60_rows(proj)][0]
    assert d["result"] == "alarm" and "临时文件清理失败：PermissionError" in d["detail"]
    for t in proj.site.glob("*.tmp"):                                       # 清理残留，便于删除临时目录
        real_unlink(t)


def test_h60_failure_and_alarm_log_failure_falls_back_to_stderr(proj, monkeypatch, capfd):
    """双重失败②：走势失败 + 报警日志（runs.csv）写入失败 → 不逃逸，退回脱敏的标准错误；旁注步骤仍被调用。"""
    mark = TW.SYNTH_HOST_MARK
    setup(proj, mk_hist())

    def boom_write(tmp, data):
        raise OSError(f"测试注入：含密钥 {mark}")
    monkeypatch.setattr(J, "_h60_write_tmp", boom_write)
    real_record = J.Ctx.record

    def record(self, step, result, detail=""):
        if step == "history60":
            raise OSError("测试注入：runs.csv 写入失败")
        return real_record(self, step, result, detail)
    monkeypatch.setattr(J.Ctx, "record", record)
    called = []
    real_meta = J._write_meta
    monkeypatch.setattr(J, "_write_meta", lambda *a: (called.append(1), real_meta(*a)))
    assert proj.run() == J.EXIT_OK and called == [1]
    err = capfd.readouterr().err
    assert "history60.json 未更新" in err and "runs.csv 写入失败：OSError" in err
    assert mark not in err and "<env:WXJOB_TEST_SYNTH_API_KEY>" in err
    assert (proj.site / "latest.meta.json").exists()
    assert not h60_rows(proj)


def test_h60_alarm_detail_redacted(proj, monkeypatch):
    """经 Ctx.redact：报警内容中的密钥值被替换为变量名。"""
    mark = TW.SYNTH_HOST_MARK
    setup(proj, mk_hist())

    def boom_write(tmp, data):
        raise OSError(f"含密钥 {mark}")
    monkeypatch.setattr(J, "_h60_write_tmp", boom_write)
    d = assert_isolated_alarm(proj, proj.run())
    assert mark not in d and "<env:WXJOB_TEST_SYNTH_API_KEY>" in d


def test_h60_keyboard_interrupt_propagates(proj, monkeypatch):
    """§3：键盘中断等非 Exception 照原规则传播（不承诺中断后旁注写出）。"""
    setup(proj, mk_hist())

    def ki(*a, **k):
        raise KeyboardInterrupt("测试注入中断")
    monkeypatch.setattr(J, "history60_project", ki)
    with pytest.raises(KeyboardInterrupt):
        proj.run()


def test_h60_meta_keys_unchanged(proj):
    """§3：写入顺序加入 history60.json 后，旁注仍为原 7 键。"""
    setup(proj, mk_hist())
    assert proj.run() == J.EXIT_OK
    meta = json.loads((proj.site / "latest.meta.json").read_text(encoding="utf-8"))
    assert set(meta) == {"schema", "run_id", "status", "latest_sha256", "params_sha256", "code_sha256", "log_appended_rows"}


# ================================================================ R1 修补 I03：临时文件阶段核验、os.replace 为提交点
def test_r1_i03_tmp_verify_failure_keeps_formal_bytes(proj, monkeypatch):
    """临时文件核验失败（提交点之前）→ 正式 history60.json 原字节不变，报"未更新"，临时文件清理，旁注照常。"""
    setup(proj, mk_hist())
    assert proj.run() == J.EXIT_OK
    old = (proj.site / "history60.json").read_bytes()
    proj.set_control(update={"date": "2026-10-31"}, compute={"history_text": json.dumps(mk_hist(as_of="2026-10-31"))})
    monkeypatch.setattr(J, "_h60_read_tmp", lambda tmp: b"corrupted")
    d = assert_isolated_alarm(proj, proj.run(), before_h60=old)
    assert d.startswith("history60.json 未更新") and "临时文件字节核验失败" in d


def test_r1_i03_success_log_failure_after_commit(proj, monkeypatch):
    """替换成功后成功记录写入失败（提交点之后）→ 正式文件为新字节，报"已更新但……"，不写"未更新"，旁注照常。"""
    setup(proj, mk_hist())
    real = J.Ctx.record

    def record(self, step, result, detail=""):
        if step == "history60" and result == "ok":
            raise OSError("测试注入：成功记录写入失败")
        return real(self, step, result, detail)
    monkeypatch.setattr(J.Ctx, "record", record)
    called = []
    real_meta = J._write_meta
    monkeypatch.setattr(J, "_write_meta", lambda *a: (called.append(1), real_meta(*a)))
    assert proj.run() == J.EXIT_OK and called == [1]
    raw = (proj.site / "history60.json").read_bytes()
    h = json.loads(raw)
    assert h["as_of"] == AS_OF and h["source_latest_sha256"] == sha((proj.site / "latest.json").read_bytes())
    hs = h60_rows(proj)
    assert [r["result"] for r in hs] == ["alarm"]
    d = hs[0]["detail"]
    assert d.startswith(f"history60.json 已更新（SHA-256 {sha(raw)}），但成功记录写入失败") and "未更新" not in d
    assert (proj.site / "latest.meta.json").exists()
    assert not list(proj.site.glob("*.tmp"))


def test_r1_i03_success_log_and_alarm_log_both_fail(proj, monkeypatch, capfd):
    """提交点之后成功记录与报警记录都写不进 → 不逃逸，标准错误报"已更新但……"，旁注照常。"""
    setup(proj, mk_hist())
    real = J.Ctx.record

    def record(self, step, result, detail=""):
        if step == "history60":
            raise OSError("测试注入：runs.csv 写入失败")
        return real(self, step, result, detail)
    monkeypatch.setattr(J.Ctx, "record", record)
    assert proj.run() == J.EXIT_OK
    err = capfd.readouterr().err
    assert "history60.json 已更新" in err and "未更新" not in err
    assert json.loads((proj.site / "history60.json").read_text(encoding="utf-8"))["as_of"] == AS_OF
    assert (proj.site / "latest.meta.json").exists()
