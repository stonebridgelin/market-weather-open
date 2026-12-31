"""S19 AI 每日分析：资料包、调用与保存（任务卡 V1.5 验收 A1–A7、A9、A10、A12–A14、A16–A20 中 ai 一侧）。

接口一律用本机假服务；行情全部是合成数值；不读取任何真实密钥。
"""
import argparse
import datetime as dt
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from ai import __main__ as cli
from ai import calc, client, output, package
from ai.common import ET, ROOT, Calendar, Stop, next_week_friday

CAL = Calendar.load()
SPLIT = "2026-11-12"
KEY = "sk-test-FAKE-key-0000000000"
URL_A, URL_B = "https://example.com/a", "https://example.org/b"
D1, D2, D3 = "2026-12-15", "2026-12-16", "2026-12-17"


def sessions(target, count):
    i = CAL.days.index(target)
    return CAL.days[i - count + 1: i + 1]


def put(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")


class Env:
    """一份合成的网站数据、公开载荷、密钥与配置。"""

    def __init__(self, root, target=D2):
        self.root = Path(root)
        self.source = self.root / "site"
        self.data = self.root / "ai_site"
        self.payload = self.root / "payloads.jsonl"
        self.key = self.root / "key"
        self.config = self.root / "ai_local.json"
        self.key.write_text(KEY + "\n")
        self.key.chmod(0o600)
        self.cfg = dict(source_dir=str(self.source), payload_file=str(self.payload), data_dir=str(self.data),
                        key_file=str(self.key), model="claude-sonnet-5-6")
        put(self.config, dict(self.cfg, enabled=True))
        self.site(target)

    def site(self, target, lamp=None, history_lamp=None, spx=None, drop=(), sector_dates=None, trend=None):
        days = sessions(target, 320)
        closes = {d: 6000.0 + i for i, d in enumerate(CAL.days[CAL.days.index("2025-01-02"):])}
        closes = {d: closes[d] for d in days}
        closes.update(spx or {})
        version = "v-" + target
        history, rows, backtest = [], [], []
        for d in days:
            flags = dict(red_display=0, red_off_streak=0, w_prime=0, g2=0, n_prime=0)
            flags.update((lamp or {}).get(d, {}))
            if d >= SPLIT:
                if d in drop:
                    continue
                history.append(dict(dict(date=d, spx_close=closes[d], L1=0, L2=0, L3=0), **(history_lamp or {}).get(d, {})))
                rows.append(dict(date=d, **flags))
            elif d not in drop:
                backtest.append(dict(date=d, spx_close=closes[d], **flags))
        data = self.source / "data"
        put(data / "latest.json", dict(version=version, row=history[-1]))
        put(data / "history.json", dict(version=version, rows=history))
        put(data / "build.json", dict(version=version, trend_display=trend is not None))
        put(data / "wprime_display.json", dict(version=version, forward_start=SPLIT, rows=rows,
                                              backtest_rows=backtest))
        if trend is not None:
            put(data / "trend_r.json", dict(version=version, rows=trend))
        p = CAL.prev(target)
        units = [dict(unit=u, name="名-" + u, date=(sector_dates or {}).get(u, target), ret_22d=0.01,
                      pct_vs_ma50=0.02, pct_vs_ma200=0.03, temp_score=1, temp_change_5d=-1) for u in package.ORDER]
        put(data / "sectors.json", dict(available=True, as_of=target, source_sha256="s", units=units))
        put(data / "sectors_history.json", dict(available=True, as_of=target, latest_sha256="s", units={
            u: [dict(date=p, close=100.0), dict(date=target, close=101.0)] for u in package.ORDER}))
        self.payload_lines(target)

    def payload_lines(self, target, vix=15.0, oas=3.5, skip=()):
        lines = []
        for d in CAL.between("2026-12-01", target):
            lines.append(json.dumps(dict(date=d, vix_avail=None if d in skip else vix, oas_avail=oas, inputs=dict(
                vix=dict(observation_date=d), oas=dict(observation_date=CAL.prev(d))))))
        self.payload.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def args(self, **over):
        return argparse.Namespace(**dict(dict(config=str(self.config), trial=False, retry=False), **over))

    def at(self, date=None, hhmm="17:00"):
        date = date or json.loads((self.source / "data" / "latest.json").read_text())["row"]["date"]
        return dt.datetime.combine(dt.date.fromisoformat(date), dt.time.fromisoformat(hhmm), ET)

    def prepare(self, now=None, **args):
        return code_of(cli.prepare, self.cfg, self.args(**args), now or self.at())

    def analyze(self, now=None, sleep=None, **args):
        return code_of(cli.analyze, self.cfg, self.args(**args), now or self.at(), sleep or (lambda s: None))

    def read(self, kind, date):
        return json.loads((self.data / kind / f"{date}.json").read_text(encoding="utf-8"))

    def has(self, kind, date):
        return (self.data / kind / f"{date}.json").exists()

    def files(self):
        return [p for p in self.data.rglob("*") if p.is_file()]

    def package(self, date=D2):
        return package.build(self.cfg, CAL, self.data, date)


def code_of(fn, *args):
    try:
        fn(*args)
        return 0
    except Stop as e:
        cli.log(str(e))
        return e.code


# ---------------------------------------------------------------- 本机假接口
class FakeAPI:
    """script 中每项：(状态, 响应) 或接受请求对象、返回同样二元组的函数；返回 None 表示直接断开。"""

    def __init__(self):
        self.script, self.requests = [], []
        api = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers["content-length"]))
                request = dict(headers={k.lower(): v for k, v in self.headers.items()}, body=json.loads(body),
                               raw=body.decode("utf-8"), path=self.path)
                api.requests.append(request)
                item = api.script.pop(0) if api.script else (500, {})
                if callable(item):
                    item = item(request)
                if item is None:
                    self.close_connection = True
                    return
                status, data = item
                if not isinstance(data, bytes):
                    data = json.dumps(data, ensure_ascii=False).encode("utf-8")
                try:
                    self.send_response(status)
                    self.send_header("content-length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except OSError:
                    pass

        self.server = ThreadingHTTPServer(("localhost", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def api(monkeypatch):
    fake = FakeAPI()
    monkeypatch.setattr(client, "ENDPOINT", ("http", "localhost", fake.server.server_address[1], "/v1/messages"))
    yield fake
    fake.server.shutdown()
    fake.server.server_close()


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def answer(date=D2, **over):
    nxt = CAL.shift(date, 1)
    body = dict(
        one_line=f"{date} 变化不大", environment="没有明显变化",
        risk_view=dict(level="中性", reasons=["理由"], wrong_if=["条件"]),
        drivers=[dict(text="消息 [网上]", source_ids=["S1"])],
        changes=[dict(topic="波动", direction="持平", text="变化")],
        web_quotes=[dict(name="原油", value="70", change=None, date=date, source_ids=["S1"])],
        review=[],
        watch=[dict(text="VIX 是否高于 20", item="VIX", op=">", threshold=20, mode="期间任一天",
                    start_date=nxt, due_date=CAL.shift(date, 3))],
        events=[dict(date=nxt, time_et="10:00", name="数据发布", source_ids=["S1"])],
        sources=[dict(id="S1", title="来源", url=URL_A)],
        gaps=[],
    )
    body.update(over)
    return body


def search_block(*urls):
    return dict(type="web_search_tool_result", tool_use_id="t",
                content=[dict(type="web_search_result", url=u, title="t", encrypted_content="x") for u in urls])


def reply(*content, stop="tool_use", **extra):
    return 200, dict(dict(content=list(content), stop_reason=stop, usage=dict(
        input_tokens=10, output_tokens=5, server_tool_use=dict(web_search_requests=1))), **extra)


def submit(body):
    return dict(type="tool_use", id="u", name="submit_analysis", input=body)


def good(date=D2, urls=(URL_A,), **over):
    return reply(search_block(*urls), submit(answer(date, **over)))


def run_day(env, api, date, **over):
    env.site(date)
    api.script.append(good(date, **over))
    assert env.prepare() == 0 and env.analyze() == 0
    return env.read("days", date)


# ---------------------------------------------------------------- A1
def test_A1_normal_day_with_search_and_pause_turn(env, api):
    first = run_day(env, api, D1)
    env.site(D2)
    paused = [dict(type="thinking", thinking="", signature="sig"), search_block(URL_A)]
    api.script += [reply(*paused, stop="pause_turn"), reply(submit(answer(D2)))]
    assert env.prepare() == 0 and env.analyze() == 0

    one, two = api.requests[1], api.requests[2]
    assert one["path"] == "/v1/messages"
    assert one["headers"]["x-api-key"] == KEY and one["headers"]["anthropic-version"] == "2023-06-01"
    assert set(one["body"]) == {"model", "max_tokens", "messages", "tools"}
    assert one["body"]["model"] == "claude-sonnet-5-6" and one["body"]["max_tokens"] == 32000
    assert one["body"]["tools"][0] == {"type": "web_search_20250305", "name": "web_search", "max_uses": 10}
    assert one["body"]["tools"][1]["name"] == "submit_analysis"
    message = one["body"]["messages"][0]["content"]
    assert f"系统最新记录日 {D2}" in message and first["one_line"] in message and "{" not in message
    assert two["body"]["messages"][1] == dict(role="assistant", content=paused)

    day = env.read("days", D2)
    assert day["sources"] == [dict(id="S1", title="来源", url=URL_A)]  # 来源只出现在第一轮也算
    assert day["prev_ai"] == dict(date=D1, is_previous_session=True, one_line=first["one_line"],
                                  risk_view=first["risk_view"])
    assert day["system"]["record_date"] == D2 and day["watch"][0]["id"] == f"{D2}-1"
    assert day["package_sha256"] == env.read("attempts", D2)["package_sha256"]
    assert env.read("attempts", D2)["result"] == "ok" and len(env.read("raw", D2)["responses"]) == 2


# ---------------------------------------------------------------- A2
def test_A2_same_day_retrigger_makes_no_second_request(env, api):
    run_day(env, api, D2)
    assert env.prepare() == 0 and env.analyze() == 0 and env.analyze(retry=True) == 0
    assert len(api.requests) == 1


def test_A2_concurrent_and_retry_during_request_and_429_wait(env, api):
    assert env.prepare() == 0
    seen = []

    def busy(request):
        seen.append((env.analyze(), env.analyze(retry=True)))
        return good()

    def during_wait(seconds):
        assert env.has("attempts", D2)  # 重试期间不删登记
        seen.append((env.analyze(), env.analyze(retry=True)))

    api.script += [(429, {}), busy]
    assert env.analyze(sleep=during_wait) == 0
    assert seen == [(1, 1), (1, 1)] and len(api.requests) == 2


# ---------------------------------------------------------------- A3
def check_failure(env, api, script, requests, kept, sleeps=0):
    assert env.prepare() == 0
    api.script += script
    waits = []
    assert env.analyze(sleep=waits.append) == 1
    assert len(api.requests) == requests and waits == [60] * sleeps
    assert env.has("attempts", D2) is kept and not env.has("days", D2)
    if kept:  # 同一记录日再次发布也不再自动调用
        assert env.prepare() == 0
        assert env.analyze() == 1 and len(api.requests) == requests
    else:
        api.script.append(good())
        assert env.prepare() == 0 and env.analyze() == 0
        assert env.read("attempts", D2)["result"] == "ok" and env.has("days", D2)
        assert env.prepare() == 0 and env.analyze() == 0
        assert len(api.requests) == requests + 1


# 沿用门禁清单中的用例名。未计费失败删除登记，下一次发布成功后保留成功登记。
@pytest.mark.parametrize("status", [400, 401, 403, 404])
def test_A3_unbilled_status_keeps_attempt(env, api, status):
    check_failure(env, api, [(status, {})], 1, kept=False)


@pytest.mark.parametrize("status", [429, 529])
def test_A3_busy_status_retries_twice_then_keeps_attempt(env, api, status):
    check_failure(env, api, [(status, {})] * 3, 3, kept=False, sleeps=2)


def test_A3_connection_not_established(env, api, monkeypatch):
    endpoint = client.ENDPOINT
    with socket.socket() as s:
        s.bind(("localhost", 0))
        port = s.getsockname()[1]
    monkeypatch.setattr(client, "ENDPOINT", ("http", "localhost", port, "/v1/messages"))
    assert env.prepare() == 0
    waits = []
    assert env.analyze(sleep=waits.append) == 1
    assert waits == [60, 60] and not env.has("attempts", D2)
    monkeypatch.setattr(client, "ENDPOINT", endpoint)
    api.script.append(good())
    assert env.prepare() == 0 and env.analyze() == 0 and len(api.requests) == 1


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_A3_server_error_keeps_attempt(env, api, status):
    check_failure(env, api, [(status, {})], 1, kept=True)


def test_A3_read_timeout_keeps_attempt(env, api, monkeypatch):
    monkeypatch.setattr(client, "READ_TIMEOUT_S", 0.3)

    def slow(request):
        time.sleep(1.0)
        return good()

    check_failure(env, api, [slow], 1, kept=True)


@pytest.mark.parametrize("script,requests", [
    ([lambda r: None], 1),                                              # 连接中途断开
    ([reply(stop="pause_turn"), (429, {})], 2),                         # 续写阶段失败
    ([reply(stop="pause_turn")] * 3, 3),                                # 续写超过两次
    ([(200, b"not json")], 1),
    ([reply(submit(answer()), stop="max_tokens")], 1),
])
def test_A3_possibly_billed_failures_keep_attempt(env, api, script, requests):
    check_failure(env, api, script, requests, kept=True)


def test_A3_retry_keeps_old_records(env, api):
    check_failure(env, api, [reply(submit(dict(answer(), extra=1)))], 1, kept=True)
    api.script.append(good())
    assert env.analyze(retry=True) == 0 and env.has("days", D2)
    names = sorted(p.name for p in env.data.rglob("*.json"))
    assert f"{D2}.1.json" in names and env.read("attempts", D2)["result"] == "ok"


@pytest.mark.parametrize("make_bad", [
    lambda env: env.key.unlink(),
    lambda env: env.key.write_text("\n"),
    lambda env: env.key.chmod(0o644),
    lambda env: env.key.write_text("a b\n"),
])
def test_A3_bad_key_file_exits_2_without_request(env, api, make_bad):
    assert env.prepare() == 0
    make_bad(env)
    assert env.analyze() == 2 and not api.requests and not env.has("attempts", D2)


@pytest.mark.parametrize("content,code", [(None, 0), ('{"enabled": false}', 0), ('{"enabled": true}', 2),
                                          ("not json", 2)])
def test_A3_disabled_or_invalid_config(tmp_path, api, content, code):
    path = tmp_path / "ai_local.json"
    if content is not None:
        path.write_text(content)
    for command in ("prepare", "analyze"):
        assert cli.main([command, "--config", str(path)]) == code
    assert not api.requests


# ---------------------------------------------------------------- A4
def test_A4_no_previous_and_stale_previous(env, api):
    pack = env.package()
    assert pack["prev_ai"] is None and "<上一次总结>\n无\n" in pack["message"]
    day = run_day(env, api, "2026-12-11", one_line="高收益利差 3.79%。")
    day["watch"][0].update(item="HY_OAS", threshold=3.79)
    day["web_quotes"][0].update(name="HY OAS", value="379bp", change="+17bp")
    (env.data / "days/2026-12-11.json").write_text(json.dumps(day))
    env.site(D2)
    pack = env.package()
    assert not any(x in json.dumps(pack) for x in ("3.79", "379bp", "17bp", "HY_OAS"))
    assert "（数值不公开）" in pack["message"]
    assert pack["prev_ai"]["date"] == "2026-12-11" and pack["prev_ai"]["is_previous_session"] is False
    assert "不是上一交易日，上一交易日没有分析" in pack["message"]


def test_A4_missing_previous_record(env):
    env.site(D2, drop={D1})
    pack = env.package()
    row = {r[0]: r for r in pack["system"]["history"]["rows"]}[D1]
    assert set(row[1:]) == {"缺失"} and pack["prev"] == D1


@pytest.mark.parametrize("target,prev,next5,end", [
    ("2027-01-19", "2027-01-15", ["2027-01-20", "2027-01-21", "2027-01-22", "2027-01-25", "2027-01-26"],
     "2027-01-29"),
    ("2027-01-15", "2027-01-14", ["2027-01-19", "2027-01-20", "2027-01-21", "2027-01-22", "2027-01-25"],
     "2027-01-22"),
])
def test_A4_holiday_calendar(env, target, prev, next5, end):
    env.site(target)
    pack = env.package(target)
    assert pack["prev"] == prev and pack["end"] == end == next_week_friday(target)
    assert f"未来 5 个交易日 {'、'.join(next5)}" in pack["message"]


# ---------------------------------------------------------------- A5、A6、A7
def validate(env, body, urls=(URL_A,), observations=()):
    pack = dict(env.package(), observations=list(observations))
    return output.validate(body, pack, set(urls), CAL)


def test_A5_sources_not_in_search_results_are_removed(env):
    sources = [dict(id="S1", title="甲", url=URL_A), dict(id="S2", title="乙", url=URL_B),
               dict(id="S3", title="丙", url="http://example.com/plain")]
    body = answer(sources=sources, drivers=[dict(text="两个来源", source_ids=["S1", "S2"]),
                                            dict(text="只有坏来源", source_ids=["S2", "S3"])],
                  web_quotes=[dict(name="金", value="1", change=None, date=D2, source_ids=[])])
    out = validate(env, body, urls={URL_A, "http://example.com/plain"})
    assert out["drivers"] == [dict(text="两个来源", source_ids=["S1"])] and out["web_quotes"] == []
    assert [s["id"] for s in out["sources"]] == ["S1"]
    assert out["gaps"] == ["有 2 条因来源无法核对已删除"]


def broken(**over):
    body = answer()
    body.update(over)
    return body


@pytest.mark.parametrize("content", [
    [submit({k: v for k, v in answer().items() if k != "gaps"})],
    [submit(broken(score=1))],
    [submit(broken(environment="很好"))],
    [submit(broken(one_line="长" * 121))],
    [dict(type="text", text="没有调用工具")],
    [submit(answer()), submit(answer())],
])
def test_A6_invalid_answer_fails_and_keeps_raw(env, api, content):
    before = {p: p.read_bytes() for p in env.source.rglob("*.json")}
    check_failure(env, api, [reply(search_block(URL_A), *content)], 1, kept=True)
    assert env.has("raw", D2) and env.read("attempts", D2)["result"].startswith("结果校验不过")
    assert before == {p: p.read_bytes() for p in env.source.rglob("*.json")}


@pytest.mark.parametrize("text", ["见 /home/", "Authorization: x", "sk-ant-abc", "cold_alert 触发"])
def test_A7_forbidden_text_fails_validation(env, text):
    with pytest.raises(output.Invalid):
        validate(env, answer(one_line=text))


def test_A7_html_is_kept_as_plain_text_and_protected_key_rejected(env):
    html = "<img src=x onerror=alert(1)>"
    assert validate(env, answer(one_line=html))["one_line"] == html
    assert output.public_problem(dict(g2=1)) and output.public_problem(dict(drawdown=1))
    assert output.public_problem(dict(lamps=[dict(name="W′", value=1)])) is None


# ---------------------------------------------------------------- A9
@pytest.mark.parametrize("script", [
    [reply(search_block(URL_A), submit(answer(one_line=KEY)))],
    [(400, dict(error=dict(message=f"bad key {KEY}")))],
    [reply(dict(type="text", text=KEY), stop="pause_turn"), good()],
    [(200, json.dumps(dict(x=KEY)).replace("s", "\\u0073").encode())],
])
def test_A9_echoed_key_never_reaches_files_logs_or_requests(env, api, capsys, script):
    check_failure(env, api, script, 1, kept=True)
    out = capsys.readouterr()
    assert KEY not in out.out + out.err
    for path in env.files():
        assert KEY not in path.read_text(encoding="utf-8")
    assert all(KEY not in r["raw"] for r in api.requests)


# ---------------------------------------------------------------- A10
def test_A10_global_lock_is_free_while_analyze_runs(tmp_path):
    """run_ai.sh：prepare 持全局锁，analyze 时已放开。用替身 flock 与替身解释器在本机执行脚本。"""
    lock, out = tmp_path / "run.lock", tmp_path / "out"
    lock.write_text("")
    shutil.copy(ROOT / "scripts/linux/run_ai.sh", tmp_path / "run_ai.sh")
    common = (ROOT / "scripts/linux/_common.sh").read_text(encoding="utf-8")
    common = common.replace("APP=/srv/app/market_weather", f"APP={tmp_path}") \
        .replace('VENV_PY="$APP/.venv/bin/python"', f'VENV_PY="{tmp_path}/py"') \
        .replace("LOCK=/srv/lock/run.lock", f"LOCK={lock}")
    (tmp_path / "_common.sh").write_text(common, encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "flock").write_text(f"""#!{sys.executable}
import fcntl, sys
fcntl.flock(int(sys.argv[-1]), fcntl.LOCK_EX | fcntl.LOCK_NB)
""")
    (bin_dir / "timeout").write_text(f"""#!{sys.executable}
import subprocess, sys
args = sys.argv[1:]
if args and args[0] == "-k":
    args = args[2:]
sys.exit(subprocess.run(args[1:]).returncode)
""")
    (tmp_path / "py").write_text(f"""#!{sys.executable}
import fcntl, sys
with open({str(lock)!r}) as f:
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state = "free"
    except OSError:
        state = "held"
with open({str(out)!r}, "a") as log:
    log.write(next(a for a in sys.argv if a in ("prepare", "analyze", "translate")) + " " + state + "\\n")
""")
    for p in (bin_dir / "flock", bin_dir / "timeout", tmp_path / "py"):
        p.chmod(0o755)
    env = dict(os.environ, PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    done = subprocess.run(["bash", str(tmp_path / "run_ai.sh")], env=env, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert out.read_text().splitlines() == ["prepare held", "analyze free", "translate free"]


# ---------------------------------------------------------------- A12
def test_A12_holiday_stale_record_and_deadline(env, api):
    env.site("2026-12-24")
    holiday = env.at("2026-12-25", "17:00")
    assert env.prepare(holiday) == 0 and env.analyze(holiday) == 0 and not api.requests
    assert not env.has("packages", "2026-12-24")
    env.site(D2)  # 记录器停在上一交易日：该日已有结果
    run_day(env, api, D2)
    assert env.prepare(env.at(D3)) == 0 and env.analyze(env.at(D3)) == 0 and len(api.requests) == 1


def test_A12_deadlines(env, api):
    assert env.prepare(env.at(D3, "05:59")) == 0
    assert env.analyze(env.at(D3, "06:01")) == 0 and not api.requests       # 自动：过时不补跑
    assert env.analyze(env.at(D3, "09:31"), retry=True) == 1 and not api.requests
    api.script.append(good())
    assert env.analyze(env.at(D3, "09:29"), retry=True) == 0 and len(api.requests) == 1


# ---------------------------------------------------------------- A13、A14
def test_A13_red_extension_shows_red_and_yellow_without_wprime(env):
    env.site(D2, lamp={D2: dict(red_display=1, w_prime=0, g2=1, n_prime=1, red_off_streak=2)})
    pack = env.package()
    lamps = {x["name"]: x["value"] for x in pack["lamps"]}
    assert (lamps["红灯"], lamps["黄灯"], lamps["W′"]) == (1, 1, 0)
    assert "已连续 2 天未触发，再有 1 个交易日未触发即熄灭" in pack["message"]


def test_A14_lagging_sector_and_gap_in_window(env):
    hole = CAL.shift(D2, -10)
    env.site(D2, sector_dates={"XLE": D1}, spx={hole: None})
    pack = env.package()
    units = {r[0]: r for r in pack["system"]["units"]["rows"]}
    assert units["XLE"][3:] == ["缺失"] * 5 and units["XLE"][2] == "+1.0%" and units["XLK"][3] == "+1.0%"
    assert pack["system"]["history"]["rows"][-1][2] == "缺失"  # 90 日窗口缺一个收盘
    assert "距 252 日高点 缺失" in pack["system"]["other"]


def test_A14_window_across_split_has_no_duplicates(env):
    target = "2026-11-16"
    before = CAL.prev(SPLIT)
    env.site(target, spx={before: 9999.0})
    display = package.load_site(env.source)
    spx, _ = package.display_series(display)
    assert len(spx) == 320 and spx[before] == 9999.0
    env.payload_lines("2026-12-01")
    pack = env.package(target)
    last = spx[target]
    assert pack["system"]["history"]["rows"][-1][2] == f"{-(1 - last / 9999.0):.1%}"


# ---------------------------------------------------------------- A16、A17
def test_A17_trial_results_invisible_to_formal_run(env, api):
    api.script += [good(), good(), good(D3)]
    late = env.at("2026-12-30")
    assert env.prepare(late, trial=True) == 0 and env.analyze(late, trial=True) == 0
    assert all("trial" in p.parts for p in env.files())
    assert env.prepare() == 0 and env.analyze() == 0 and len(api.requests) == 2
    env.site(D3)
    shutil.rmtree(env.data / "days")  # 只剩试跑结果时，下一天看不到上一次
    assert env.prepare() == 0 and env.analyze() == 0
    assert env.read("days", D3)["prev_ai"] is None


# ---------------------------------------------------------------- A19
def test_A19_lamp_mismatch_missing_vix_and_seed_difference(env, monkeypatch):
    monkeypatch.setattr(package, "SEED", env.root / "seed.csv")
    missing = env.package()["system"]["thresholds"]["rows"]
    assert "缺失" in missing[1][3] and missing[3][3] == "缺失"
    history = "".join(f"HY_OAS,{d},3.0\n" for d in sessions("2026-11-30", 70))
    package.SEED.write_text("series,date,close\nVIX,2026-11-30,15\n" + history, encoding="utf-8")
    env.site(D2, history_lamp={D2: dict(L1=1)})
    env.payload_lines(D2, skip={D2})
    lines = env.payload.read_text().splitlines()
    lines.insert(0, json.dumps(dict(date="2026-11-30", vix_avail=99.0, oas_avail=None,
                                    inputs=dict(vix=dict(observation_date="2026-11-30"), oas={}))))
    env.payload.write_text("\n".join(lines) + "\n")
    pack = env.package()
    l1 = pack["system"]["thresholds"]["rows"][0]
    assert l1[2:4] == ["缺失", "缺失"] and l1[5] == "亮" and l1[6] == "缺失"
    gaps = "\n".join(pack["system"]["gaps"])
    # 合成利差下程序算出的 G2 也与合成的正式灯不一致，与 L1 写在同一条缺口里
    assert "程序算出的 L1、G2 状态与正式灯不一致" in gaps and f"{D2} VIX 缺失" in gaps
    assert "VIX 2026-11-30 早期历史与公开记录相差超过 0.02，采用公开记录值 99.00。" in gaps
    assert package.market_series(env.payload, [])["VIX"]["2026-11-30"] == 99.0


# ---------------------------------------------------------------- A20
def rule(mode, item="VIX", op=">", threshold=20):
    return dict(item=item, op=op, threshold=threshold, mode=mode)


@pytest.mark.parametrize("mode,values,asof,expected", [
    ("期间任一天", {D1: 21, D2: 19}, D2, "成立"),
    ("期间每一天", {D1: 21, D2: 19}, D2, "不成立"),
    ("到期当天", {D1: 21, D2: 19, D3: 19}, D3, "不成立"),
    ("到期当天", {D1: 21}, D2, "未到期"),
    ("到期当天", {}, D3, "等数据"),
    ("到期当天", {}, "2027-01-04", "无法判断"),
])
def test_A20_program_verdicts(mode, values, asof, expected):
    days = [D1, D2, D3]
    assert calc.decide(rule(mode), days, values, asof, shift=CAL.shift)[0] == expected


def test_A20_states_flow_into_next_day_and_ai_cannot_override(env, api):
    watch = [
        dict(text="VIX 高于 10", item="VIX", op=">", threshold=10, mode="期间任一天", start_date=D2, due_date=D3),
        dict(text="议息结果偏鸽", item=None, op=None, threshold=None, mode="到期当天", start_date=D2, due_date=D2),
        dict(text="VIX 高于 90", item="VIX", op=">", threshold=90, mode="到期当天", start_date=D2, due_date=D3),
    ]
    run_day(env, api, D1, watch=watch)
    env.site(D2)
    pack = env.package()
    results = {o["id"]: o["result"] for o in pack["observations"]}
    assert results == {f"{D1}-1": "成立", f"{D1}-2": "待人工", f"{D1}-3": "未到期"}
    reviews = [dict(id=f"{D1}-1", text="意味着", result=None, source_ids=[]),
               dict(id=f"{D1}-2", text="偏鸽", result="已发生", source_ids=["S1"])]
    out = output.validate(answer(review=reviews), pack, {URL_A}, CAL)
    by_id = {o["id"]: o for o in out["observations"]}
    assert by_id[f"{D1}-1"]["result"] == "成立" and by_id[f"{D1}-1"]["manual_result"] is None
    assert by_id[f"{D1}-2"]["manual_result"] == "已发生" and by_id[f"{D1}-3"]["note"] is None
    for bad in (reviews[:1], [dict(reviews[0], result="未发生"), reviews[1]],
                [reviews[0], dict(reviews[1], result=None)]):
        with pytest.raises(output.Invalid):
            output.validate(answer(review=bad), pack, {URL_A}, CAL)


# ---------------------------------------------------------------- 小修正
def test_spx_one_day_change_is_simple_return():
    days = [D1, D2]
    out = calc.indicators(days, {D1: 100.0, D2: 90.0}, {}, {})
    assert out[D2]["ret1"] == pytest.approx(-0.10)  # 对数收益会是 -0.1054


def test_bad_dates_drop_only_that_entry(env):
    nxt = CAL.shift(D2, 1)
    event = dict(time_et=None, name="x", source_ids=["S1"])
    watch = dict(text="t", item=None, op=None, threshold=None, mode="到期当天", start_date=nxt, due_date=nxt)
    body = answer(events=[dict(event, date=D2), dict(event, date=nxt), dict(event, date="12 月 20 日")],
                  watch=[dict(watch, due_date="2027-03-01"), watch, dict(watch, start_date=None)])
    out = validate(env, body)
    assert [e["date"] for e in out["events"]] == [nxt] and [w["id"] for w in out["watch"]] == [f"{D2}-2"]
    assert out["gaps"] == ["有 4 条因日期不合规已删除"]
    g2 = dict(watch, item="G2", op=">", threshold=0)
    assert validate(env, answer(watch=[g2]))["watch"][0]["item"] == "G2"
    for invalid in (dict(g2, threshold=3.79), dict(g2, item="HY_OAS")):
        with pytest.raises(output.Invalid):
            validate(env, answer(watch=[invalid]))


def test_connection_uses_short_keepalive():
    with socket.socket() as sock:
        client.keepalive(sock)
        assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE)
        idle = getattr(socket, "TCP_KEEPIDLE", None) or socket.TCP_KEEPALIVE
        assert sock.getsockopt(socket.IPPROTO_TCP, idle) == 60


def test_readme_trial_uses_existing_venv():
    text = (ROOT / "ai" / "README.md").read_text(encoding="utf-8")
    assert "uv run" not in text and text.count('/../.venv/bin/python" -m ai') == 4
    assert "-m ai translate --config" in text


def test_bad_quote_date_drops_only_that_entry(env):
    def quote(name, date, ids):
        return dict(name=name, value="1", change=None, date=date, source_ids=ids)

    body = answer(web_quotes=[quote("好", D2, ["S1"]), quote("坏", "昨天", ["S1"]), quote("无来源", "昨天", [])])
    out = validate(env, body)
    assert [q["name"] for q in out["web_quotes"]] == ["好"]
    assert "有 1 条因日期不合规已删除" in out["gaps"] and "有 1 条因来源无法核对已删除" in out["gaps"]


def test_one_line_limit_is_120():
    assert output.SCHEMA["properties"]["one_line"]["maxLength"] == 120
    assert "不超过 80 字" in (ROOT / "ai" / "prompt.md").read_text(encoding="utf-8")


def test_prompt_v2_rules(env):
    message = env.package()["message"]
    assert "版本 ai_v3" in (ROOT / "ai" / "prompt.md").read_text(encoding="utf-8")
    for text in (f"解释 {D2} 的涨跌，优先找当天新出现的消息", "'五年最低'".replace("'", '"'),
                 "下一次 FOMC 加息或降息的定价", "当天跌幅或涨幅最大的大公司",
                 "当天的美国国债拍卖结果：中标利率", '用"公司名＋日期＋下跌或上涨原因"单独搜一次'):
        assert text in message


def stale_sectors(env):
    for name in ("sectors", "sectors_history"):
        path = env.source / "data" / (name + ".json")
        put(path, dict(json.loads(path.read_bytes()), as_of=D1))


def test_S22_quick_sectors(env, api, monkeypatch):
    import hashlib
    stale_sectors(env)
    calls = []
    days = sessions(D2, 200)
    stamps = [int(env.at(d, "09:30").timestamp()) for d in days]

    def fetch(code, timeout):
        calls.append(code)
        if code == "QQQ" or code == "IWM" and calls.count(code) == 1:
            raise TimeoutError()
        return dict(timestamp=stamps[:-1] + [stamps[-2]] if code == "XLE" else stamps,
                    indicators=dict(quote=[dict(close=[100] * 199 + [110])]),
                    events=dict(dividends={"1": dict(date=stamps[-1], amount=1)}))

    monkeypatch.setattr(package, "yahoo_daily", fetch)
    before = {p: p.read_bytes() for p in (env.source / "data").iterdir()}
    assert env.prepare() == 0 and not calls
    api.script.append(good())
    assert env.analyze() == 0
    pack = env.read("packages", D2)
    system = pack["system"]
    assert system["sector_date"] == D2 and "行业数据为收盘后快版，温度当晚更新。" in system["gaps"]
    assert "行业数据日期为" not in pack["message"] and "行业 2026-12-16；" in pack["message"]
    assert api.requests[0]["body"]["messages"][0]["content"] == pack["message"]
    assert package.table(system["units"]["columns"], system["units"]["rows"]) in pack["message"]
    rows = system["units"]["rows"]
    assert [r[0] for r in rows] == "SPY QQQ IWM SMH XLK XLF XLE XLV XLI XLY XLP XLU XLB".split()
    for code, name, *cells in rows:
        assert calls.count(code) == (2 if code in ("QQQ", "XLE", "IWM") else 1)
        # 199 个 100，末日 110，末日现金分配 1，故总回报指数末点为 111。
        expected = ["+10.0%", "+11.0%", "+10.8%", "+10.9%", "缺失", "缺失"]
        assert cells == (["缺失"] * 6 if code in ("QQQ", "XLE") else expected)
    day = env.read("days", D2)
    assert day["system"] == system
    assert day["package_sha256"] == hashlib.sha256((env.data / "packages" / f"{D2}.json").read_bytes()).hexdigest()
    assert before == {p: p.read_bytes() for p in (env.source / "data").iterdir()}
    env.site(D2)
    assert env.prepare() == 0 and env.analyze() == 0 and len(api.requests) == 1 and len(calls) == 16


def test_S22_close_and_deadline(env, monkeypatch):
    stale_sectors(env)
    pack = env.package()
    calls = []
    monkeypatch.setattr(package, "yahoo_daily", lambda code, timeout: calls.append(code))
    assert package.quick_quotes([], budget=0) == {} and not calls
    release = threading.Event()
    with monkeypatch.context() as m:
        m.setattr(package, "yahoo_daily", lambda *_: release.wait(3))
        try:
            start = time.monotonic()
            assert package.quick_quotes([], budget=0.05) == {}
            assert time.monotonic() - start < 1
        finally:
            release.set()
    assert package.supplement(pack, CAL, env.at(D2, "16:14")) is None and not calls
    half = "2026-11-27"
    pack["date"] = half
    assert package.supplement(pack, CAL, env.at(half, "13:14")) is None and not calls
    package.supplement(pack, CAL, env.at(half, "13:15"))
    assert len(calls) == 26
    env.site(D2)
    assert package.supplement(env.package(), CAL, env.at()) is None and len(calls) == 26


def test_S22_all_fail(env, api, monkeypatch):
    stale_sectors(env)
    monkeypatch.setattr(package, "quick_quotes", lambda days: {})
    api.script.append(good())
    assert env.prepare() == 0 and env.analyze() == 0
    system = env.read("days", D2)["system"]
    assert all(r[2:] == ["缺失"] * 6 for r in system["units"]["rows"])
    assert system["sector_date"] is None
