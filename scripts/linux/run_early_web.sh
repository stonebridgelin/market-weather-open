#!/usr/bin/env bash
# 全局锁内检查早间窗口，只执行网站构建。
set -euo pipefail
. "$(dirname "$(readlink -f "$0")")/_common.sh"
BASE_PY_CFG="${BASE_PY_CFG:-/srv/mw/config/base_python}"
EARLY_CFG="${EARLY_CFG:-/srv/mw/config/early_local.json}"
WEB_CFG="${WEB_CFG:-/srv/mw/config/web_local.json}"
FWD_DATA_DIR="${FWD_DATA_DIR:-data/forward}"
mw_begin /srv/mw/web-work/logs/web.log 60
cd "$APP"
TARGET_DATE="$(TZ=America/New_York date +%F 2>/dev/null)" || TARGET_DATE=""
TARGET_DATE_VALID="false"
DATE_PARSER="bsd"
if [[ "$(TZ=America/New_York date -d '2000-01-02' +%F 2>/dev/null || true)" == "2000-01-02" ]]; then
    DATE_PARSER="gnu"
fi
if [[ "$TARGET_DATE" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]]; then
    if [[ "$DATE_PARSER" == "gnu" ]]; then
        ROUND_TRIP_DATE="$(TZ=America/New_York date -d "$TARGET_DATE" +%F 2>/dev/null || true)"
    else
        ROUND_TRIP_DATE="$(TZ=America/New_York date -j -f '%Y-%m-%d' "$TARGET_DATE" +%F 2>/dev/null || true)"
    fi
    if [[ "$ROUND_TRIP_DATE" == "$TARGET_DATE" ]]; then
        TARGET_DATE_VALID="true"
    fi
fi
if [[ "$TARGET_DATE_VALID" != "true" ]]; then
    echo "early_web skipped: invalid ET date" || true
    exit 0
fi

gate_rc=0
result=$("$VENV_PY" -X utf8 -m tools.early_web_gate --config "$EARLY_CFG" \
    --web-config "$WEB_CFG" --fwd-data-dir "$FWD_DATA_DIR" --date "$TARGET_DATE") || gate_rc=$?
reason=gate_error
if [[ "${result##*$'\n'}" =~ '"reason"':[[:space:]]*'"'([a-z_]+)'"' ]]; then
    reason="${BASH_REMATCH[1]}"
fi
mw_stamp "early_web gate $reason" || true
if (( gate_rc == 10 )); then
    exit 0
elif (( gate_rc != 0 )); then
    exit "$gate_rc"
fi
echo "early_web build start" || true
build_rc=0
base_error=""
PY=""
if [[ ! -f "$BASE_PY_CFG" || ! -r "$BASE_PY_CFG" ]]; then
    base_error="配置缺失或不可读"
elif IFS= read -r -d '' PY < "$BASE_PY_CFG"; then
    # 以 NUL 为界读整个文件。正常文本应当先遇到文件末尾。
    base_error="配置含无效字符"
else
    PY=${PY%$'\n'}
    if [[ "$PY" == *$'\n'* ]]; then
        base_error="配置只能有一行"
    elif [[ "$PY" != /* ]]; then
        base_error="需要绝对路径"
    elif [[ ! -f "$PY" ]]; then
        base_error="解释器文件不存在"
    elif [[ ! -x "$PY" ]]; then
        base_error="解释器不可执行"
    fi
fi
if [[ -n "$base_error" ]]; then
    echo "base_python $base_error" || true
    build_rc=127
else
    "$PY" -I -X utf8 web_build/build.py --config "$WEB_CFG" || build_rc=$?
fi
mw_stamp "early_web build exit $build_rc" || true
exit "$build_rc"
