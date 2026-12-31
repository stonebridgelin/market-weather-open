# 每日备份主体（迁移设计 v5 §9；部署与切换合并卡 §3.3）。由 backup.sh 以 source 引入，不单独执行、不取锁。
# 打包 data、store、web-work 与 mr 输出指针当前指向的目录；两个网站克隆只带未推送提交（git bundle，无则跳过）。
# 先写 .partial，校验通过后才改名为正式文件；成功后才清理旧备份，失败不动已有备份。
# 关键路径（审查修复 R1 M03）：缺失即失败；经符号链接到达的按真实内容另存 resolved/ 并记入清单。
# 先从 origin 刷新 main；无法核验远端或非祖先时，打包完整 HEAD 历史并在清单和日志标注。

# 完整对（审查修复 R1 M04）：临时名校验通过后，先改名归档、后改名校验文件；校验文件存在才算一份完整备份。
# 启动时清理上次中断留下的临时文件与缺对文件（串行锁保证此时没有其他备份在写）；轮转按完整对计数。

MW_BACKUP_KEYS="data/wx_site/data/forecast_log.csv data/forward/rwarn_forward_payloads.jsonl data/forward/rwarn_forward_receipts.csv data/forward/sm_forward.csv data/forward/wprime/wprime_forward.jsonl"
MW_BACKUP_RX='^mw-backup-(anomaly-)?[0-9]{8}T[0-9]{6}Z(-[0-9a-f]{8})?\.tar\.gz'

mw_backup_clean() {
    local dest=$1 p b
    for p in "$dest"/.staging.* "$dest"/mw-backup-*; do
        [ -e "$p" ] || continue
        b=$(basename "$p")
        case "$b" in
            .staging.*) rm -rf "$p"; continue ;;
            mw-backup-*.partial|mw-backup-*.partial.sha256) rm -f "$p"; continue ;;
        esac
        if [[ "$b" =~ ${MW_BACKUP_RX}\.sha256$ ]]; then
            [ -e "${p%.sha256}" ] || rm -f "$p"
        elif [[ "$b" =~ ${MW_BACKUP_RX}$ ]]; then
            [ -e "$p.sha256" ] || rm -f "$p"
        fi
    done
}

mw_backup_require_free_target() {
    local archive=$1
    if [ -e "$archive" ] || [ -L "$archive" ] || [ -e "$archive.sha256" ] || [ -L "$archive.sha256" ]; then
        echo "target exists: $(basename "$archive")" >&2
        return 1
    fi
}

# 从 GNU tar 实际输出流生成清单，同时把同一批字节交给压缩器。
# 不再遍历源目录，避免排除规则、链接解析或锁外追加造成清单与归档不一致。
mw_backup_files() {
    python3 -I -c '
import hashlib
import os
import sys
import tarfile

class Reader:
    def __init__(self, source):
        self.source = source
        self.digest = hashlib.sha256()

    def read(self, size):
        block = self.source.read(size)
        self.digest.update(block)
        return block


path = os.path.join(sys.argv[1], "FILES.sha256")
sums = {}
with tarfile.open(fileobj=sys.stdin.buffer, mode="r|") as src, \
     tarfile.open(fileobj=sys.stdout.buffer, mode="w|") as dst:
    with open(path, "x", encoding="utf-8") as manifest:
        for m in src:
            if any(c in m.name for c in "\t\r\n") or m.name == "FILES.sha256":
                raise ValueError("成员名无法写入清单")
            if m.isdir():
                dst.addfile(m)
                continue
            if m.isreg():
                with src.extractfile(m) as f:
                    reader = Reader(f)
                    dst.addfile(m, reader)
                    size, digest = m.size, reader.digest.hexdigest()
            elif m.issym():
                target = os.fsencode(m.linkname)
                size, digest = len(target), hashlib.sha256(target).hexdigest()
                dst.addfile(m)
            elif m.islnk():
                size, digest = sums[m.linkname]
                dst.addfile(m)
            else:
                raise ValueError("无法备份特殊文件")
            if m.name in sums:
                raise ValueError("归档成员重名")
            sums[m.name] = size, digest
            manifest.write(f"{m.name}\t{size}\t{digest}\n")
    dst.add(path, arcname="FILES.sha256")
# tar 末尾还有块填充，须读到 EOF 以免上游收到 SIGPIPE。
while sys.stdin.buffer.read(65536):
    pass
' "$1"
}

