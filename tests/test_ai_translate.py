"""S20 AI 分析多语言翻译（任务卡 V1.1 验收 T1–T7、T9 的 ai 与 run_ai.sh 一侧）。

全部使用本机假服务；不使用真实密钥，不发真实请求，不连服务器。
"""
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from ai import __main__ as cli
from ai import gemini, translate
from ai.common import ROOT, load_config
from tests.test_ai_flow import D1, D2, Env, code_of, put

GEMINI_KEY = "FAKE-gemini-test-key-000000000"


class FakeGemini:
    """本机假 Gemini Interactions API。script 每项：(status, body) 或 fn(req) -> (status, body) | None。"""

    def __init__(self):
        self.script, self.requests = [], []
        api = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers["content-length"]))
                req = dict(headers={k.lower(): v for k, v in self.headers.items()},
                           body=json.loads(body), raw=body.decode("utf-8"), path=self.path)
                api.requests.append(req)
                item = api.script.pop(0) if api.script else (500, {})
                if callable(item):
                    item = item(req)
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
def gapi(monkeypatch):
    fake = FakeGemini()
    monkeypatch.setattr(
        gemini, "ENDPOINT",
        ("http", "localhost", fake.server.server_address[1], "/v1beta/interactions"),
    )
    yield fake
    fake.server.shutdown()
    fake.server.server_close()


def gemini_reply(obj, thought=None, status="completed", split_chunks=False):
    steps = []
    if thought is not None:
        steps.append(dict(type="thought", signature=thought))
    raw_text = json.dumps(obj, ensure_ascii=False)
    if split_chunks and len(raw_text) > 4:
        content = [dict(type="text", text=raw_text[:4]), dict(type="text", text=raw_text[4:])]
    else:
        content = [dict(type="text", text=raw_text)]
    steps.append(dict(type="model_output", content=content))
    return 200, dict(
        status=status,
        steps=steps,
        usage=dict(total_input_tokens=120, total_output_tokens=80, total_thought_tokens=30),
    )


def sample_day(date=D2, **over):
    """共 17 条可翻译文本：按每批最多 15 条恰好拆成 15 + 2 两批。"""
    day = dict(
        schema="mw-ai-day/1",
        date=date,
        generated_at=f"{date}T17:00:00-05:00",
        model="claude-sonnet-5-6",
        prompt_sha256="p",
        package_sha256="q",
        one_line=f"{date} 标普 500 收于 6,100.50，涨 1.25% [系统]",
        environment="没有明显变化",
        risk_view=dict(
            level="中性",
            reasons=["VIX 15.20 低于分位值，波动平稳 [系统]", "油价上涨 2.5% 推升通胀担忧 [网上]"],
            wrong_if=["若标普 500 跌破 6,000 点则判断失效 [推测]"],
        ),
        drivers=[dict(text="科技股领涨，标普 500 涨 1.25% [网上]", source_ids=["S1"])],
        changes=[dict(topic="波动", direction="持平", text="VIX 变动 0.35 点 [上次总结]")],
        web_quotes=[dict(name="WTI 原油", value="70.50 美元", change="+1.5%", date=date, source_ids=["S1"])],
        observations=[
            dict(id=f"{D1}-1", from_date=D1, text="VIX 是否高于 20.0", item="VIX", op=">", threshold=20.0,
                 mode="期间任一天", start_date=date, due_date=date, result="不成立", evidence="VIX=15.20",
                 note="维持低位 [系统]", manual_result=None, source_ids=[]),
            dict(id=f"{D1}-2", from_date=D1, text="留意高收益利差 3.50%", item="HY_OAS", op=">", threshold=3.5,
                 mode="到期当天", start_date=date, due_date=date, result="未到期", evidence="尚无正式结果",
                 note=None, manual_result=None, source_ids=[]),
        ],
        watch=[dict(id=f"{date}-1", text="观察标普 500 是否站稳 6,100 [常识]", item="SPX", op=">", threshold=6100,
                    mode="期间任一天", start_date=date, due_date=date)],
        events=[dict(date=date, time_et="10:00", name="ISM 制造业指数发布", source_ids=["S1"])],
        sources=[dict(id="S1", title="Example News", url="https://example.com/a")],
        gaps=["未查到当天 52 周新高家数 [网上]"],
        system=dict(
            record_date=date, sector_date=date, oas_date=D1,
            history=dict(columns=["日期", "SPX 收盘"], rows=[[date, "6100.50"]]),
            thresholds=dict(columns=["灯", "指标"], rows=[["L1", "收盘相对 200 日均线"]]),
            note="W′ 今天亮 0 盏，至少 2 盏才触发。",
            other="SPX 1 日 +1.25%。",
            units=dict(columns=["代码", "名称"], rows=[["SPY", "标普 500"]]),
            gaps=[],
        ),
        prev_ai=dict(date=D1, is_previous_session=True, one_line=f"{D1} 走势平稳 6,025.00 [上次总结]",
                     risk_view=dict(level="中性", reasons=["旧理由"], wrong_if=["旧条件"])),
        lamps=[dict(name="L1", value=0), dict(name="L2", value=0), dict(name="L3", value=0)],
        spx_close=6100.50,
    )
    day.update(over)
    return day


_UNSET = object()


def make_env(tmp_path, day=None, translate_cfg=_UNSET, trial=False):
    tmp_path.mkdir(parents=True, exist_ok=True)
    env = Env(tmp_path)
    gkey = tmp_path / "gemini_key"
    gkey.write_text(GEMINI_KEY + "\n", encoding="utf-8")
    gkey.chmod(0o400)
    tcfg = dict(enabled=True, key_file=str(gkey)) if translate_cfg is _UNSET else translate_cfg
    full_cfg = dict(env.cfg, enabled=True)
    if tcfg is not None:
        full_cfg["translate"] = tcfg
    put(env.config, full_cfg)
    env.cfg = load_config(env.config)
    if day is not None:
        base = env.data / "trial" if trial else env.data
        put(base / "days" / f"{day['date']}.json", day)
    return env, gkey


