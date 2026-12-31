# 四个入口脚本共用的部分（迁移设计 v5 §5.2、§5.3、§6.2）。由 run_*.sh 以 source 引入，不单独执行。
# 只做：固定解释器路径、进程环境、日志追加、串行锁、结束前记录内存峰值；退出码原样返回。
APP=/srv/app/market_weather
VENV_PY="$APP/.venv/bin/python"
LOCK=/srv/lock/run.lock
export TZ=Etc/GMT+7 LC_ALL=C.UTF-8 LANG=C.UTF-8 PYTHONIOENCODING=utf-8
export PYTHONDONTWRITEBYTECODE=1 XDG_CACHE_HOME=/srv/mw/cache TMPDIR=/srv/mw/tmp

mw_stamp() {
    printf '%s utc=%s et=%s\n' "$1" "$(TZ=UTC date --iso-8601=seconds)" "$(TZ=America/New_York date --iso-8601=seconds)"
}

# 0E 偏离 2：单元结束前记录本服务 cgroup 的内存峰值（cgroup v2 memory.peak）；不可得记 n/a。
mw_mem_peak() {
    local cg
    cg=$(sed -n 's/^0:://p' /proc/self/cgroup 2>/dev/null || true)
    if [ -n "$cg" ] && [ -r "/sys/fs/cgroup$cg/memory.peak" ]; then
        printf 'memory_peak_bytes=%s cgroup=%s\n' "$(cat "/sys/fs/cgroup$cg/memory.peak")" "$cg"
    else
        printf 'memory_peak_bytes=n/a\n'
    fi
}

mw_finish() {
    local code=$?
    mw_mem_peak || true
    mw_stamp "end exit=$code" || true
    exit "$code"
}

# 用法：mw_begin <日志文件> <等锁秒数>
mw_begin() {
    mkdir -p "$(dirname "$1")"
    exec >>"$1" 2>&1
    trap mw_finish EXIT
    mw_stamp start
    exec 9<"$LOCK"                      # 只打开已存在的锁文件：不存在即失败退出，不自建（§5.2）
    local service start finish elapsed=unknown result=acquired
    service="${0##*/}"
    printf 'service=%s wait_seconds=0 result=waiting\n' "$service" || true
    start=$(date +%s 2>/dev/null) || start=unknown
    flock -w "$2" 9 || result=busy
    finish=$(date +%s 2>/dev/null) || finish=unknown
    if [[ "$start" =~ ^[0-9]{1,12}$ && "$finish" =~ ^[0-9]{1,12}$ ]] && (( 10#$finish >= 10#$start )); then
        elapsed=$((10#$finish - 10#$start))
        if (( elapsed >= 600 )); then
            echo "运维告警：service=$service 等锁 $elapsed 秒" || true
        fi
    fi
    printf 'service=%s wait_seconds=%s result=%s\n' "$service" "$elapsed" "$result" || true
    if [[ "$result" == busy ]]; then
        echo "lock unavailable after $2 s"
        exit 75
    fi
    mw_stamp lock_acquired
}
