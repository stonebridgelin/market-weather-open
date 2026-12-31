#!/usr/bin/env bash
# 记录器公开克隆发布安全守卫：回退前完整只读预检入口（审计第一批 M02，R5-N03）。
# 与记录器共用运行锁（/srv/lock/run.lock，等锁上限 60 秒，拿不到退出 75）。
# 严格只读：不创建 RUNNING.json、不写标记、不写任何文件。
set -euo pipefail
. "$(dirname "$(readlink -f "$0")")/_common.sh"

APP="${MW_REC_APP:-$APP}"
LOCK="${MW_REC_LOCK:-$LOCK}"
LOCK_WAIT="${MW_REC_GUARD_LOCK_WAIT:-60}"
BASE_PY="${MW_BASE_PY:-/srv/app/uv-python/cpython-3.12.14-linux-x86_64-gnu/bin/python3.12}"
GUARD_SCRIPT="${MW_REC_GUARD_SCRIPT:-$APP/tools/rec_site_guard.py}"
GUARD_TIMEOUT="${MW_REC_GUARD_TIMEOUT:-180}"

exec 9<"$LOCK"
if ! flock -w "$LOCK_WAIT" 9; then
    echo "lock unavailable after $LOCK_WAIT s" >&2
    exit 75
fi

cd "$APP"
if [ ! -x "$BASE_PY" ]; then
    echo "guard_rollback_check error=base_python_missing path=$BASE_PY" >&2
    exit 76
fi

rc=0
timeout "$GUARD_TIMEOUT" "$BASE_PY" -I -X utf8 "$GUARD_SCRIPT" rollback-check "$@" || rc=$?
exit "$rc"
