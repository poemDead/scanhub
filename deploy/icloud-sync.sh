#!/bin/bash
# 把服务器上的归档 PDF 镜像到 iCloud Drive 的某个文件夹（在 Mac 上跑）。
# 为什么要这样绕：iCloud 只能在登录了 Apple ID 的 Mac 上写；launchd 直接起的进程又读不了 iCloud
#   （没有「完全磁盘访问」），所以 launchd 调 ghostty_launch.applescript，借一个有权限的终端窗口来跑本脚本。
# 规则：
#   - 新的、改过的 PDF 拷过去；要被覆盖的旧版本先挪到「已删除/<日期>/」。
#   - 服务器上已经没有的（删除、改名、合并掉的），也挪到「已删除/<日期>/」，留一份可找回的。
#   - 跑完把结果 POST 给 scanhub，网页右下角显示 iCloud 上次同步时间。
# 配置：~/.config/scanhub/icloud.env（见 deploy/icloud.env.example）
set -u
CONF="$HOME/.config/scanhub/icloud.env"
[ -f "$CONF" ] || { echo "缺配置 $CONF（参考 deploy/icloud.env.example）"; exit 1; }
# shellcheck source=/dev/null
. "$CONF"
DEST="$ICLOUD_DEST"
TRASH="$ICLOUD_TRASH_BASE/$(date +%F)"
SH="$(dirname "$DEST")"
LOG="$HOME/.local/share/scanhub/icloud-sync.log"
SILENT="${SCANHUB_SYNC_SILENT:-0}"
LOCKDIR="${TMPDIR:-/tmp}/scanhub-icloud-sync.lock"
if ! mkdir "$LOCKDIR" 2>/dev/null; then
  # 检查持锁进程是否已退出，避免异常中断遗留死锁
  old_pid="$(cat "$LOCKDIR/pid" 2>/dev/null || true)"
  if [ -n "$old_pid" ] && kill -0 "$old_pid" 2>/dev/null; then
    exit 0
  fi
  rm -rf "$LOCKDIR"
  mkdir "$LOCKDIR" 2>/dev/null || exit 0
fi
echo $$ >"$LOCKDIR/pid"
trap 'rm -rf "$LOCKDIR"' EXIT

[ -t 1 ] && printf '\033]0;扫描件 → iCloud（跑完自己关）\007'
exec >>"$LOG" 2>&1
echo "==== $(date '+%F %T') 开始"

report() {  # $1=ok(true/false) $2=msg
  /usr/bin/python3 -c 'import json,sys;print(json.dumps({"ok":sys.argv[1]=="true","msg":sys.argv[2]},ensure_ascii=False))' "$1" "$2" |
    curl -s -m 10 -X POST -H 'Content-Type: application/json' --data-binary @- "$API" >/dev/null || echo "回报 scanhub 失败"
  echo "结果：$1 $2"
  if [ "$1" != true ] && [ "$SILENT" != "1" ]; then
    osascript -e "display notification \"$2\" with title \"扫描件 → iCloud\"" >/dev/null 2>&1
  fi
}

ls "$SH" >/dev/null 2>&1 || { report false "读不了 iCloud 共享文件夹（需要完全磁盘访问权限）"; exit 1; }
mkdir -p "$DEST" || { report false "建不了 $DEST"; exit 1; }

# 远端清单：相对路径<TAB>大小<TAB>修改时间（整数秒）
SSH_TIMEOUT=15
[ "$SILENT" = "1" ] && SSH_TIMEOUT=5
remote=$(ssh -o BatchMode=yes -o ConnectTimeout="$SSH_TIMEOUT" "$SRC_HOST" "cd $SRC_DIR && find . -type f -name '*.pdf' -printf '%P\t%s\t%T@\n'") || {
  if [ "$SILENT" = "1" ]; then
    echo "结果：skip 连不上服务器（静默跳过）"
    exit 0
  fi
  report false "连不上服务器或读不了归档目录"
  exit 1
}

# 1. 远端没有的、或和远端大小/时间不同的（要被覆盖的旧版）→ 先挪到已删除
moved=$(REMOTE="$remote" /usr/bin/python3 - "$DEST" "$TRASH" <<'PY'
import os, sys
dest, trash = sys.argv[1], sys.argv[2]
remote = {}
for l in os.environ["REMOTE"].splitlines():
    if l:
        rel, size, mt = l.rsplit("\t", 2)
        remote[rel] = (int(size), int(float(mt)))
gone = replaced = 0
for root, dirs, files in os.walk(dest):
    for f in files:
        if not f.endswith(".pdf"):
            continue
        full = os.path.join(root, f)
        rel = os.path.relpath(full, dest)
        st = os.stat(full)
        r = remote.get(rel)
        if r and r[0] == st.st_size and abs(r[1] - int(st.st_mtime)) <= 1:
            continue
        to = os.path.join(trash, rel)
        os.makedirs(os.path.dirname(to), exist_ok=True)
        if os.path.exists(to):
            base, ext = os.path.splitext(to)
            to = f"{base} ({gone + replaced}){ext}"
        os.rename(full, to)
        print(("旧版挪走 " if r else "已删挪走 ") + rel, file=sys.stderr)
        if r:
            replaced += 1
        else:
            gone += 1
print(gone, replaced)
PY
) || { report false "挪走旧文件时出错"; exit 1; }
read -r gone replaced <<<"$moved"
# 挪走之后留下的空目录（比如改了日期的年份目录）删掉
find "$DEST" -mindepth 1 -type d -empty -delete 2>/dev/null || true

# 2. 拷新的/改过的（-t 保留修改时间，下次比对用）
out=$(rsync -rtv --include='*/' --include='*.pdf' --exclude='*' "$SRC_HOST:$SRC_DIR/" "$DEST/" 2>&1)
rc=$?
echo "$out"
[ "$rc" -eq 0 ] || { report false "rsync 出错（退出码 ${rc}）"; exit 1; }
copied=$(echo "$out" | LC_ALL=C grep -ac '\.pdf$')

msg="无变化"
if [ "$copied" -gt 0 ] || [ "$gone" -gt 0 ]; then
  msg="拷入 ${copied} 个（其中更新 ${replaced} 个）；删除 ${gone} 个（挪到「扫描件-已删除」）"
fi
report true "$msg"
echo "==== $(date '+%F %T') 结束"
