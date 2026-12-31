#!/usr/bin/env bash
# 单独的配置和状态文件，避免由系统默认定时器再次轮转。
set -euo pipefail
LOCK="${LOCK:-/srv/lock/run.lock}"
LOGROTATE_CFG="${LOGROTATE_CFG:-/etc/mw-logrotate.conf}"
LOGROTATE_STATE="${LOGROTATE_STATE:-/var/lib/logrotate/mw.status}"

exec 9<"$LOCK"
flock -n 9 || {
    rc=$?
    if [[ "$rc" == 1 ]]; then
        echo "busy skip"
        exit 0
    fi
    exit "$rc"
}
logrotate -s "$LOGROTATE_STATE" "$LOGROTATE_CFG"
