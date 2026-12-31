#!/usr/bin/env bash
# S19/S20 AI 每日分析与多语言翻译：持全局锁生成资料包（等锁上限 45 分钟），放锁后调用分析与翻译。日志写 systemd journal。
set -euo pipefail
SECONDS=0
. "$(dirname "$(readlink -f "$0")")/_common.sh"
AI_CFG="${AI_CFG:-/srv/mw/config/ai_local.json}"
AI_TRANSLATE_BUDGET_S="${AI_TRANSLATE_BUDGET_S:-6000}"
AI_TRANSLATE_TIMEOUT_S="${AI_TRANSLATE_TIMEOUT_S:-600}"
cd "$APP"
mw_stamp start || true
exec 9<"$LOCK"
if ! flock -w 2700 9; then
    echo "lock unavailable after 2700 s"
    exit 75
fi
mw_stamp lock_acquired || true
rc=0
"$VENV_PY" -X utf8 -m ai prepare --config "$AI_CFG" || rc=$?
exec 9<&-
mw_stamp lock_released || true
if (( rc != 0 )); then
    exit "$rc"
fi
"$VENV_PY" -X utf8 -m ai analyze --config "$AI_CFG" || rc=$?
if (( rc == 0 )); then
    elapsed=$SECONDS
    if (( elapsed > AI_TRANSLATE_BUDGET_S )); then
        echo "ai: 脚本已运行 ${elapsed}s（超过 ${AI_TRANSLATE_BUDGET_S}s），跳过翻译"
    else
        trc=0
        timeout -k 10 "$AI_TRANSLATE_TIMEOUT_S" "$VENV_PY" -X utf8 -m ai translate --config "$AI_CFG" || trc=$?
        mw_stamp "translate exit=$trc" || true
    fi
fi
mw_stamp "end exit=$rc" || true
exit "$rc"
