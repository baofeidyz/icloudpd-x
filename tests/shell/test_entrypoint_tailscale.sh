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
# socket 文件在进程退出后仍保留为 socket inode。argv 记入日志供断言。
for a in "$@"; do
  case "$a" in
    --socket=*) SOCK="${a#--socket=}" ;;
  esac
done
printf '%s\n' "$@" >> "$FAKE_TS_LOG"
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
    export PGID="${PGID:-1000}"
    export FAKE_TS_LOG
    : > "$FAKE_TS_LOG"
    # shellcheck disable=SC1090
    . "$ENTRYPOINT"
    start_tailscale() { resolve_tailscale_mode; configure_tailscale; }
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
python3 - "$SOCK" <<'PY' &
import socket, sys
with socket.socket(socket.AF_UNIX) as sock:
    sock.bind(sys.argv[1])
    sock.listen()
    sock.settimeout(5)
    sock.accept()[0].close()
PY
listener=$!
for _ in {1..100}; do [ -S "$SOCK" ] && break; sleep 0.02; done
FAKE_TS_STATUS_RC=0 run_ts start_tailscale
wait "$listener"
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

# F2. 登录成功后重设主机名：up 重置 prefs 会冲掉登录前的 set --hostname，
#     节点回落到容器随机 ID（Unraid 模板不固定 hostname，必现）
rm -f "$SOCK"; make_socket "$SOCK"; rm -f "$FAKE_TS_LOG"
TAILSCALE_ENABLED=true \
TAILSCALE_MODE=builtin \
TAILSCALE_AUTH_KEY='tskey-auth-SECRET123' \
  run_ts start_tailscale
check "F4 登录成功后重设主机名" grep -q "节点主机名已重设为 icloudpd-x" "$TMP/last_log"
UP_LINE=$(grep -n "登录成功" "$TMP/last_log" | head -1 | cut -d: -f1)
HOST_LINE=$(grep -n "节点主机名已重设为" "$TMP/last_log" | head -1 | cut -d: -f1)
check "F5 重设发生在登录成功之后" test -n "$UP_LINE" -a -n "$HOST_LINE" -a "$UP_LINE" -lt "$HOST_LINE"

rm -f "$SOCK"; make_socket "$SOCK"; rm -f "$FAKE_TS_LOG"
TAILSCALE_ENABLED=true \
TAILSCALE_MODE=builtin \
TAILSCALE_AUTH_KEY='tskey-auth-x' \
TAILSCALE_HOSTNAME=mybox \
  run_ts start_tailscale
check "F6 TAILSCALE_HOSTNAME 覆盖生效（登录后）" grep -q "节点主机名已重设为 mybox" "$TMP/last_log"

rm -f "$SOCK"; make_socket "$SOCK"; rm -f "$FAKE_TS_LOG"
TAILSCALE_ENABLED=true \
TAILSCALE_MODE=external \
TAILSCALE_AUTH_KEY='tskey-auth-x' \
  run_ts start_tailscale
check_not "F7 external 模式不代管节点名（daemon 属宿主机）" grep -q "节点主机名已重设为" "$TMP/last_log"

# G. operator 设置：builtin 下 root 阶段设置 operator；external 下不动宿主机 daemon
rm -f "$SOCK"; rm -f "$FAKE_TS_LOG"
TAILSCALE_MODE=builtin FAKE_TS_STATUS_RC=0 run_ts start_tailscale
check "G1 builtin 设置 operator" grep -q -- "--operator=" "$FAKE_TS_LOG"
check "G2 operator 日志提示" grep -q "operator 已设为" "$TMP/last_log"
# operator 必须在 serve 之后设置（serve 内部 Start 会重置 prefs 清掉 OperatorUser）
SERVE_LINE=$(grep -n "serve" "$TMP/last_log" | head -1 | cut -d: -f1)
OP_LINE=$(grep -n "operator 已设为" "$TMP/last_log" | head -1 | cut -d: -f1)
check "G4 operator 在 serve 之后设置" test -n "$SERVE_LINE" -a -n "$OP_LINE" -a "$SERVE_LINE" -lt "$OP_LINE"

rm -f "$SOCK"; rm -f "$FAKE_TS_LOG"
TAILSCALE_MODE=external FAKE_TS_STATUS_RC=0 run_ts start_tailscale
check_not "G3 external 不设置 operator（daemon 属宿主机）" grep -q -- "--operator=" "$FAKE_TS_LOG"