def batch_slot_reply(batch, prefix, overrides=None, extra=None, thought=None, status="completed", split_chunks=False):
    slots, slot_to_path = translate.pack_slots(batch)
    out = {slot: f"{prefix}: {text}" for slot, text in slots.items()}
    if overrides:
        for slot, path in slot_to_path.items():
            if path in overrides:
                val = overrides[path]
                if val is None:
                    out.pop(slot, None)
                else:
                    out[slot] = val
    if extra:
        out.update(extra)
    return gemini_reply(out, thought=thought, status=status, split_chunks=split_chunks)


def lang_replies(sources, prefix, overrides=None, extra=None, thought=None, split_chunks=False):
    batches = translate.split_batches(sources)
    return [
        batch_slot_reply(b, prefix, overrides=overrides,
                         extra=extra if i == 0 else None,
                         thought=thought if i == 0 else None,
                         split_chunks=split_chunks if i == 0 else False)
        for i, b in enumerate(batches)
    ]


class FakeClock:
    def __init__(self, start=1000.0):
        self.now = start
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def run_translate(env, sleep=None, clock=None, trial=False, date=None):
    fc = FakeClock() if (sleep is None and clock is None) else None
    args = argparse.Namespace(config=str(env.config), trial=trial, retry=False, date=date)
    return code_of(
        cli.translate, env.cfg, args, env.at(),
        sleep if sleep is not None else (fc.sleep if fc else (lambda s: None)),
        clock if clock is not None else (fc if fc else time.monotonic),
    )


# ---------------------------------------------------------------- T1
def test_T1_normal_translation_batched_all_three_langs_and_idempotent(tmp_path, gapi, capsys):
    assert gemini.READ_TIMEOUT_S == 60
    day = sample_day(D2)
    env, _ = make_env(tmp_path, day=day)
    sources = translate.extract_texts(day)
    batches = translate.split_batches(sources)
    assert [len(b) for b in batches] == [15, 2]

    expected_keys = {
        "one_line", "risk_view.reasons[0]", "risk_view.reasons[1]", "risk_view.wrong_if[0]",
        "drivers[0].text", "changes[0].topic", "changes[0].text",
        "observations[0].text", "observations[0].note", "observations[1].text",
        "watch[0].text", "events[0].name", "gaps[0]",
        "web_quotes[0].name", "web_quotes[0].value", "web_quotes[0].change", "prev_ai.one_line",
    }
    assert set(sources) == expected_keys

    thought_sig = "THOUGHT_SIGNATURE_SECRET_12345"
    gapi.script += lang_replies(sources, "EN",
                                overrides={"one_line": f"EN_SECRET_TXT {sources['one_line']}"},
                                extra={"t999": "extra should drop"},
                                thought=thought_sig, split_chunks=True)
    gapi.script += lang_replies(sources, "FR")
    gapi.script += lang_replies(sources, "JA")
    assert run_translate(env) == 0
    assert len(gapi.requests) == 6  # 3 种语言 × 2 批

    for idx, req in enumerate(gapi.requests):
        assert req["path"] == "/v1beta/interactions"
        assert GEMINI_KEY not in req["path"]
        assert req["headers"]["x-goog-api-key"] == GEMINI_KEY
        assert req["headers"]["content-type"] == "application/json"
        body = req["body"]
        assert body["model"] == "gemini-3.5-flash-lite"
        assert body["store"] is False
        assert "generation_config" not in body and "thinking_level" not in req["raw"]
        assert "tools" not in body and "stream" not in body
        rf = body["response_format"]
        assert rf["type"] == "text" and rf["mime_type"] == "application/json"
        schema = rf["schema"]
        assert schema["type"] == "object"
        batch_len = 15 if idx % 2 == 0 else 2
        expected_slots = {f"t{i}" for i in range(batch_len)}
        props = schema["properties"]
        assert set(props) == expected_slots
        assert all(v == {"type": "string"} for v in props.values())
        assert set(schema["required"]) == expected_slots
        user_payload = json.loads(body["input"])
        assert set(user_payload) == expected_slots
        # 发送前中文来源标记已替换为 <T1>…<T5>
        raw_input_text = body["input"]
        for cn_tag in translate.SOURCE_TAGS:
            assert cn_tag not in raw_input_text
        if idx % 2 == 0:
            assert "<T1>" in raw_input_text and "<T2>" in raw_input_text
        sys_text = body["system_instruction"]
        assert isinstance(sys_text, str) and "1亿 = 100 million" in sys_text and "1万 = 10,000" in sys_text
        assert "<T1>, <T2>, <T3>, <T4>, <T5>" in sys_text
        assert "不要自行补充解释" in sys_text
        for term in (
            "red light", "yellow light", "voyant rouge", "voyant jaune", "赤ランプ", "黄ランプ",
            "200-day moving average", "bid-to-cover ratio", "tail", "lingering effect",
        ):
            assert term in sys_text

    out_lines = [l for l in capsys.readouterr().out.splitlines() if "translate date=" in l]
    assert len(out_lines) == 3  # 每种语言恰好一行
    for line, lang in zip(out_lines, ("en", "fr", "ja")):
        assert f"lang={lang}" in line
        assert "rounds=1 batches=gemini-3.5-flash-lite:2" in line
        assert "input_tokens=240 output_tokens=160" in line
        assert "accepted=17 rejected=0 missing=0 result=ok" in line
        assert thought_sig not in line
        assert "SECRET_TXT" not in line  # 不打印译文内容

    i18n_doc = env.read("i18n", D2)
    day_sha = hashlib.sha256((env.data / "days" / f"{D2}.json").read_bytes()).hexdigest()
    assert i18n_doc["schema"] == "mw-ai-i18n/1"
    assert i18n_doc["date"] == D2
    assert i18n_doc["model"] == "gemini-3.5-flash-lite"
    assert i18n_doc["source_sha256"] == day_sha
    assert set(i18n_doc["langs"]) == {"en", "fr", "ja"}
    assert set(i18n_doc["langs"]["en"]["texts"]) == expected_keys
    i18n_raw = (env.data / "i18n" / f"{D2}.json").read_text(encoding="utf-8")
    assert thought_sig not in i18n_raw
    assert "<T1>" not in i18n_raw and "<T2>" not in i18n_raw
    assert "[系统]" in i18n_doc["langs"]["en"]["texts"]["one_line"]
    assert i18n_doc["langs"]["en"]["texts"]["one_line"].startswith("EN_SECRET_TXT ")

    # 再次运行：三种语言均已有，不再请求
    assert run_translate(env) == 0
    assert len(gapi.requests) == 6

    # 只删掉一种语言后补译：仅请求该语言（2 批）
    del i18n_doc["langs"]["fr"]
    put(env.data / "i18n" / f"{D2}.json", i18n_doc)
    gapi.script += lang_replies(sources, "FR2")
    assert run_translate(env) == 0
    assert len(gapi.requests) == 8
    assert env.read("i18n", D2)["langs"]["fr"]["texts"]["one_line"].startswith("FR2: ")


