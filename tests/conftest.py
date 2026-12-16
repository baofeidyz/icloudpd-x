import sys
from pathlib import Path

# 将仓库根目录加入 sys.path，使 `backend.app` 可作为包导入（uv sync 的 editable 安装
# 视构建后端行为可能未生效；这里显式兜底）。
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
