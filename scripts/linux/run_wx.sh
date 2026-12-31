#!/usr/bin/env bash
# 行业包装任务（迁移设计 v5 §5.1、§5.3、§6.2）：mw-wx.timer 美东工作日 22:15 触发，等锁上限 45 分钟。
# 对应 Windows 计划任务 market_weather_wx：项目 .venv 运行 tools/wx_job.py。行情源显式 yahoo（不启用 massive，
# 不读凭据文件）；STORE 与两个种子目录显式覆盖 wx/config.py 的 Windows 盘符回退（静态清单 §2、运维 0C 处置）。
set -euo pipefail
. "$(dirname "$(readlink -f "$0")")/_common.sh"
export WX_PRICE_SOURCE=yahoo WX_ENV_FILE=/dev/null WX_STORE=/srv/mw/store/wx_store
export WX_SEED_MERGED=/srv/seed/merged WX_SEED_TV=/srv/seed/tradingview
mw_begin /srv/mw/logs/wx.log 2700
cd "$APP"
"$VENV_PY" tools/wx_job.py "$@"