def test_T1_trial_translates_existing_day_without_claude_and_supports_date(tmp_path, gapi):
    day = sample_day(D1)
    env, _ = make_env(tmp_path, day=day, trial=True)
    # 删掉 Claude 密钥，证明 translate 不触碰 Claude 密钥也不调用 Claude
    env.key.unlink()
    sources = translate.extract_texts(day)
    for lang in ("en", "fr", "ja"):
        gapi.script += lang_replies(sources, lang.upper())
    assert run_translate(env, trial=True, date=D1) == 0
    assert not (env.data / "i18n").exists()
    assert (env.data / "trial" / "i18n" / f"{D1}.json").exists()
    # 默认不翻译历史日期（latest.json 是 D2，但 trial/days/ 只有 D1）
    assert run_translate(env, trial=True) == 0
    assert len(gapi.requests) == 6


# ---------------------------------------------------------------- T2
def test_T2_missing_config_disabled_and_bad_key_make_no_request(tmp_path, gapi):
    day = sample_day(D2)
    env, _ = make_env(tmp_path / "c1", day=day, translate_cfg=None)
    assert run_translate(env) == 0 and not gapi.requests

    env, _ = make_env(tmp_path / "c2", day=day, translate_cfg=dict(enabled=False, key_file=str(tmp_path / "no")))
    assert run_translate(env) == 0 and not gapi.requests

    env, gkey = make_env(tmp_path / "c3", day=day)
    gkey.unlink()
    assert run_translate(env) == 2 and not gapi.requests

    env, gkey = make_env(tmp_path / "c4", day=day)
    gkey.chmod(0o644)
    assert run_translate(env) == 2 and not gapi.requests

    env, gkey = make_env(tmp_path / "c5", day=day)
    gkey.chmod(0o600)
    gkey.write_text("\n", encoding="utf-8")
    assert run_translate(env) == 2 and not gapi.requests


# ---------------------------------------------------------------- T3 主备切换、单批失败、401 立即结束
def test_T3_primary_503_and_retryable_errors_fallback_immediately(tmp_path, gapi, capsys, monkeypatch):
    day = sample_day(D2)
    env, _ = make_env(tmp_path, day=day)
    sources = translate.extract_texts(day)
    b1, b2 = translate.split_batches(sources)
    sleeps = []

    monkeypatch.setattr(gemini, "READ_TIMEOUT_S", 0.2)

    def slow_reply(_req):
        time.sleep(0.5)
        return batch_slot_reply(b1, "SLOW")

    # en: 第 1 批主力 503 -> 立即切备用 gemini-3.8-flash 成功；第 2 批主力 429 -> 立即切备用成功
    # fr: 第 1 批主力超时 -> 立即切备用成功；第 2 批主力返回非 completed -> 立即切备用成功
    # ja: 第 1 批主力返回不可解析正文 -> 立即切备用成功；第 2 批主力成功
    gapi.script += [
        (503, {"error": {"status": "UNAVAILABLE", "message": "busy"}}),
        batch_slot_reply(b1, "EN_FB1"),
        (429, {"error": {"status": "RESOURCE_EXHAUSTED"}}),
        batch_slot_reply(b2, "EN_FB2"),
        slow_reply,
        batch_slot_reply(b1, "FR_FB1"),
        batch_slot_reply(b2, "FR_INC", status="incomplete"),
        batch_slot_reply(b2, "FR_FB2"),
        (200, b"not json at all"),
        batch_slot_reply(b1, "JA_FB1"),
        batch_slot_reply(b2, "JA_PRI2"),
    ]
    fc = FakeClock()
    assert run_translate(env, sleep=fc.sleep, clock=fc) == 0
    assert fc.sleeps == []  # 单批内切备用不等 30 秒，第 1 轮全部完成提前结束
    sent_models = [r["body"]["model"] for r in gapi.requests]
    assert sent_models == [
        "gemini-3.5-flash-lite", "gemini-3.8-flash",
        "gemini-3.5-flash-lite", "gemini-3.8-flash",
        "gemini-3.5-flash-lite", "gemini-3.8-flash",
        "gemini-3.5-flash-lite", "gemini-3.8-flash",
        "gemini-3.5-flash-lite", "gemini-3.8-flash",
        "gemini-3.5-flash-lite",
    ]
    out = capsys.readouterr().out
    assert "lang=en rounds=1 batches=gemini-3.8-flash:2" in out
    assert "lang=ja rounds=1 batches=gemini-3.8-flash:1,gemini-3.5-flash-lite:1" in out
    assert set(env.read("i18n", D2)["langs"]) == {"en", "fr", "ja"}


