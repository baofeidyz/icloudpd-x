"""entrypoint.sh Tailscale 模式检测 shell 测试的 pytest 包装。

真实断言在 tests/shell/test_entrypoint_tailscale.sh（mock PATH + source entrypoint），
本文件让 shell 用例纳入常规 pytest 发现与 CI 报告。
"""

import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "shell" / "test_entrypoint_tailscale.sh"


def test_entrypoint_tailscale_modes() -> None:
    result = subprocess.run(
        ["bash", str(SCRIPT)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, f"shell 测试失败：\n{result.stdout}\n{result.stderr}"
