#!/usr/bin/env bash
# 发起人以 mw 身份逐条执行。串行锁和日志设置与日常任务共用。
set -euo pipefail
. "$(dirname "$(readlink -f "$0")")/_common.sh"
export WX_PRICE_SOURCE=yahoo WX_ENV_FILE=/dev/null WX_STORE=/srv/mw/store/wx_store
export WX_SEED_MERGED=/srv/seed/merged WX_SEED_TV=/srv/seed/tradingview
exec 3>&1
set +e
(
    set -e
    log=/srv/mw/logs/revise.log
    mw_begin "$log" 0
    cd "$APP"
    # 继承终端描述符，避免切换用户后重新打开管道。复制输出失败不能改写主命令状态。
    set +e
    "$VENV_PY" tools/store_revise.py "$@" 2>&1 | tee --output-error=warn -a "$log" >&3
    exit "${PIPESTATUS[0]}"
)
rc=$?
set -e
case $rc in
    75) echo "串行锁被占用，未执行" >&3 ;;
    0) echo "命令成功" >&3 ;;
    *) echo "命令失败（退出码 $rc），请核对修订日志、事务及行情" >&3 ;;
esac
exit "$rc"