def test_T3_multiround_all_503_recovers_in_round_3(tmp_path, gapi, capsys):
    day = sample_day(D2)
    env, _ = make_env(tmp_path, day=day)
    sources = translate.extract_texts(day)
    b1, b2 = translate.split_batches(sources)
    fc = FakeClock()

    # 第 1 轮：3 语言 × 2 批主备均 503（12 次）
    gapi.script += [(503, {"error": {"status": "UNAVAILABLE"}})] * 12
    # 第 2 轮：3 语言 × 2 批主备均 429/503（12 次，验证 429 同 503 处理）
    gapi.script += [(429, {"error": {"status": "RESOURCE_EXHAUSTED"}})] * 6
    gapi.script += [(503, {"error": {"status": "UNAVAILABLE"}})] * 6
    # 第 3 轮：全部恢复（其中 en 第 1 批主力 503 后备用成功，其余主力直接成功）
    gapi.script += [
        (503, {"error": {"status": "UNAVAILABLE"}}),
        batch_slot_reply(b1, "EN_R3_FB"),
        batch_slot_reply(b2, "EN_R3_PRI"),
    ]
    gapi.script += lang_replies(sources, "FR_R3")
    gapi.script += lang_replies(sources, "JA_R3")

    assert run_translate(env, sleep=fc.sleep, clock=fc) == 0
    assert fc.sleeps == [20, 40]  # 第 3 轮完成后提前结束，不再等后面的 60 秒
    out = capsys.readouterr().out
    assert "lang=en rounds=3 batches=gemini-3.8-flash:1,gemini-3.5-flash-lite:1" in out
    assert "lang=fr rounds=3 batches=gemini-3.5-flash-lite:2" in out
    assert "lang=ja rounds=3 batches=gemini-3.5-flash-lite:2" in out
    doc = env.read("i18n", D2)
    assert set(doc["langs"]) == {"en", "fr", "ja"}
    for lang in ("en", "fr", "ja"):
        assert len(doc["langs"][lang]["texts"]) == 17
        assert "missing" not in doc["langs"][lang]


def test_T3_always_503_stops_at_round_limit_and_8min_deadline(tmp_path, gapi, capsys):
    # 1. 始终 503 跑满 6 轮：等待序列为 [20, 40, 60, 60, 60]，中文不受影响
    day = sample_day(D2)
    env1, _ = make_env(tmp_path / "full6", day=day)
    day_before = (env1.data / "days" / f"{D2}.json").read_bytes()
    fc1 = FakeClock()
    gapi.script.clear()
    gapi.requests.clear()
    # 默认空 script 返回 500，这里显式用无限 503 回调
    gapi.script = [(503, {"error": {"status": "UNAVAILABLE"}})] * 200
    assert run_translate(env1, sleep=fc1.sleep, clock=fc1) == 1
    assert fc1.sleeps == [20, 40, 60, 60, 60]
    assert len(gapi.requests) == 6 * 6 * 2  # 6 轮 × 6 批 × 主备
    assert not env1.has("i18n", D2)
    assert (env1.data / "days" / f"{D2}.json").read_bytes() == day_before
    out1 = capsys.readouterr().out
    for lang in ("en", "fr", "ja"):
        assert f"lang={lang} rounds=6 batches=none" in out1
        assert "accepted=0 rejected=17 missing=17 result=rejected" in out1

    # 2. 满 8 分钟（480 秒）后不再开始新请求，按时收尾
    env2, _ = make_env(tmp_path / "cap8m", day=day)
    fc2 = FakeClock()
    gapi.requests.clear()

    def slow_503(_req):
        fc2.now += 30  # 每次请求推进假时钟 30 秒
        return 503, {"error": {"status": "UNAVAILABLE"}}

    gapi.script = [slow_503] * 100
    assert run_translate(env2, sleep=fc2.sleep, clock=fc2) == 1
    # 满 480 秒即停：12 次请求 = 360s（第 1 轮），sleep(20) -> 380s，第 2 轮最多再发 4 次请求达到 500s -> 停止
    assert len(gapi.requests) < 6 * 6 * 2
    assert fc2.now - 1000.0 >= 480
    assert fc2.sleeps == [20]  # 后续轮次不会再等待或发起请求
    assert not env2.has("i18n", D2)


