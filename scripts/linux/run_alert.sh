#!/usr/bin/env bash
# Python 在等锁失败时也要记录本地告警，因此不经 mw_begin。
set -euo pipefail
. "$(dirname "$(readlink -f "$0")")/_common.sh"
cd "$APP"
exec "$VENV_PY" -X utf8 -m tools.ops_alert --unit "$1"
