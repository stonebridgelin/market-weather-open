#!/usr/bin/env bash
# 网站生成器（迁移设计 v5 §5.1、§6.2）：mw-web.timer 美东工作日 22:40 触发，等锁上限 45 分钟（执行时限 1 h 含等锁）。
# 与 Windows web_build\run_web.bat 同序：① 项目 .venv 运行 W′ 记录（退出码只记日志，不影响后续）；
# ② uv 基础解释器 -I -X utf8 运行生成器（只用标准库、不用 .venv；日历门子进程由 build.py 自取 .venv/bin/python）。
# 退出码为生成器的退出码：0 远端已最新；1 本次跳过；2 停发；3 已提交未推送。附加参数原样传给生成器（如 --no-push）。
set -euo pipefail
. "$(dirname "$(readlink -f "$0")")/_common.sh"
BASE_PY_CFG="${BASE_PY_CFG:-/srv/mw/config/base_python}"
EARLY_CFG="${EARLY_CFG:-/srv/mw/config/early_local.json}"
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
mw_begin /srv/mw/web-work/logs/web.log 2700
cd "$APP"
wp_rc=0
"$VENV_PY" -X utf8 -m wprime daily || wp_rc=$?
echo "wprime exit $wp_rc" || true
late_locked_rc=0
late_verify_rc=0
if [[ "$TARGET_DATE_VALID" == "true" ]]; then
    "$VENV_PY" -X utf8 -m early.late --locked --config "$EARLY_CFG" --wprime-rc "$wp_rc" --date "$TARGET_DATE" || late_locked_rc=$?
else
    echo "early.late steps skipped: invalid ET date" || true
fi
echo "early.late --locked exit $late_locked_rc" || true
build_rc=0
# 只影响构建步骤。日志写入失败也不能跳过后续验证、放锁与通知。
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
    "$PY" -I -X utf8 web_build/build.py --config /srv/mw/config/web_local.json "$@" || build_rc=$?
fi
echo "build.py exit $build_rc" || true
if [[ "$TARGET_DATE_VALID" == "true" ]]; then
    "$VENV_PY" -X utf8 -m early.late --verify-web --config "$EARLY_CFG" --wprime-rc "$wp_rc" --date "$TARGET_DATE" || late_verify_rc=$?
fi
echo "early.late --verify-web exit $late_verify_rc" || true
exec 9<&-
mw_stamp lock_released || true
late_notify_rc=0
"$VENV_PY" -X utf8 -m early.late --notify --config "$EARLY_CFG" || late_notify_rc=$?
echo "early.late --notify exit $late_notify_rc" || true
exit "$build_rc"