def test_T3_rerun_fills_only_missing_paths_without_retranslating_good(tmp_path, gapi, capsys, monkeypatch):
    day = sample_day(D2)
    env, _ = make_env(tmp_path, day=day)
    sources = translate.extract_texts(day)
    b1, b2 = translate.split_batches(sources)

    # 第一次运行：en 第 1 批（15 条）主力成功，第 2 批（2 条）6 轮始终 503；fr/ja 第 1 轮全部成功
    # 且验证第 1 轮结束后 en 已保存 15 条并记录 missing 2 条
    fc1 = FakeClock()
    gapi.script += [
        batch_slot_reply(b1, "EN_KEEP"),
        (503, {"error": {"status": "UNAVAILABLE"}}),
        (503, {"error": {"status": "UNAVAILABLE"}}),
    ]
    gapi.script += lang_replies(sources, "FR_OK")
    gapi.script += lang_replies(sources, "JA_OK")
    # 第 2–6 轮仅补 en 的第 2 批（5 轮 × 主备 = 10 次 503）
    gapi.script += [(503, {"error": {"status": "UNAVAILABLE"}})] * 10

    assert run_translate(env, sleep=fc1.sleep, clock=fc1) == 1
    assert fc1.sleeps == [20, 40, 60, 60, 60]
    out1 = capsys.readouterr().out
    en_line = next(l for l in out1.splitlines() if "lang=en " in l)
    assert "rounds=6 batches=gemini-3.5-flash-lite:1" in en_line
    assert "accepted=15 rejected=2 missing=2 result=ok" in en_line
    assert "blocked=" not in en_line  # 无译文只写条数，不列路径
    assert "EN_KEEP" not in out1
    doc1 = env.read("i18n", D2)
    assert set(doc1["langs"]) == {"en", "fr", "ja"}
    assert len(doc1["langs"]["en"]["texts"]) == 15
    assert doc1["langs"]["en"]["missing"] == ["web_quotes[0].change", "prev_ai.one_line"]
    assert "missing" not in doc1["langs"]["fr"] and "missing" not in doc1["langs"]["ja"]

    # 第二次运行：只补 en 缺的 2 条，不重译已合格的 15 条，也不请求 fr/ja
    gapi.requests.clear()
    gapi.script.clear()
    gapi.script.append(batch_slot_reply(b2, "EN_FILL"))
    fc2 = FakeClock()
    assert run_translate(env, sleep=fc2.sleep, clock=fc2) == 0
    assert fc2.sleeps == []
    assert len(gapi.requests) == 1
    sent_input = json.loads(gapi.requests[0]["body"]["input"])
    assert set(sent_input) == {"t0", "t1"}
    doc2 = env.read("i18n", D2)
    assert len(doc2["langs"]["en"]["texts"]) == 17
    assert "missing" not in doc2["langs"]["en"]
    # 原先 15 条原样保留，未被重译；新补的 2 条已写入
    assert doc2["langs"]["en"]["texts"]["one_line"].startswith("EN_KEEP: ")
    assert doc2["langs"]["en"]["texts"]["prev_ai.one_line"].startswith("EN_FILL: ")

    # 第三次运行：全部已齐无 missing，不再发任何请求
    gapi.requests.clear()
    assert run_translate(env) == 0
    assert len(gapi.requests) == 0


@pytest.mark.parametrize("status,err_body,expect_code", [
    (401, {"error": {"status": "UNAUTHENTICATED", "message": "SECRET_401_DETAIL"}}, "UNAUTHENTICATED"),
    (400, {"error": {"status": "INVALID_ARG!@# /home/!secret " + "X" * 80, "message": "SECRET_400_DETAIL"}},
     ("INVALID_ARGhomesecret" + "X" * 80)[:60]),
    (403, {"error": {"code": "permission_denied", "message": "SECRET_403_DETAIL"}}, "permission_denied"),
    (404, {"error": {"status": "NOT_FOUND", "message": "SECRET_404_DETAIL"}}, "NOT_FOUND"),
])
def test_T3_fatal_status_stops_immediately_without_retry(tmp_path, gapi, capsys, status, err_body, expect_code):
    day = sample_day(D2)
    env, _ = make_env(tmp_path, day=day)
    gapi.script.append((status, err_body))
    assert run_translate(env) == 1
    assert len(gapi.requests) == 1  # 不重试、不切备用、不继续下一批或下一种语言
    assert not env.has("i18n", D2)
    out = capsys.readouterr().out
    assert f"接口返回 {status}（{expect_code}）" in out
    assert "SECRET_" not in out
    assert "/home/!secret" not in out


# ---------------------------------------------------------------- T4
def test_T4_validation_rules_and_one_third_threshold():
    sources = {
        "a": "标普 500 收于 6,100.50，涨 1.25%，VIX 涨 5% [系统]",
        "b": "2026 年 12 月 16 日公布数据 [网上][系统]",
        "c": "原油涨 3.50% [网上]",
        "d": "波动平稳 252 日均值 [常识]",
        "e": "维持观望 [推测]",
        "f": "连续 5 天观察 [上次总结]",
        "g": "涨幅 15% [系统]",
        "h": "黄金 2,650.00 [网上]",
        "i": "纳斯达克 100 指数 [系统]",
        "j": "美债收益率 4.25% [网上]",
        "k": "标普 500 站稳 6,000 [系统]",
        "l": "高收益利差 3.10% [系统]",
    }
    good_map = {
        "a": "S&P 500 closed at 6100.50, up 1.25%, VIX up 5 % [系统]",
        "b": "Released in 2026 [系统][网上]",
        "c": "Oil up 3.50% [网上]",
        "d": "Stable 252-day average [常识]",
        "e": "Stay cautious [推测]",
        "f": "Watch for five days [上次总结]",
        "g": "Up 15% [系统]",
        "h": "Gold at 2650.00 [网上]",
        "i": "Nasdaq 100 index [系统]",
        "j": "Treasury yield 4.25% [网上]",
        "k": "S&P 500 above 6000 [系统]",
        "l": "HY spread 3.10% [系统]",
    }
    mixed = dict(good_map)
    mixed["c"] = "Oil up 3.60% [网上]"
    mixed["g"] = "Up sharply [系统]"
    mixed["h"] = "Gold at 2650.00"
    mixed["i"] = "   "
    mixed["extra.path"] = "should be dropped"
    accepted, ok_n, bad_n, blocked = translate.validate_texts_detail(sources, mixed)
    assert ok_n == 8 and bad_n == 4 and accepted is not None
    assert "extra.path" not in accepted
    assert dict(blocked) == {"c": "数字", "g": "数字", "h": "来源标记", "i": "无译文"}

    bad_more = dict(good_map)
    bad_more["e"] = "x" * 81 + " [推测]"
    bad_more["j"] = "Yield 4,25% [网上]"
    bad_more["k"] = "S&P 500 above 6000 [网上]"
    accepted2, ok_n2, bad_n2, blocked2 = translate.validate_texts_detail(sources, bad_more, lang="en")
    assert ok_n2 == 9 and bad_n2 == 3 and accepted2 is not None
    assert dict(blocked2) == {"e": "长度", "j": "数字", "k": "来源标记"}

    mixed["j"] = "Yield missing [网上]"
    accepted3, ok_n3, bad_n3 = translate.validate_texts(sources, mixed)
    assert accepted3 is None and ok_n3 == 7 and bad_n3 == 5


