#!/usr/bin/env bash
# 记录器公开克隆发布安全守卫：人工解除入口（审计第一批 M02）。
# 用法：scripts/linux/rec_guard_release.sh --by <操作人> --ref <处置单路径> --reviewed <已核对提交清单文件>
# 与记录器共用运行锁（/srv/lock/run.lock，等锁上限 60 秒，拿不到退出 75、不做任何改动）。
set -euo pipefail
. "$(dirname "$(readlink -f "$0")")/_common.sh"

APP="${MW_REC_APP:-$APP}"
LOCK="${MW_REC_LOCK:-$LOCK}"
LOCK_WAIT="${MW_REC_GUARD_LOCK_WAIT:-60}"
BASE_PY="${MW_BASE_PY:-/srv/app/uv-python/cpython-3.12.14-linux-x86_64-gnu/bin/python3.12}"
GUARD_SCRIPT="${MW_REC_GUARD_SCRIPT:-$APP/tools/rec_site_guard.py}"
GUARD_TIMEOUT="${MW_REC_GUARD_TIMEOUT:-180}"

mw_stamp release_start
exec 9<"$LOCK"
if ! flock -w "$LOCK_WAIT" 9; then
    echo "lock unavailable after $LOCK_WAIT s" >&2
    exit 75
fi
mw_stamp lock_acquired

cd "$APP"
if [ ! -x "$BASE_PY" ]; then
    echo "guard_release error=base_python_missing path=$BASE_PY" >&2
    exit 76
fi

rc=0
timeout "$GUARD_TIMEOUT" "$BASE_PY" -I -X utf8 "$GUARD_SCRIPT" release "$@" || rc=$?
mw_stamp "release_end exit=$rc"
exit "$rc"
