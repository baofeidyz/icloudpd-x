#!/usr/bin/env bash
# entrypoint.sh Tailscale 模式检测 shell 测试。
# 通过 mock PATH（tailscale/tailscaled/timeout/chgrp/chmod）+ ENTRYPOINT_SKIP_MAIN=1
# source 真实 entrypoint.sh，直接调用其函数，断言依据为函数产生的日志与副作用。
# 用法：bash tests/shell/test_entrypoint_tailscale.sh   （成功输出 ok 行，失败非零退出）
set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENTRYPOINT="$SCRIPT_DIR/../../entrypoint.sh"

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
MOCKBIN="$TMP/bin"; mkdir -p "$MOCKBIN"
SOCK="$TMP/tailscaled.sock"
TSSTATE="$TMP/tsstate"
FAKE_TS_LOG="$TMP/ts_invocations.log"
FAILURES=0

# ---------- mock 命令 ----------

cat > "$MOCKBIN/timeout" <<'EOF'
#!/bin/sh
shift  # 丢弃时长参数，透传执行（测试环境无 coreutils 也成立）
exec "$@"
EOF

cat > "$MOCKBIN/chgrp" <<'EOF'
#!/bin/sh
exit 0
EOF

cat > "$MOCKBIN/chmod" <<'EOF'
#!/bin/sh
exit 0
EOF

cat > "$MOCKBIN/tailscaled" <<'EOF'
#!/bin/sh
# 解析 --socket=PATH，用 python3 建真实 unix socket 文件（[ -S ] 判定需要）后退出；
# socket 文件在进程退出后仍保留为 socket inode。
for a in "$@"; do
  case "$a" in
    --socket=*) SOCK="${a#--socket=}" ;;
  esac
done
python3 - "$SOCK" <<'PY'
import os, socket, sys
p = sys.argv[1]
try: os.unlink(p)
except OSError: pass
s = socket.socket(socket.AF_UNIX); s.bind(p); s.listen(0)
PY
EOF

cat > "$MOCKBIN/tailscale" <<'EOF'
#!/bin/sh
printf '%s\n' "$@" >> "$FAKE_TS_LOG"
sub=""
for a in "$@"; do
  case "$a" in
    --socket=*) ;;
    *) sub="$a"; break ;;
  esac
done
case "$sub" in
  status)  exit "${FAKE_TS_STATUS_RC:-0}" ;;
  up)
    if [ -n "${FAKE_TS_UP_URL:-}" ]; then
      printf 'To authenticate, visit: %s\n' "$FAKE_TS_UP_URL"
    fi
    exit "${FAKE_TS_UP_RC:-0}" ;;
  serve)   exit "${FAKE_TS_SERVE_RC:-0}" ;;
  *)       exit 0 ;;
esac
EOF

chmod +x "$MOCKBIN"/*

# ---------- 测试工具 ----------

make_socket() {  # 在指定路径创建真实 unix socket 文件
  python3 - "$1" <<'PY'
import os, socket, sys
p = sys.argv[1]
try: os.unlink(p)
except OSError: pass
s = socket.socket(socket.AF_UNIX); s.bind(p); s.listen(0)
PY
}

# 在子 shell 中 source entrypoint 并调用指定函数；日志输出捕获到 $TMP/last_log
run_ts() {  # $@ = 要执行的 entrypoint 函数名
  (
    export PATH="$MOCKBIN:$PATH"
    export ENTRYPOINT_SKIP_MAIN=1
    export TS_SOCKET="$SOCK"
    export TAILSCALE_STATE_DIR="$TSSTATE"
    export PGID=1000
    export FAKE_TS_LOG
    : > "$FAKE_TS_LOG"
    # shellcheck disable=SC1090
    . "$ENTRYPOINT"
    "$@"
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

check_not() {
  local desc="$1"; shift
  if "$@"; then
    echo "FAIL - $desc"; FAILURES=$((FAILURES + 1))
  else
    echo "ok - $desc"
  fi
}

# ---------- 用例 ----------

# A. auto + 无 socket → builtin，且不创建 socket
rm -f "$SOCK"
run_ts resolve_tailscale_mode
check "A1 auto 无socket 判定为 builtin" grep -q "生效模式 builtin" "$TMP/last_log"
check "A2 auto 无socket 不创建 socket" test ! -e "$SOCK"

# B. auto + 可响应的外部 socket → external，且不起容器内 daemon、不配置 serve
rm -f "$SOCK"; make_socket "$SOCK"
FAKE_TS_STATUS_RC=0 run_ts start_tailscale
check "B1 auto 可响应 socket 判定为 external" grep -q "生效模式 external" "$TMP/last_log"
check_not "B2 external 不启动 tailscaled" grep -q "启动 tailscaled" "$TMP/last_log"
check "B3 external 不配置 serve" grep -q "容器内不配置 serve" "$TMP/last_log"

# C. auto + 无响应 socket（陈旧）→ 清理后 builtin
rm -f "$SOCK"; make_socket "$SOCK"
FAKE_TS_STATUS_RC=1 run_ts start_tailscale
check "C1 auto 无响应 socket 判定为 builtin" grep -q "生效模式 builtin" "$TMP/last_log"
check "C2 陈旧 socket 被清理后由内置 daemon 重建" test -e "$SOCK"

# D. 显式 builtin：socket 可响应也不误判 external
rm -f "$SOCK"; make_socket "$SOCK"
TAILSCALE_MODE=builtin FAKE_TS_STATUS_RC=0 run_ts resolve_tailscale_mode
check "D1 显式 builtin 跳过检测" grep -q "生效模式 builtin" "$TMP/last_log"

# E. 显式 external + socket 不存在 → 告警不阻断
rm -f "$SOCK"
TAILSCALE_MODE=external run_ts start_tailscale
check "E1 external 缺 socket 告警" grep -q "socket 不存在" "$TMP/last_log"

# F. 零泄露：auth key 只进 CLI 参数，不进日志；认证 URL 不进日志
rm -f "$SOCK"; make_socket "$SOCK"
TAILSCALE_ENABLED=true \
TAILSCALE_MODE=builtin \
TAILSCALE_AUTH_KEY='tskey-auth-SECRET123' \
FAKE_TS_UP_URL='https://login.tailscale.com/a/secrettoken' \
  run_ts start_tailscale
check "F1 auth key 经 CLI 参数传递" grep -q "tskey-auth-SECRET123" "$FAKE_TS_LOG"
check_not "F2 auth key 不出现在日志" grep -q "tskey-auth-SECRET123" "$TMP/last_log"
check_not "F3 认证 URL 不出现在日志" grep -q "login.tailscale.com/a/" "$TMP/last_log"

# 汇总
if [ "$FAILURES" -ne 0 ]; then
  echo "FAILED: $FAILURES assertion(s)"
  exit 1
fi
echo "all entrypoint tailscale tests passed"
