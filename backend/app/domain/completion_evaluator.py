"""完成判定编排 facade：会话管理 + 查询装载 + 纯判定（spec §11）。

分层（service-completion-refactor）：
- 纯判定：`domain/completion.py`（零框架 import，结构测试守护）
- 查询层：`persistence/repos.load_completion_inputs`（SQLAlchemy 集中在此）
- 编排：本模块（开会话、装载数据、委托纯函数）

公开签名与拆分前一致：
`CompletionEvaluator(session_factory, min_verify_level).evaluate(scan_run_id,
confirmation_run_id=...)` 返回 `CompletionEvaluation`（api 聚合层依赖其属性，
零修改兼容）。
"""

from __future__ import annotations

from sqlalchemy.orm import Session, sessionmaker

from backend.app.domain.completion import (
    CompletionEvaluation,
    evaluate_completion,
)
from backend.app.domain.enums import VerifyLevel
from backend.app.persistence.repos import load_completion_inputs


class CompletionEvaluator:
    def __init__(
        self,
        session_factory: sessionmaker[Session],
        min_verify_level: VerifyLevel = VerifyLevel.TRANSFER_VERIFIED,
    ) -> None:
        self.session_factory = session_factory
        self.min_level = min_verify_level

    def evaluate(
        self,
        scan_run_id: int | None,
        *,
        confirmation_run_id: int | None = None,
    ) -> CompletionEvaluation:
        if scan_run_id is None:
            # 从未发起扫描：诚实标注"未开始"，不得谎称"扫描中"（spec §11 诚实原则）
            return CompletionEvaluation(
                complete=False,
                state_label="未开始",
                scan_run_id=None,
                coverage=None,
                scan_finished_at=None,
                min_verify_level=self.min_level.value,
            )
        with self.session_factory() as session:
            inputs = load_completion_inputs(session, scan_run_id, confirmation_run_id)
        if inputs is None:
            ev = CompletionEvaluation(
                complete=False,
                state_label="覆盖不确定",
                scan_run_id=scan_run_id,
                coverage=None,
                scan_finished_at=None,
                min_verify_level=self.min_level.value,
            )
            ev.problems.append("scan run not found")
            return ev
        return evaluate_completion(
            inputs, scan_run_id=scan_run_id, min_level=self.min_level
        )
