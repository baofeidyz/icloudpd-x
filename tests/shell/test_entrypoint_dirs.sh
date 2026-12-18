#!/usr/bin/env bash
# entrypoint.sh prepare_dirs 的目录/属主策略 shell 测试。
# 回归背景：曾对 /photos 递归 chown，Unraid 数组挂载（shfs）上数十万文件遍历可达
# 小时级，且发生在任何日志输出之前（网页迟迟不通、docker logs 一片空白）。
# 现策略：/config /database 属主匹配则跳过、不匹配递归修正；/photos 只修挂载点本身。
# 通过 mock PATH（mkdir/stat/chown）+ ENTRYPOINT_SKIP_MAIN=1 source 真实 entrypoint.sh，
# 断言依据为 chown 的调用记录（是否带 -R、目标路径、是否被跳过）。
# 用法：bash tests/shell/test_entrypoint_dirs.sh   （成功输出 ok 行，失败非零退出）
set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENTRYPOINT="$SCRIPT_DIR/../../entrypoint.sh"

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
MOCKBIN="$TMP/bin"; mkdir -p "$MOCKBIN"
CHOWN_LOG="$TMP/chown_invocations.log"
FAILURES=0

# ---------- mock 命令 ----------

cat > "$MOCKBIN/mkdir" <<'EOF'
#!/bin/sh
exit 0  # /config 等绝对路径在测试机不可建，mock 为无副作用成功
EOF

# stat：属主由 FAKE_OWNERS（格式 "/config=0:0 /database=99:100"）注入，平台无关
cat > "$MOCKBIN/stat" <<'EOF'
#!/bin/sh
[ "$1" = "-c" ] && shift  # 丢弃 -c
fmt="$1"; shift           # 丢弃格式串，此时 $1 是目标路径
lookup() {
  for kv in $FAKE_OWNERS; do
    case "$kv" in "$1"=*) printf '%s\n' "${kv#*=}"; return 0 ;; esac
  done
  return 1
}
lookup "$1" || echo "0:0"
EOF

cat > "$MOCKBIN/chown" <<'EOF'
#!/bin/sh
printf 'chown %s\n' "$*" >> "$CHOWN_LOG"
exit 0
EOF

chmod +x "$MOCKBIN"/mkdir "$MOCKBIN"/stat "$MOCKBIN"/chown

run_pd() {  # 参数经环境变量传入：PUID PGID FAKE_OWNERS
  (
    export PATH="$MOCKBIN:$PATH"
    export ENTRYPOINT_SKIP_MAIN=1
    export PUID="${PUID:-1000}" PGID="${PGID:-1000}"
    export FAKE_OWNERS="${FAKE_OWNERS:-}"
    : > "$CHOWN_LOG"
    export CHOWN_LOG
    # shellcheck disable=SC1090
    . "$ENTRYPOINT"
    prepare_dirs
  ) > "$TMP/last_log" 2>&1
}

check() {  # check <描述> <条件命令...>
  local desc="$1"; shift
  if "$@"; then
    echo "ok - $desc"
  else
    echo "FAIL - $desc"; FAILURES=$((FAILURES + 1))
  fi
}

# A. 常态：全部挂载点属主已匹配 → 完全不调 chown（Unraid 重启路径必须零遍历）
PUID=99 PGID=100 FAKE_OWNERS="/config=99:100 /database=99:100 /photos=99:100" run_pd
check "A1 属主全匹配时零 chown" test ! -s "$CHOWN_LOG"

# B. 首启：/photos 属主不匹配 → 只修挂载点本身，绝无 -R
PUID=99 PGID=100 FAKE_OWNERS="/photos=0:0" run_pd
check "B1 /photos 无 -R" grep -q "^chown 99:100 /photos$" "$CHOWN_LOG"
check "B2 /photos 无递归 chown" test -z "$(grep -- '-R' "$CHOWN_LOG" | grep /photos)"
check "B3 提示日志可读" grep -q "photos" "$TMP/last_log"

# C. /config、/database 不匹配 → 递归修正（小目录，可接受）
PUID=1000 PGID=1000 FAKE_OWNERS="/config=0:0 /database=0:0 /photos=1000:1000" run_pd
check "C1 config 递归 chown" grep -q "^chown -R 1000:1000 /config$" "$CHOWN_LOG"
check "C2 database 递归 chown" grep -q "^chown -R 1000:1000 /database$" "$CHOWN_LOG"
check "C3 /photos 已匹配不触 chown" test -z "$(grep /photos "$CHOWN_LOG")"

# 汇总
if [ "$FAILURES" -ne 0 ]; then
  echo "FAILED: $FAILURES assertion(s)"
  exit 1
fi
echo "all entrypoint dirs tests passed"