def test_T4_french_comma_decimals_and_length_floor():
    # 法文小数逗号：2 位与 3 位小数均接受，通过后改回点号
    ok, norm = translate.check_and_normalize_numbers("中标利率 5.07%", "Taux de 5,07 %", lang="fr")
    assert ok and norm == "Taux de 5.07 %"
    ok, norm = translate.check_and_normalize_numbers("中标利率 4.985%", "Taux de 4,985 %", lang="fr")
    assert ok and norm == "Taux de 4.985 %"
    # 逗号后正好三位作千分位：通过且不改为点号
    ok, norm = translate.check_and_normalize_numbers("新增就业 5万 人", "50,000 emplois créés", lang="fr")
    assert ok and norm == "50,000 emplois créés"
    # 同句混用千分位逗号与三位小数逗号
    ok, norm = translate.check_and_normalize_numbers(
        "标普 500 站稳 6,100，利率 4.985%",
        "S&P 500 à 6,100 et taux à 4,985 %",
        lang="fr",
    )
    assert ok and norm == "S&P 500 à 6,100 et taux à 4.985 %"
    # 两种解释都不符：拒收
    ok, _ = translate.check_and_normalize_numbers("中标利率 4.985%", "Taux de 4,986 %", lang="fr")
    assert not ok
    # 英文仍不接受逗号小数
    ok, _ = translate.check_and_normalize_numbers("中标利率 5.07%", "Yield 5,07%", lang="en")
    assert not ok

    # 长度上限：max(原文 6 倍, 80)
    short_src = "波动"  # 2 字，6 倍为 12，上限取 80
    norm_ok, reason = translate.check_item(short_src, "V" * 80, lang="fr")
    assert reason is None and norm_ok == "V" * 80
    norm_bad, reason = translate.check_item(short_src, "V" * 81, lang="fr")
    assert norm_bad is None and reason == "长度"
    long_src = "一" * 20  # 20 字，6 倍为 120 > 80
    norm_ok2, reason2 = translate.check_item(long_src, "A" * 120, lang="en")
    assert reason2 is None and len(norm_ok2) == 120
    norm_bad2, reason2 = translate.check_item(long_src, "A" * 121, lang="en")
    assert norm_bad2 is None and reason2 == "长度"


def test_T4_scale_unit_conversion_and_percent_value_rules():
    good_cases = [
        ("美债拍卖规模 440亿 美元", "Treasury auction of $44 billion", "en"),
        ("美债拍卖规模 440亿 美元", "Treasury auction of $44B", "en"),
        ("美债拍卖规模 440亿 美元", "Adjudication de 44 milliards de dollars", "fr"),
        ("美债拍卖规模 440亿 美元", "米国債入札規模は440億ドル", "ja"),
        ("美债拍卖规模 440亿 美元", "Auction size 440 yi USD", "en"),
        ("净流出 1.2亿 美元", "Net outflow of $120 million", "en"),
        ("净流出 1.2亿 美元", "Sortie nette de 120 millions de dollars", "fr"),
        ("净流出 1.2亿 美元", "純流出は1.2億ドル", "ja"),
        ("新增就业 5万 人", "Added 50,000 jobs", "en"),
        ("新增就业 5万 人", "50 000 emplois créés", "fr"),
        ("新增就业 5万 人", "雇用増は5万人", "ja"),
        ("新增就业 5万 人", "Added 50 thousand jobs", "en"),
        ("总市值 1.5万亿 美元", "Market cap of $1.5 trillion", "en"),
        ("总市值 1.5万亿 美元", "Capitalisation de 1.5 mille milliards de dollars", "fr"),
        ("总市值 1.5万亿 美元", "時価総額は1.5兆ドル", "ja"),
        ("VIX 高于当日 80%分位", "VIX above the 80th percentile", "en"),
        ("VIX 高于当日 80%分位", "VIX au-dessus du 80e centile", "fr"),
        ("VIX 高于当日 80%分位", "VIX は当日80パーセンタイル超", "ja"),
        ("涨幅 1.25%", "Up 1.25 percentage points", "en"),
    ]
    for src, dst, lang in good_cases:
        assert translate.numbers_ok(src, dst, lang=lang), f"应通过: {src!r} -> {dst!r} ({lang})"

    bad_cases = [
        ("美债拍卖规模 440亿 美元", "Treasury auction of $440 billion", "en"),
        ("美债拍卖规模 440亿 美元", "Adjudication de 440 milliards de dollars", "fr"),
        ("美债拍卖规模 440亿 美元", "Treasury auction of $44 million", "en"),
        ("美债拍卖规模 440亿 美元", "米国債入札規模は44億ドル", "ja"),
        ("净流出 1.2亿 美元", "Net outflow of $1.2 billion", "en"),
        ("净流出 1.2亿 美元", "Net outflow of $12 million", "en"),
        ("新增就业 5万 人", "Added 5,000 jobs", "en"),
        ("新增就业 5万 人", "Added 5 thousand jobs", "en"),
        ("新增就业 5万 人", "Added 5 million jobs", "en"),
        ("总市值 1.5万亿 美元", "Market cap of $1.5 billion", "en"),
        ("VIX 高于当日 80%分位", "VIX above the 90th percentile", "en"),
        ("VIX 高于当日 80%分位", "VIX above the upper percentile", "en"),
    ]
    for src, dst, lang in bad_cases:
        assert not translate.numbers_ok(src, dst, lang=lang), f"应拒绝: {src!r} -> {dst!r} ({lang})"


