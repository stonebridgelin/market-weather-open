#!/usr/bin/env bash
# 个股包装任务（迁移设计 v5 §5.1、§6.2）：mw-stocks.timer 美东工作日 18:50 触发，等锁上限 45 分钟。
# 对应 Windows 计划任务 market_weather_stocks：项目 .venv 运行 tools/stocks_job.py（子进程沿用同一解释器）。
set -euo pipefail
. "$(dirname "$(readlink -f "$0")")/_common.sh"
mw_begin /srv/mw/logs/stocks.log 2700
cd "$APP"
"$VENV_PY" tools/stocks_job.py "$@"
