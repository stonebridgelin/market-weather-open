"""部署前补齐 G1（ntfy 主题独立秘密文件注入）与 G2（EARLY_MODE=off 及配置缺失回退）测试。"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from early import late as early_late, notify, run as early_run, state
from early.tests._helpers import (
    append_payload,
    append_wprime_main_row,
    make_env,
    make_lock_file,
    make_valid_compare_line,
    write_b0_inputs_files,
    write_topic_file,
    write_valid_research_init,
)


def _setup_live_env(tmp_path: Path, *, topic_file: str | None, notify_enabled: bool = True):
    fwd_dir = tmp_path / "forward"
    sdir = tmp_path / "shadow"
    lock_file = make_lock_file(tmp_path / "run.lock")
    env = make_env(fwd_dir)
    st_dir = sdir / "shadow_test"
    st_dir.mkdir(parents=True, exist_ok=True)
    # 写入 5 个有效比对日以满足 live 准入
    cmp_lines = [make_valid_compare_line(f"2026-11-{d:02d}") for d in (2, 3, 4, 5, 6)]
    (st_dir / "compare.jsonl").write_text("\n".join(json.dumps(r) for r in cmp_lines) + "\n", encoding="utf-8")

    b0_cfg = write_b0_inputs_files(
        tmp_path / "b0_cfg",
        backtest_rows=[
            {"date": "2026-12-04", "w_prime": 0, "g2": 0, "a_prime": 4, "n_prime": 0, "tier": "none", "source": "backtest", "spx_close": 5000.0},
        ],
        d_launch="2026-12-07",
    )
    write_valid_research_init(sdir, warmup_end_date="2026-12-04")
    cfg = {
        "EARLY_MODE": "live",
        "NOTIFY_ENABLED": notify_enabled,
        "OPS_ALERT_ENABLED": True,
        "SHADOW_LOG_ENABLED": True,
        "TREND_DISPLAY_ENABLED": False,
        "ntfy_url": "https://ntfy.sh",
        "ntfy_allowed_hosts": ["ntfy.sh"],
        "site_url": "https://example.invalid",
        "project_b0_inputs": b0_cfg,
    }
    if topic_file is not None:
        cfg["ntfy_topic_file"] = topic_file
    return fwd_dir, sdir, lock_file, env, cfg


@pytest.mark.parametrize(
    "case",
    [
        "missing_file",
        "symlink",
        "perm_0644",
        "perm_0660",
        "perm_0700",
        "perm_0641",
        "multiline",
        "empty",
        "whitespace",
        "bad_chars_slash",
        "bad_chars_dotdot",
        "placeholder",
        "plaintext_only",
    ],
)
def test_g1_topic_file_invalid_cases_and_no_secret_leak(tmp_path, case):
    """G1：各种不合规主题文件一律拒绝，报错只说“主题文件不合规”，且绝不泄露主题明文。"""
    secret_val = "SuperSecretTopic_987654"
    cfg: dict = {
        "ntfy_url": "https://ntfy.sh",
        "ntfy_allowed_hosts": ["ntfy.sh"],
    }
    if case == "missing_file":
        cfg["ntfy_topic_file"] = str(tmp_path / "nonexistent_topic")
    elif case == "symlink":
        real_f = tmp_path / "real_topic"
        write_topic_file(real_f, secret_val, mode=0o600)
        link_f = tmp_path / "link_topic"
        link_f.symlink_to(real_f)
        cfg["ntfy_topic_file"] = str(link_f)
    elif case == "perm_0644":
        cfg["ntfy_topic_file"] = write_topic_file(tmp_path / "t644", secret_val, mode=0o644)
    elif case == "perm_0660":
        cfg["ntfy_topic_file"] = write_topic_file(tmp_path / "t660", secret_val, mode=0o660)
    elif case == "perm_0700":
        cfg["ntfy_topic_file"] = write_topic_file(tmp_path / "t700", secret_val, mode=0o700)
    elif case == "perm_0641":
        cfg["ntfy_topic_file"] = write_topic_file(tmp_path / "t641", secret_val, mode=0o641)
    elif case == "multiline":
        p = tmp_path / "t_multi"
        p.write_text(f"{secret_val}\nsecond-line\n", encoding="utf-8")
        os.chmod(p, 0o600)
        cfg["ntfy_topic_file"] = str(p)
    elif case == "empty":
        p = tmp_path / "t_empty"
        p.write_text("\n", encoding="utf-8")
        os.chmod(p, 0o600)
        cfg["ntfy_topic_file"] = str(p)
    elif case == "whitespace":
        p = tmp_path / "t_ws"
        p.write_text(f" {secret_val} \n", encoding="utf-8")
        os.chmod(p, 0o600)
        cfg["ntfy_topic_file"] = str(p)
    elif case == "bad_chars_slash":
        p = tmp_path / "t_slash"
        p.write_text(f"{secret_val}/extra\n", encoding="utf-8")
        os.chmod(p, 0o600)
        cfg["ntfy_topic_file"] = str(p)
    elif case == "bad_chars_dotdot":
        p = tmp_path / "t_dotdot"
        p.write_text("foo..bar\n", encoding="utf-8")
        os.chmod(p, 0o600)
        cfg["ntfy_topic_file"] = str(p)
    elif case == "placeholder":
        cfg["ntfy_topic_file"] = write_topic_file(tmp_path / "t_ph", "<placeholder>", mode=0o600)
    elif case == "plaintext_only":
        cfg["ntfy_topic"] = secret_val

    with pytest.raises(notify.EndpointError) as exc_info:
        notify.validate_ntfy_endpoint(cfg)
    assert str(exc_info.value) == "主题文件不合规"
    assert secret_val not in str(exc_info.value)

    # 合规权限 0640 / 0600 / 0400 均通过
    for ok_mode in (0o640, 0o600, 0o400):
        ok_p = write_topic_file(tmp_path / f"ok_{oct(ok_mode)}", secret_val, mode=ok_mode)
        ep, tp, _ = notify.validate_ntfy_endpoint({**cfg, "ntfy_topic_file": ok_p})
        assert tp == secret_val and ep.endswith(f"/{secret_val}")


def test_g1_notify_disabled_does_not_require_topic_file(tmp_path):
    """G1：NOTIFY_ENABLED=false 时不要求主题文件存在，早晚流程均正常完成且不告警。"""
    fwd_dir, sdir, lock_file, env, cfg = _setup_live_env(
        tmp_path, topic_file=str(tmp_path / "missing_topic_file"), notify_enabled=False
    )
    wdir = fwd_dir / "wprime"
    append_payload(fwd_dir, "2026-12-07")
    append_wprime_main_row(wdir, "2026-12-07", W_prime=0, L1=0, L2=0, L3=0, G2=0)
    append_payload(fwd_dir, "2026-12-08")

    posted: list[str] = []

    def runner(target_wdir: Path, isolated: bool):
        append_wprime_main_row(target_wdir, "2026-12-08", W_prime=1, L1=1, L2=1, L3=0, G2=0)
        return {"status": "ok"}

    res = early_run.run_early(
        cfg,
        fwd_data_dir=fwd_dir,
        target_date="2026-12-08",
        lock_path=lock_file,
        shadow_dir=sdir,
        is_trading_day_fn=lambda _d: True,
        wprime_runner=runner,
        research_fetcher=lambda _d, _p: (5100.0, 3.2),
        poster=lambda u, *_: (posted.append(u), (True, 200, "ok"))[1],
        env=env,
    )
    assert res["exit_code"] == 0
    assert posted == []
    assert not (sdir / "ops_alerts.jsonl").exists()
    assert (sdir / "shadow_log.csv").is_file()

    # 晚间 --notify 在 NOTIFY_ENABLED=false 时也不要求文件存在
    late_res = early_late.run_late_notify(
        cfg,
        shadow_dir=sdir,
        is_trading_day_fn=lambda _d: True,
        fwd_data_dir=fwd_dir,
        env=env,
    )
    assert late_res["exit_code"] == 0
    assert "endpoint_error" not in late_res["notify"]
    assert not (sdir / "ops_alerts.jsonl").exists()


def test_g1_notify_enabled_with_bad_topic_file_alerts_locally_keeps_calc_and_hides_secret(tmp_path, capsys):
    """G1：NOTIFY_ENABLED=true 但主题文件不合规时，不发市场通知、只发本地运维告警，计算和影子记录照常进行，日志中不出现主题。"""
    secret_val = "VerySecretTopic_NoLeak_42"
    bad_file = write_topic_file(tmp_path / "bad_perm_topic", secret_val, mode=0o644)
    fwd_dir, sdir, lock_file, env, cfg = _setup_live_env(tmp_path, topic_file=bad_file, notify_enabled=True)
    wdir = fwd_dir / "wprime"
    append_payload(fwd_dir, "2026-12-07")
    append_wprime_main_row(wdir, "2026-12-07", W_prime=0, L1=0, L2=0, L3=0, G2=0)
    append_payload(fwd_dir, "2026-12-08")

    posted: list[str] = []

    def runner(target_wdir: Path, isolated: bool):
        append_wprime_main_row(target_wdir, "2026-12-08", W_prime=1, L1=1, L2=1, L3=0, G2=0)
        return {"status": "ok"}

    res = early_run.run_early(
        cfg,
        fwd_data_dir=fwd_dir,
        target_date="2026-12-08",
        lock_path=lock_file,
        shadow_dir=sdir,
        is_trading_day_fn=lambda _d: True,
        wprime_runner=runner,
        research_fetcher=lambda _d, _p: (5100.0, 3.2),
        poster=lambda u, *_: (posted.append(u), (True, 200, "ok"))[1],
        env=env,
    )
    captured = capsys.readouterr()
    assert res["exit_code"] == 0
    # 市场通知未发出
    assert posted == []
    assert res["notify"]["sent"] == 0
    assert res["notify"]["endpoint_error"] == "主题文件不合规"
    assert res["notify"]["local_ops_alert"] == "主题文件不合规"
    # 计算和影子记录照常完成
    assert (sdir / "shadow_log.csv").is_file()
    assert (sdir / "research_inputs.jsonl").is_file()
    # 本地运维告警已落盘且输出到 stderr
    alert_file = sdir / "ops_alerts.jsonl"
    assert alert_file.is_file()
    alert_text = alert_file.read_text(encoding="utf-8")
    assert "主题文件不合规" in alert_text
    assert "主题文件不合规" in captured.err
    # 所有日志、stderr、返回值中绝不出现主题明文
    assert secret_val not in alert_text
    assert secret_val not in captured.err
    assert secret_val not in captured.out
    assert secret_val not in json.dumps(res, ensure_ascii=False)


def test_g2_early_mode_off_and_missing_config_cli_zero_writes(tmp_path):
    """G2：EARLY_MODE=off 及 early_local.json 缺失时，early.run 与 early.late 全子命令均以 0 退出且不写任何文件。"""
    sdir = tmp_path / "shadow"
    fwd_dir = tmp_path / "forward"
    off_cfg = tmp_path / "early_off.json"
    off_cfg.write_text(json.dumps({"EARLY_MODE": "off", "shadow_dir": str(sdir)}), encoding="utf-8")
    missing_cfg = tmp_path / "missing_early_local.json"

    for label, cfg_path, expect_warn in (("off", off_cfg, False), ("missing", missing_cfg, True)):
        cmds = [
            [sys.executable, "-m", "early.run", "--config", str(cfg_path), "--fwd-data-dir", str(fwd_dir)],
            [sys.executable, "-m", "early.late", "--locked", "--config", str(cfg_path), "--fwd-data-dir", str(fwd_dir), "--wprime-rc", "0"],
            [sys.executable, "-m", "early.late", "--verify-web", "--config", str(cfg_path), "--fwd-data-dir", str(fwd_dir), "--wprime-rc", "0"],
            [sys.executable, "-m", "early.late", "--notify", "--config", str(cfg_path), "--fwd-data-dir", str(fwd_dir)],
        ]
        for cmd in cmds:
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
            assert proc.returncode == 0, f"{label} {cmd} failed: {proc.stderr}"
            out_lines = [l for l in proc.stdout.splitlines() if l.strip()]
            assert len(out_lines) == 1
            payload = json.loads(out_lines[0])
            assert payload["status"] == "off"
            if expect_warn:
                assert "WARNING" in proc.stderr
        assert not sdir.exists()


@pytest.mark.parametrize("mode_case,want_build_rc", [("off", 0), ("off", 3), ("missing_cfg", 2)])
def test_g2_run_web_sh_offline_e2e_off_and_missing_config_preserves_build_rc_and_writes_nothing(
    tmp_path, mode_case, want_build_rc
):
    """G2 离线端到端：按真实 run_web.sh 晚间完整流程依次执行，确认 off/缺失配置时 shadow/通知日志/队列均无新增，build_rc 原样返回。"""
    repo_root = Path(__file__).resolve().parents[2]
    orig_script = repo_root / "scripts" / "linux" / "run_web.sh"

    work = tmp_path / "run_web_e2e"
    scripts_dir = work / "scripts" / "linux"
    scripts_dir.mkdir(parents=True)
    shadow_dir = work / "shadow"
    shadow_dir.mkdir(parents=True)
    log_file = work / "web.log"

    # 造一个极简 _common.sh：只提供 APP、VENV_PY、mw_begin、mw_stamp（与生产行为同结构，离线可跑）
    fake_venv_py = work / "fake_venv_py.sh"
    fake_build_py = work / "fake_build_py.sh"
    call_log = work / "calls.log"

    # fake_venv_py.sh：拦截 -m wprime daily（记日志返回 0），对 -m early.late 转发给真实 Python 执行！
    fake_venv_py.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        f'echo "VENV $*" >> "{call_log}"\n'
        'if [[ "$*" == *"-m wprime daily"* ]]; then\n'
        "  exit 0\n"
        "fi\n"
        f'exec "{sys.executable}" "$@"\n',
        encoding="utf-8",
    )
    os.chmod(fake_venv_py, 0o755)

    # fake_build_py.sh：模拟 web_build/build.py 返回指定 want_build_rc
    fake_build_py.write_text(
        "#!/usr/bin/env bash\n"
        f'echo "BUILD $*" >> "{call_log}"\n'
        f"exit {want_build_rc}\n",
        encoding="utf-8",
    )
    os.chmod(fake_build_py, 0o755)

    common_sh = scripts_dir / "_common.sh"
    common_sh.write_text(
        f'APP="{repo_root}"\n'
        f'VENV_PY="{fake_venv_py}"\n'
        f'mw_begin() {{ exec 9>"{work}/run.lock"; }}\n'
        'mw_stamp() { :; }\n',
        encoding="utf-8",
    )

    # 复制真实 run_web.sh，用配置指定 fake_build_py 以便离线返回指定 build_rc
    patched_script = scripts_dir / "run_web.sh"
    script_text = orig_script.read_text(encoding="utf-8")
    base_cfg = tmp_path / "base_python"
    base_cfg.write_text(f"{fake_build_py}\n", encoding="utf-8")
    patched_script.write_text(script_text, encoding="utf-8")
    os.chmod(patched_script, 0o755)

    cfg_path = work / "early_local.json"
    if mode_case == "off":
        cfg_path.write_text(
            json.dumps({"EARLY_MODE": "off", "shadow_dir": str(shadow_dir), "NOTIFY_ENABLED": True}),
            encoding="utf-8",
        )
    # missing_cfg 时不创建 cfg_path

    env = dict(os.environ)
    env["BASE_PY_CFG"] = str(base_cfg)
    env["EARLY_CFG"] = str(cfg_path)
    proc = subprocess.run(
        ["bash", str(patched_script)],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == want_build_rc, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    assert sum(line.startswith("BUILD ") for line in call_log.read_text().splitlines()) == 1
    # 确认早晚全部三个钩子均以 0 退出
    assert "early.late --locked exit 0" in proc.stdout
    assert "early.late --verify-web exit 0" in proc.stdout
    assert "early.late --notify exit 0" in proc.stdout
    assert f"build.py exit {want_build_rc}" in proc.stdout
    if mode_case == "missing_cfg":
        assert "WARNING" in proc.stderr
    # 确认 shadow 目录、通知日志、队列均没有任何新增文件
    assert list(shadow_dir.rglob("*")) == []
    assert not log_file.exists()