def test_T4_blocked_reasons_logged_without_translation_text(tmp_path, gapi, capsys):
    day = sample_day(D2)
    env, _ = make_env(tmp_path, day=day)
    sources = translate.extract_texts(day)
    en_bad = {
        "one_line": "   ",                                               # 无译文（不进规则重译）
        "risk_view.reasons[0]": "VIX 99.99 low <T1> SECRET_BODY_NUM",    # 数字
        "drivers[0].text": "Tech led, 500 up 1.25% SECRET_BODY_TAG",     # 来源标记
        "changes[0].topic": "VERY_LONG_SECRET_TOPIC_" * 4,               # 长度 (>80)
    }
    # 第 1 轮：en 有 3 条被规则拦下、1 条无译文；fr 带法文逗号小数（5,07 % / 1,25%）；ja 全合格
    fr_comma = {
        "one_line": f"{D2} S&P 500 à 6 100,50, +1,25 % <T1>",
        "risk_view.reasons[0]": "VIX 15,20 stable <T1>",
    }
    gapi.script += lang_replies(sources, "EN", overrides=en_bad)
    gapi.script += lang_replies(sources, "FR", overrides=fr_comma)
    gapi.script += lang_replies(sources, "JA")
    # 第 2 轮：en 的 3 条规则拦下条目自动发给备用模型重译一次，其中 2 条救回，1 条（changes[0].topic）仍超长 -> 不再进入第 3 轮
    retry_batch = {k: sources[k] for k in ("risk_view.reasons[0]", "drivers[0].text", "changes[0].topic")}
    gapi.script.append(batch_slot_reply(
        retry_batch, "EN_RESCUE",
        overrides={"changes[0].topic": "STILL_TOO_LONG_SECRET_" * 5},
    ))

    fc = FakeClock()
    assert run_translate(env, sleep=fc.sleep, clock=fc) == 0
    assert fc.sleeps == [20]  # 第 2 轮重译 1 次后结束，不再进入第 3 轮
    assert len(gapi.requests) == 7  # 6 (第 1 轮) + 1 (第 2 轮备用重译)
    retry_req = gapi.requests[-1]
    assert retry_req["body"]["model"] == "gemini-3.8-flash"
    assert set(json.loads(retry_req["body"]["input"])) == {"t0", "t1", "t2"}

    out = capsys.readouterr().out
    en_line = next(l for l in out.splitlines() if "lang=en " in l)
    assert "rounds=2 batches=gemini-3.5-flash-lite:2,gemini-3.8-flash:1" in en_line
    assert "accepted=15 rejected=2 missing=1 result=ok" in en_line
    assert "blocked=changes[0].topic:长度" in en_line
    assert "one_line:无译文" not in en_line
    assert "SECRET_BODY" not in out and "VERY_LONG_SECRET_TOPIC" not in out and "STILL_TOO_LONG_SECRET" not in out

    doc = env.read("i18n", D2)
    assert doc["langs"]["en"]["missing"] == ["one_line"]
    assert "changes[0].topic" not in doc["langs"]["en"]["texts"]
    assert doc["langs"]["en"]["texts"]["risk_view.reasons[0]"].startswith("EN_RESCUE: ")
    assert "[系统]" in doc["langs"]["en"]["texts"]["risk_view.reasons[0]"]
    assert doc["langs"]["en"]["texts"]["drivers[0].text"].startswith("EN_RESCUE: ")
    assert "[网上]" in doc["langs"]["en"]["texts"]["drivers[0].text"]
    # 法文小数逗号已在保存前改为点号
    assert doc["langs"]["fr"]["texts"]["one_line"] == f"{D2} S&P 500 à 6 100.50, +1.25 % [系统]"
    assert doc["langs"]["fr"]["texts"]["risk_view.reasons[0]"] == "VIX 15.20 stable [系统]"


# ---------------------------------------------------------------- T5 (ai 侧)
def test_T5_public_scan_drops_only_flagged_language(tmp_path, gapi):
    day = sample_day(D2)
    env, _ = make_env(tmp_path, day=day)
    sources = translate.extract_texts(day)
    gapi.script += lang_replies(sources, "EN", overrides={"one_line": f"AIzaSyFakeKey123456 {sources['one_line']}"})
    gapi.script += lang_replies(sources, "FR", overrides={"one_line": f"see /home/ {sources['one_line']}"})
    gapi.script += lang_replies(sources, "JA")
    assert run_translate(env) == 1
    doc = env.read("i18n", D2)
    assert list(doc["langs"]) == ["ja"]


# ---------------------------------------------------------------- T6
def test_T6_changed_chinese_day_invalidates_all_old_translations(tmp_path, gapi):
    day1 = sample_day(D2, one_line=f"{D2} 初版结论 6,100.50 [系统]")
    env, _ = make_env(tmp_path, day=day1)
    src1 = translate.extract_texts(day1)
    for lang in ("en", "fr", "ja"):
        gapi.script += lang_replies(src1, lang.upper())
    assert run_translate(env) == 0
    assert set(env.read("i18n", D2)["langs"]) == {"en", "fr", "ja"}

    # 中文重跑后内容变化；此次只有 en 重译成功，fr 与 ja 两批主备均失败 -> 旧 fr/ja 一条都不保留
    day2 = sample_day(D2, one_line=f"{D2} 修订结论 6,150.25 [系统]")
    put(env.data / "days" / f"{D2}.json", day2)
    src2 = translate.extract_texts(day2)
    gapi.script += lang_replies(src2, "NEW_EN")
    gapi.script += [(500, {})] * 4  # fr: 2 批 × 主备
    gapi.script += [(429, {})] * 4  # ja: 2 批 × 主备
    assert run_translate(env) == 1
    doc = env.read("i18n", D2)
    assert doc["source_sha256"] == hashlib.sha256((env.data / "days" / f"{D2}.json").read_bytes()).hexdigest()
    assert list(doc["langs"]) == ["en"]
    assert "修订结论" in doc["langs"]["en"]["texts"]["one_line"] and doc["langs"]["en"]["texts"]["one_line"].startswith("NEW_EN: ")

    # 若再次变化且遇到 400 致命错误：旧 i18n 文件已被清除，不残留旧译文
    day3 = sample_day(D2, one_line=f"{D2} 第三版 6,200.00 [系统]")
    put(env.data / "days" / f"{D2}.json", day3)
    gapi.script.append((400, {"error": {"status": "INVALID_ARGUMENT"}}))
    assert run_translate(env) == 1
    assert not env.has("i18n", D2)


