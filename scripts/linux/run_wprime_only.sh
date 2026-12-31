#!/usr/bin/env bash
# 网站服务的临时兜底入口。沿用网站日志、全局锁和 45 分钟等锁上限。
# 附加参数原样传给 W′ 记录器，退出码取自 W′ 记录器。
set -euo pipefail
. "$(dirname "$(readlink -f "$0")")/_common.sh"
mw_begin /srv/mw/web-work/logs/web.log 2700
cd "$APP"
"$VENV_PY" -X utf8 -m wprime daily "$@"
