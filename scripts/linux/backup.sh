#!/usr/bin/env bash
# 每日备份入口（迁移设计 v5 §9；部署与切换合并卡 §3.3）：mw-backup.timer 美东 23:50 触发，取同一把串行锁，等锁上限 45 分钟。
set -euo pipefail
. "$(dirname "$(readlink -f "$0")")/_common.sh"
. "$(dirname "$(readlink -f "$0")")/backup_core.sh"
mw_begin /srv/mw/logs/backup.log 2700
# 检查失败只写日志。保留原备份命令的 errexit 语义，失败时绝不进入发送阶段。
(cd "$APP" && "$VENV_PY" -X utf8 -m tools.ops_alert --disk-locked /srv/backup/mw /srv/mw/data) ||
    echo "ops_alert 磁盘检查或入队失败" >&2 || true
# 清理失败只记日志，不得影响归档本身及其退出码。
(cd "$APP" && "$VENV_PY" -X utf8 tools/prune_job_archive.py --data /srv/mw/data) ||
    echo "prune_job_archive 运行归档清理失败" >&2 || true
mw_backup /srv/mw /srv/mr/out /srv/backup/mw 7
exec 9<&-
(cd "$APP" && "$VENV_PY" -X utf8 -m tools.ops_alert --flush) ||
    echo "ops_alert 发送失败" >&2 || true