# H. 运行时用户重建：镜像预建系统用户 icloudx（uid 999）必须先删后建，uid 对齐 PUID
cat > "$MOCKBIN/userdel" <<'EOF'
#!/bin/sh
printf 'userdel %s\n' "$*" >> "$USER_CMDS_LOG"
exit 0
EOF
cat > "$MOCKBIN/groupdel" <<'EOF'
#!/bin/sh
printf 'groupdel %s\n' "$*" >> "$USER_CMDS_LOG"
exit 0
EOF
cat > "$MOCKBIN/groupadd" <<'EOF'
#!/bin/sh
printf 'groupadd %s\n' "$*" >> "$USER_CMDS_LOG"
exit 0
EOF
cat > "$MOCKBIN/useradd" <<'EOF'
#!/bin/sh
printf 'useradd %s\n' "$*" >> "$USER_CMDS_LOG"
exit 0
EOF
chmod +x "$MOCKBIN"/userdel "$MOCKBIN"/groupdel "$MOCKBIN"/groupadd "$MOCKBIN"/useradd

rm -f "$SOCK"; rm -f "$FAKE_TS_LOG"
USER_CMDS_LOG="$TMP/user_cmds.log"
: > "$USER_CMDS_LOG"
export USER_CMDS_LOG
PUID=1100 PGID=1100 run_ts ensure_runtime_user
check "H1 先删除镜像预建用户" grep -q "^userdel icloudx" "$USER_CMDS_LOG"
check "H2 groupadd 按 PGID 重建" grep -q "groupadd -o -g 1100" "$USER_CMDS_LOG"
check "H3 useradd 按 PUID 重建" grep -q "useradd -o -u 1100" "$USER_CMDS_LOG"
DEL_LINE=$(grep -n "^userdel" "$USER_CMDS_LOG" | head -1 | cut -d: -f1)
ADD_LINE=$(grep -n "^useradd" "$USER_CMDS_LOG" | head -1 | cut -d: -f1)
check "H4 删除先于重建" test -n "$DEL_LINE" -a -n "$ADD_LINE" -a "$DEL_LINE" -lt "$ADD_LINE"

# I. grant_cli_sudo：写 sudoers（限定二进制+socket）并通过校验；visudo 失败则回退
cat > "$MOCKBIN/visudo" <<'EOF'
#!/bin/sh
case "$*" in
  *-c*) exit "${FAKE_VISUDO_RC:-0}" ;;
  *) exit 0 ;;
esac
EOF
chmod +x "$MOCKBIN/visudo"

rm -f "$SOCK"; rm -f "$FAKE_TS_LOG"
SUDOERS="$TMP/sudoers-test"
FAKE_VISUDO_RC=0 PGID=1000 TS_SUDOERS_FILE="$SUDOERS" run_ts grant_cli_sudo
check "I1 写入 sudoers 规则" grep -q "^icloudx ALL=(root) NOPASSWD: /usr/bin/tailscale --socket=$SOCK \*$" "$SUDOERS"
check "I2 成功日志" grep -q "已授权 WebUI" "$TMP/last_log"

rm -f "$SUDOERS"
FAKE_VISUDO_RC=1 PGID=1000 TS_SUDOERS_FILE="$SUDOERS" run_ts grant_cli_sudo
check "I3 visudo 校验失败删除文件" test ! -e "$SUDOERS"
check "I4 失败告警日志" grep -q "sudoers 校验失败" "$TMP/last_log"

# J. 节点主机名：默认 icloudpd-x（容器主机名是随机 ID，MagicDNS 名不可读）；可覆盖
rm -f "$SOCK"; rm -f "$FAKE_TS_LOG"
PGID=1000 run_ts start_builtin_daemon
check "J1 默认主机名 icloudpd-x" grep -q -- "--hostname=icloudpd-x" "$FAKE_TS_LOG"

rm -f "$SOCK"; rm -f "$FAKE_TS_LOG"
TAILSCALE_HOSTNAME=mybox PGID=1000 run_ts start_builtin_daemon
check "J2 TAILSCALE_HOSTNAME 覆盖生效" grep -q -- "--hostname=mybox" "$FAKE_TS_LOG"

# 汇总
if [ "$FAILURES" -ne 0 ]; then
  echo "FAILED: $FAILURES assertion(s)"
  exit 1
fi
echo "all entrypoint tailscale tests passed"