# 用法：mw_backup <mw 根目录> <mr out 指针> <备份目录> <保留份数>
mw_backup() (
    set -euo pipefail
    mw_root=$1; mr_out=$2; dest=$3; keep=$4
    stamp=$(TZ=UTC date +%Y%m%dT%H%M%SZ)
    run_id=$(od -An -N4 -tx1 /dev/urandom | tr -d ' \n')
    name="mw-backup-$stamp-$run_id.tar.gz"
    mkdir -p "$dest"
    # 撞名在清理之前退出、不动已有备份；此时 trap 尚未安装，失败标记在这里输出（切换后小修 S03）
    mw_backup_require_free_target "$dest/$name" || { echo "mw_backup_failed stamp=$stamp run_id=$run_id" >&2; exit 1; }
    mw_backup_clean "$dest"
    staging=$(mktemp -d "$dest/.staging.XXXXXX")
    partial="$dest/$name.partial"
    done_ok=0
    renamed_archive=
    cleanup() {
        rm -rf "$staging" "$partial" "$partial.sha256"
        if [ "$done_ok" != 1 ]; then
            if [ -n "$renamed_archive" ] && [ ! -e "$renamed_archive.sha256" ]; then
                rm -f "$renamed_archive"             # 只清理本轮已提升的缺对归档
            fi
            echo "mw_backup_failed stamp=$stamp run_id=$run_id" >&2
        fi
    }
    trap cleanup EXIT

    [ -d "$mw_root" ] || { echo "missing source root: $mw_root" >&2; exit 1; }
    mr_real=$(readlink -f "$mr_out")
    [ -d "$mr_real" ] || { echo "missing mr output: $mr_out" >&2; exit 1; }
    mr_parent=$(dirname "$mr_real"); mr_base=$(basename "$mr_real")

    mkdir "$staging/bundles"
    {
        echo "created_utc=$stamp"
        echo "run_id=$run_id"
        echo "mr_out_target=$mr_base"
        echo "mr_out_real=$mr_real"
    } > "$staging/MANIFEST.txt"
    for d in data store web-work; do
        [ -d "$mw_root/$d" ] || { echo "missing source: $mw_root/$d" >&2; exit 1; }
        link=0; [ -L "$mw_root/$d" ] && link=1
        echo "root $d link=$link real=$(readlink -f "$mw_root/$d")" >> "$staging/MANIFEST.txt"
    done
    for k in $MW_BACKUP_KEYS; do
        [ -f "$mw_root/$k" ] || { echo "missing required: $k" >&2; exit 1; }
        real=$(readlink -f "$mw_root/$k")
        expected="$(readlink -f "$mw_root/${k%%/*}")/${k#*/}"
        link=0
        if [ "$real" != "$expected" ]; then         # tar 只存链接本身，恢复后会指向原机：另存真实内容
            link=1
            mkdir -p "$staging/resolved/$(dirname "$k")"
            cp -L "$mw_root/$k" "$staging/resolved/$k"
        fi
        echo "key $k link=$link real=$real" >> "$staging/MANIFEST.txt"
        # 逐文件记录只追加日志（演练单修订 A 第 3 条）：经链接到达的按 resolved/ 副本计算，与归档内容同一字节
        key_src="$mw_root/$k"
        [ "$link" = 1 ] && key_src="$staging/resolved/$k"
        key_sum=$(sha256sum "$key_src" | cut -d' ' -f1)
        key_size=$(stat -L -c '%s' "$key_src")
        echo "key_sha256 $k $key_sum $key_size" >> "$staging/MANIFEST.txt"
    done
    for c in market-weather-site market-weather-web; do
        repo="$mw_root/$c"
        [ -e "$repo/.git" ] || { echo "$c: .git missing" >&2; exit 1; }
        git_dir=$(git -C "$repo" rev-parse --absolute-git-dir)
        echo "git_dir $c real=$git_dir" >> "$staging/MANIFEST.txt"
        head=$(git -C "$repo" rev-parse --verify HEAD)
        origin_main=unverified
        ahead=unknown
        diagnostic=
        # 只更新本地远端跟踪引用。强制接受 refs/remotes 的回退，使增量基线与本次远端一致。
        if GIT_TERMINAL_PROMPT=0 timeout 60s git -C "$repo" fetch --quiet --no-tags --no-recurse-submodules \
                origin +refs/heads/main:refs/remotes/origin/main >/dev/null 2>&1 \
                && origin_main=$(git -C "$repo" rev-parse --verify --quiet refs/remotes/origin/main); then
            if git -C "$repo" merge-base --is-ancestor "$origin_main" "$head"; then
                ahead=$(git -C "$repo" rev-list --count "$origin_main..$head")
                if [ "$ahead" -gt 0 ]; then
                    git -C "$repo" bundle create -q "$staging/bundles/$c.bundle" HEAD "^$origin_main"
                fi
            else
                diagnostic="Git 历史异常"
            fi
        else
            origin_main=unverified
            diagnostic="未能核对远端"
        fi
        echo "$c head=$head origin_main=$origin_main ahead=$ahead" >> "$staging/MANIFEST.txt"
        if [ -n "$diagnostic" ]; then
            git -C "$repo" bundle create -q "$staging/bundles/$c.bundle" HEAD
            echo "$diagnostic $c bundle=full" >> "$staging/MANIFEST.txt"
            echo "【备份告警】$diagnostic $c，已打包完整 HEAD 历史" >&2
        fi
    done

    extra=()
    [ -d "$staging/resolved" ] && extra=(resolved)
    # data/. 等写法：顶层是符号链接时也归档其内容；--transform 还原成 data/... 的成员名（不改链接目标）
    tar -cf - --exclude=.lock --exclude=.run.lock --exclude=.run.busy \
        --transform 's,^\(data\|store\|web-work\)/\.\(/\|$\),\1\2,S' \
        -C "$mw_root" data/. store/. web-work/. \
        -C "$mr_parent" "$mr_base" \
        -C "$staging" MANIFEST.txt bundles "${extra[@]}" | mw_backup_files "$staging" | gzip > "$partial"
    gzip -t "$partial"
    # 扫描完整成员列表，不打印命中项。清单生成时已拒绝含换行的名称。
    LC_ALL=C tar -tzf "$partial" --quoting-style=literal | LC_ALL=C awk '
        { sub("/$", "") }
        /(^|\/)(\.env|ntfy_topic|id_rsa|id_ed25519)$/ || /\.key$/ { bad=1 }
        END { exit bad ? 1 : 0 }
    '
    sum=$(sha256sum "$partial" | cut -d' ' -f1)
    printf '%s  %s\n' "$sum" "$name" > "$partial.sha256"
    mw_backup_require_free_target "$dest/$name"
    mv "$partial" "$dest/$name"
    renamed_archive="$dest/$name"
    mv "$partial.sha256" "$dest/$name.sha256"       # 这一步完成才是完整对
    done_ok=1

    # 仅轮转完整对。UTC 秒相同时以校验文件时间排序，本轮成功提升的完整对排在同秒最后。
    pairs=()
    for p in "$dest"/mw-backup-*.tar.gz; do
        old=$(basename "$p")
        if [ -f "$p" ] && [[ "$old" =~ $MW_BACKUP_RX$ ]] && [ -f "$p.sha256" ]; then
            key=${old#mw-backup-}
            key=${key#anomaly-}
            pair_order=0
            [ "$old" = "$name" ] && pair_order=1
            pairs+=("$(printf '%s\t%s\t%s\t%s' "${key:0:16}" "$pair_order" "$(TZ=UTC stat -c '%y' "$p.sha256")" "$old")")
        fi
    done
    printf '%s\n' "${pairs[@]}" | LC_ALL=C sort | head -n "-$keep" | while IFS=$'\t' read -r _stamp _order _mtime old; do
        rm -f "$dest/$old.sha256" "$dest/$old"
    done
    echo "backup_ok file=$name sha256=$sum"
)