# ---------------------------------------------------------------- T7
@pytest.mark.parametrize("echo_resp", [
    gemini_reply({"t0": f"leaked {GEMINI_KEY}"}),
    (400, {"error": {"status": GEMINI_KEY, "message": f"invalid key {GEMINI_KEY}"}}),
    (200, json.dumps({"status": "completed", "steps": [{"type": "model_output", "content": [{"type": "text", "text": GEMINI_KEY}]}]}).replace("F", "\\u0046").encode()),
])
def test_T7_echoed_key_never_written_to_files_or_logs(tmp_path, gapi, capsys, echo_resp):
    day = sample_day(D2)
    env, _ = make_env(tmp_path, day=day)
    sources = translate.extract_texts(day)
    _, b2 = translate.split_batches(sources)
    # en 第 1 批回显密钥（占 15/17 > 1/3 -> en 不采用），第 2 批正常；fr/ja 全部正常
    gapi.script += [echo_resp, batch_slot_reply(b2, "EN_B2")]
    gapi.script += lang_replies(sources, "FR")
    gapi.script += lang_replies(sources, "JA")
    assert run_translate(env) == 1
    out = capsys.readouterr()
    assert GEMINI_KEY not in out.out + out.err
    for p in env.files():
        assert GEMINI_KEY not in p.read_text(encoding="utf-8")
    assert set(env.read("i18n", D2)["langs"]) == {"fr", "ja"}


# ---------------------------------------------------------------- T9
def _setup_run_ai_harness(tmp_path, py_code):
    tmp_path.mkdir(parents=True, exist_ok=True)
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
dur = float(args[0])
cmd = args[1:]
try:
    p = subprocess.run(cmd, timeout=dur)
    sys.exit(p.returncode)
except subprocess.TimeoutExpired:
    sys.exit(124)
""")
    (tmp_path / "py").write_text(py_code.format(py=sys.executable, lock=repr(str(lock)), out=repr(str(out))))
    for p in (bin_dir / "flock", bin_dir / "timeout", tmp_path / "py"):
        p.chmod(0o755)
    return bin_dir, out


def test_T9_run_ai_budget_skip_timeout_and_exit_code(tmp_path):
    script_text = (ROOT / "scripts/linux/run_ai.sh").read_text(encoding="utf-8")
    assert "6000" in script_text and "600" in script_text

    bin_dir, out = _setup_run_ai_harness(tmp_path / "over_budget", """#!{py}
import sys, time
cmd = next(a for a in sys.argv if a in ("prepare", "analyze", "translate"))
with open({out}, "a") as f:
    f.write(cmd + "\\n")
if cmd == "analyze":
    time.sleep(1.1)
""")
    env = dict(os.environ, PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}", AI_TRANSLATE_BUDGET_S="0")
    r = subprocess.run(["bash", str(tmp_path / "over_budget" / "run_ai.sh")], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert out.read_text().splitlines() == ["prepare", "analyze"]
    assert "跳过翻译" in r.stdout

    bin_dir, out = _setup_run_ai_harness(tmp_path / "over_timeout", """#!{py}
import sys, time
cmd = next(a for a in sys.argv if a in ("prepare", "analyze", "translate"))
with open({out}, "a") as f:
    f.write(cmd + "\\n")
if cmd == "translate":
    time.sleep(5)
""")
    env = dict(os.environ, PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}", AI_TRANSLATE_TIMEOUT_S="0.3")
    r = subprocess.run(["bash", str(tmp_path / "over_timeout" / "run_ai.sh")], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert out.read_text().splitlines() == ["prepare", "analyze", "translate"]
    assert "translate exit=124" in r.stdout

    bin_dir, out = _setup_run_ai_harness(tmp_path / "t_fail", """#!{py}
import sys
cmd = next(a for a in sys.argv if a in ("prepare", "analyze", "translate"))
with open({out}, "a") as f:
    f.write(cmd + "\\n")
if cmd == "translate":
    sys.exit(2)
""")
    env = dict(os.environ, PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    r = subprocess.run(["bash", str(tmp_path / "t_fail" / "run_ai.sh")], env=env, capture_output=True, text=True)
    assert r.returncode == 0 and out.read_text().splitlines() == ["prepare", "analyze", "translate"]

    bin_dir, out = _setup_run_ai_harness(tmp_path / "a_fail", """#!{py}
import sys
cmd = next(a for a in sys.argv if a in ("prepare", "analyze", "translate"))
with open({out}, "a") as f:
    f.write(cmd + "\\n")
if cmd == "analyze":
    sys.exit(1)
""")
    env = dict(os.environ, PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    r = subprocess.run(["bash", str(tmp_path / "a_fail" / "run_ai.sh")], env=env, capture_output=True, text=True)
    assert r.returncode == 1 and out.read_text().splitlines() == ["prepare", "analyze"]
