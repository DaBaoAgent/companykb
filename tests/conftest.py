"""pytest 公共配置：把 server/ 放进 sys.path，测试里可以直接 import kb.*。

只测「错了不会立刻报错」的纯逻辑（分词、切块、路径校验、权限解析、依赖环、日志轮转）。
端到端契约仍由 tools/verify_p*.py 负责（需要先起 8788/8789）。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / "server"
if str(SERVER) not in sys.path:
    sys.path.insert(0, str(SERVER))
