#!/bin/bash
# 部署时由 root 安装。只以 mw 身份导出，禁止从工作树直接授予 sudo 权限。
set -euo pipefail
export LC_ALL=C PATH=/usr/bin:/bin
cd /srv/backup/mw
pattern='^mw-backup-(anomaly-)?[0-9]{8}T[0-9]{6}Z(-[0-9a-f]{8})?\.tar\.gz$'

complete_pair() {
    [[ "$1" =~ $pattern && -f "$1" && ! -L "$1" && -f "$1.sha256" && ! -L "$1.sha256" ]]
}

case "${1:-}" in
    list)
        [[ $# == 1 ]] || exit 2
        for name in mw-backup-*.tar.gz; do
            if complete_pair "$name"; then
                printf '%s\n' "$name"
            fi
        done
        ;;
    cat)
        [[ $# == 2 ]] || exit 2
        complete_pair "${2%.sha256}" || exit 1
        exec /bin/cat -- "$2"
        ;;
    *) exit 2 ;;
esac
