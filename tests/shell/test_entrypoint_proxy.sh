#!/usr/bin/env bash
# entrypoint.sh 出站代理默认值 shell 测试：source 真实 entrypoint.sh（ENTRYPOINT_SKIP_MAIN=1），
# 调用 apply_proxy_defaults，断言其对环境变量的副作用（不回显代理地址）。
# 用法：bash tests/shell/test_entrypoint_proxy.sh   （成功输出 ok 行，失败非零退出）
set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENTRYPOINT="$SCRIPT_DIR/../../entrypoint.sh"

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
FAILURES=0

# run_case <日志文件> <KEY=VAL...>：在干净环境里 source entrypoint 并调用 apply_proxy_defaults，
# 随后把控制权交给 stdin 里的断言脚本（可读 NO_PROXY / no_proxy；未设置时为 <unset>）
run_case() {  # $1 = 日志文件；其余 = KEY=VAL
  local logf="$1"; shift
  env -i PATH="$PATH" HOME="$TMP" ENTRYPOINT_SKIP_MAIN=1 "$@" bash -c '
    set -u
    log() { printf "[entrypoint] %s\n" "$*"; }
    . "$0"
    apply_proxy_defaults
    NO_PROXY="${NO_PROXY-<unset>}" no_proxy="${no_proxy-<unset>}" bash
  ' "$ENTRYPOINT" > "$logf" 2>&1
}

check() {
  local desc="$1"; shift
  if "$@"; then
    echo "ok - $desc"
  else
    echo "FAIL - $desc"; FAILURES=$((FAILURES + 1))
  fi
}

# 与 entrypoint.sh 的 DEFAULT_NO_PROXY 保持一致（F 组用例在 Python 标准库下验证其效果）
DEFAULT_NO_PROXY="localhost,127.0.0.1,::1,icloudpd-x,.local,.ts.net,.tailscale.com,.tailscale.io,100.64.0.0/10,100.100.100.100,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,169.254.0.0/16,.icloud.com,.icloud.com.cn,.icloud-content.com,.apple.com,.apple.com.cn"

# A. 未设置任何代理变量：不注入 NO_PROXY（默认直连，行为不变）
run_case "$TMP/a.log" <<'CASE'
[ "$NO_PROXY" = "<unset>" ] && [ "$no_proxy" = "<unset>" ]
CASE
check "A1 未设代理时不注入 NO_PROXY（行为不变）" test $? -eq 0

# B. 设了 HTTPS_PROXY、未给 NO_PROXY：补默认排除表
run_case "$TMP/b.log" HTTPS_PROXY=http://192.168.1.10:7890 <<'CASE'
case "$NO_PROXY" in
  localhost,127.0.0.1,::1,*) ;;
  *) exit 1 ;;
esac
for need in .local .ts.net .tailscale.com .tailscale.io 100.64.0.0/10 100.100.100.100 \
            10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 .icloud.com .icloud.com.cn .apple.com; do
  case ",$NO_PROXY," in *",$need,"*) ;; *) echo "missing $need"; exit 1 ;; esac
done
CASE
check "B1 设代理且 NO_PROXY 为空 → 补默认排除表（回环/Tailscale/tailnet/内网/Apple）" test $? -eq 0
check "B2 日志提示使用了默认排除表" grep -q "NO_PROXY 为空" "$TMP/b.log"
check "B3 日志不回显代理地址（可能含凭据）" test "$(grep -c '192.168.1.10' "$TMP/b.log")" -eq 0

# C. 用户显式给的 NO_PROXY（大小写）原样尊重；小写代理变量同样触发
run_case "$TMP/c.log" https_proxy=http://10.0.0.9:8080 NO_PROXY=example.com <<'CASE'
[ "$NO_PROXY" = "example.com" ]
CASE
check "C1 用户显式 NO_PROXY 原样尊重（不合并、不改写）" test $? -eq 0

run_case "$TMP/c2.log" http_proxy=http://10.0.0.9:8080 <<'CASE'
[ -n "$NO_PROXY" ]
CASE
check "C2 小写 http_proxy 同样触发默认排除表" test $? -eq 0

run_case "$TMP/c3.log" HTTPS_PROXY=http://10.0.0.9:8080 no_proxy=.corp <<'CASE'
[ "$no_proxy" = ".corp" ] && [ "$NO_PROXY" = "<unset>" ]
CASE
check "C3 用户给小写 no_proxy 时不注入大写 NO_PROXY" test $? -eq 0

# D. 代理变量为空串（Unraid 模板留空）：等同未设置
run_case "$TMP/d.log" HTTPS_PROXY= NO_PROXY= <<'CASE'
[ "$NO_PROXY" = "" ]
CASE
check "D1 代理变量为空串等同未设置，不改 NO_PROXY" test $? -eq 0

# E. 默认表在 Python 标准库下的实际绕过效果（Telegram 走代理，其余直连）。
#    Python 的 urllib 不识别网段条目（那是给 Go 一侧 tailscaled 用的），备份进程也只访问
#    Apple 与 Telegram，所以这里只断言域名与回环/单 IP 条目。
PYRES="$(NO_PROXY="$DEFAULT_NO_PROXY" HTTPS_PROXY=http://proxy.invalid:3128 python3 - <<'PY'
import urllib.request

proxies = urllib.request.getproxies()
has_proxy = bool(proxies.get("https"))

def proxied(host):
    return has_proxy and not urllib.request.proxy_bypass_environment(host, proxies)

want_proxied = ["api.telegram.org"]
want_direct = [
    "127.0.0.1", "localhost", "icloudpd-x", "controlplane.tailscale.com",
    "login.tailscale.com", "derp1.tailscale.com", "log.tailscale.io", "nas.ts.net",
    "100.100.100.100", "setup.icloud.com", "www.icloud.com.cn",
    "idmsa.apple.com", "p41-content.icloud.com", "cvws.icloud-content.com", "nas.local",
]
bad = [f"no https proxy detected"] * (0 if has_proxy else 1)
bad += [f"{h}: expected proxied" for h in want_proxied if not proxied(h)]
bad += [f"{h}: expected direct" for h in want_direct if proxied(h)]
print("\n".join(bad) if bad else "ALL_OK")
PY
)"
if [ "$PYRES" != "ALL_OK" ]; then echo "$PYRES"; fi
check "E1 Python urllib：Telegram 走代理，回环/Tailscale/tailnet/内网/Apple 直连" test "$PYRES" = "ALL_OK"

# F. entrypoint.sh 里的默认表与本测试使用的副本一致（防止两处漂移）
ENTRY_DEFAULT="$(grep '^DEFAULT_NO_PROXY=' "$ENTRYPOINT" | sed -E 's/^DEFAULT_NO_PROXY="(.*)"$/\1/')"
check "F1 entrypoint.sh 的 DEFAULT_NO_PROXY 与测试副本一致" test "$ENTRY_DEFAULT" = "$DEFAULT_NO_PROXY"

echo "----"
if [ "$FAILURES" -eq 0 ]; then
  echo "entrypoint proxy defaults: all ok"
else
  echo "entrypoint proxy defaults: $FAILURES FAILED"; exit 1
fi
