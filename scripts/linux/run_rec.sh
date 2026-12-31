#!/usr/bin/env bash
# 前瞻记录器（迁移设计 v5 §5.1、§6.2；审计第一批 M02 外层发布安全守卫）：
# mw-rec.timer 美东工作日 18:05 触发，等锁上限 10 分钟。
# 流程：拿锁 → timeout 180 precheck → 运行记录器（预检通过用原参数，失败加 --no-push）
#       → 仅预检通过时 timeout 180 postcheck（记录器非零也执行）→ 定退出码。
# 退出码：记录器非零取记录器退出码；否则预检失败、后检失败或守卫异常一律 76；拿锁失败 75。
set -euo pipefail
. "$(dirname "$(readlink -f "$0")")/_common.sh"

APP="${MW_REC_APP:-$APP}"
VENV_PY="${MW_REC_VENV_PY:-$VENV_PY}"
LOCK="${MW_REC_LOCK:-$LOCK}"
LOG_FILE="${MW_REC_LOG:-$APP/data/forward/logs/scheduler.log}"
LOCK_WAIT="${MW_REC_LOCK_WAIT:-600}"
BASE_PY="${MW_BASE_PY:-/srv/app/uv-python/cpython-3.12.14-linux-x86_64-gnu/bin/python3.12}"
GUARD_SCRIPT="${MW_REC_GUARD_SCRIPT:-$APP/tools/rec_site_guard.py}"
GUARD_TIMEOUT="${MW_REC_GUARD_TIMEOUT:-180}"

mw_begin "$LOG_FILE" "$LOCK_WAIT"
cd "$APP"

pre_rc=0
if [ -x "$BASE_PY" ]; then
    timeout "$GUARD_TIMEOUT" "$BASE_PY" -I -X utf8 "$GUARD_SCRIPT" precheck "--args-summary=$*" || pre_rc=$?
else
    echo "guard_precheck error=base_python_missing path=$BASE_PY"
    pre_rc=127
fi
echo "guard_precheck exit=$pre_rc"

rec_rc=0
if [ "$pre_rc" -eq 0 ]; then
    "$VENV_PY" -m fwd daily "$@" || rec_rc=$?
else
    "$VENV_PY" -m fwd daily --no-push "$@" || rec_rc=$?
fi
echo "fwd_daily exit=$rec_rc"

post_rc=0
if [ "$pre_rc" -eq 0 ]; then
    if [ -x "$BASE_PY" ]; then
        timeout "$GUARD_TIMEOUT" "$BASE_PY" -I -X utf8 "$GUARD_SCRIPT" postcheck --rec-exit "$rec_rc" || post_rc=$?
    else
        echo "guard_postcheck error=base_python_missing path=$BASE_PY"
        post_rc=127
    fi
    echo "guard_postcheck exit=$post_rc"
fi

if [ "$rec_rc" -ne 0 ]; then
    exit "$rec_rc"
fi
if [ "$pre_rc" -ne 0 ] || [ "$post_rc" -ne 0 ]; then
    exit 76
fi
exit 0
