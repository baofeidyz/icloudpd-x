"""entrypoint.sh 出站代理默认值 shell 测试的 pytest 包装。

真实断言在 tests/shell/test_entrypoint_proxy.sh（干净环境 source entrypoint +
Python 标准库验证排除表效果），本文件让 shell 用例纳入常规 pytest 发现与 CI 报告。
"""

import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "shell" / "test_entrypoint_proxy.sh"


def test_entrypoint_proxy_defaults() -> None:
    """出站代理默认排除表（NO_PROXY）：设代理时不干扰 Tailscale / iCloud / 回环。"""
    result = subprocess.run(
        ["bash", str(SCRIPT)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, f"shell 测试失败：\n{result.stdout}\n{result.stderr}"
