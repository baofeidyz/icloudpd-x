"""Tailscale 假 CLI 与状态 JSON 生成（单元/集成测试共用）。

假脚本行为由环境变量控制（测试进程注入，子进程继承）：
- TS_STATUS_FILE / TS_STATUS_RC：`status --json` 的输出文件与退出码
- TS_SERVE_FILE / TS_SERVE_RC：`serve status --json` 输出文件与退出码
- TS_UP_URL_FILE / TS_UP_SLEEP / TS_UP_RC：`up` 的 URL 输出、驻留、退出码
- TS_UP_URL_STREAM：URL 输出流，stderr（默认，与真实 tailscale 一致）或 stdout
- TS_LOGOUT_RC：logout 退出码
- TS_TEST_LOG：全部调用的 argv 记录（零泄露断言用）
"""

from __future__ import annotations

import json
import shlex

FAKE_CLI = r"""#!/bin/sh
printf '%s\n' "$@" >> "$TS_TEST_LOG"
sub=""
for a in "$@"; do
  case "$a" in --socket=*) ;; *) sub="$a"; break ;; esac
done
case "$sub" in
  status)
    [ -f "$TS_STATUS_FILE" ] && cat "$TS_STATUS_FILE"
    exit "${TS_STATUS_RC:-0}" ;;
  up)
    if [ -f "$TS_UP_URL_FILE" ]; then
      if [ "${TS_UP_URL_STREAM:-stderr}" = "stdout" ]; then
        printf 'To authenticate, visit: %s\n' "$(cat "$TS_UP_URL_FILE")"
      else
        printf 'To authenticate, visit: %s\n' "$(cat "$TS_UP_URL_FILE")" >&2
      fi
    fi
    # stderr 洪泛：验证排水线程（security-contract-fixes D2，不挂死）
    if [ "${TS_UP_STDERR_LINES:-0}" != "0" ]; then
      i=0
      while [ "$i" -lt "$TS_UP_STDERR_LINES" ]; do
        printf 'logplane noise line %08d xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx\n' "$i" >&2
        i=$((i + 1))
      done
    fi
    [ "${TS_UP_SLEEP:-0}" != "0" ] && sleep "$TS_UP_SLEEP"
    exit "${TS_UP_RC:-0}" ;;
  logout) exit "${TS_LOGOUT_RC:-0}" ;;
  serve)
    case "$*" in
      *" status"*) [ -f "$TS_SERVE_FILE" ] && cat "$TS_SERVE_FILE" ;;
    esac
    exit "${TS_SERVE_RC:-0}" ;;
  *) exit 0 ;;
esac
"""


def status_json(
    state: str = "NeedsLogin",
    ip: str = "100.64.1.2",
    dns: str = "box.tailnet.ts.net",
) -> str:
    return json.dumps(
        {
            "BackendState": state,
            "TailscaleIPs": [ip, "fd7a:115c:a1e0::1"],
            "Self": {"DNSName": dns + "."},
            "CurrentTailnet": {"Name": "tailnet.ts.net"},
        }
    )


def fake_cli_script(log_file: str) -> str:
    """生成把调用日志路径写死在脚本里的假 CLI（各用例的 fixture 安装假脚本时使用）。

    日志路径原本由环境变量 TS_TEST_LOG 在脚本运行时解析。登录输出读取线程可能在用例
    结束之后才在后台调起 CLI（finalize → 查状态 / serve / 重设主机名），子进程继承的是
    【当时】进程环境——也就是下一个用例的 TS_TEST_LOG，于是上个用例的调用记录串进下个
    用例的断言（慢 CI 上偶发：test_auto_serve_disabled 读到别的用例的 `serve --bg`）。
    脚本内赋值优先于环境变量，而服务持有的又是本用例自己的脚本路径，泄漏即被切断。
    """
    shebang, newline, body = FAKE_CLI.partition("\n")
    return f"{shebang}{newline}TS_TEST_LOG={shlex.quote(log_file)}{newline}{body}"
