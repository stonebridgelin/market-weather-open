#!/usr/bin/env bash
# S19：AI 分析完成后发布网站。持全局锁（等锁上限 15 分钟）只运行现有生成器。日志写 systemd journal。
set -euo pipefail
. "$(dirname "$(readlink -f "$0")")/_common.sh"
BASE_PY_CFG="${BASE_PY_CFG:-/srv/mw/config/base_python}"
WEB_CFG="${WEB_CFG:-/srv/mw/config/web_local.json}"
cd "$APP"
mw_stamp start || true
exec 9<"$LOCK"
if ! flock -w 900 9; then
    echo "lock unavailable after 900 s"
    exit 75
fi
mw_stamp lock_acquired || true
PY=""
if [[ -f "$BASE_PY_CFG" && -r "$BASE_PY_CFG" ]]; then
    IFS= read -r PY < "$BASE_PY_CFG" || true
fi
if [[ "$PY" != /* || ! -x "$PY" ]]; then
    echo "base_python 配置无效"
    exit 127
fi
rc=0
"$PY" -I -X utf8 web_build/build.py --config "$WEB_CFG" || rc=$?
mw_stamp "end exit=$rc" || true
exit "$rc"
