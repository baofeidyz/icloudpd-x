# ARCHITECTURE

## 逻辑架构

```mermaid
flowchart TD
  A[iCloud Adapter] --> B[Inventory Scanner]
  B --> C[(SQLite: immutable scan inventory)]
  C --> D[Reconciler]
  D --> E[(Persistent job queue)]
  E --> F[Download Worker]
  F --> G[Verifier and atomic commit]
  G --> H[(NAS files)]
  G --> C
  C --> I[Completion Evaluator]
  I --> J[REST API and SSE]
  J --> K[WebUI]
```

## 模块边界

| 模块 | 职责 | 关键规则 |
|---|---|---|
| `adapters/icloud/` | 隔离 icloudpd/pyicloud_ipd 全部内部 API | 领域模块不得 import 上游内部对象；跨层只传 DTO |
| `domain/` | 资源身份、版本键、状态机、完成判定规则 | 纯领域逻辑，不依赖框架 |
| `inventory/` | 全量扫描、分页处理、清单写入 | 失败不静默；成功清单不可被失败扫描覆盖 |
| `reconciliation/` | 云端/本地差异 → 确定性同步计划 | 以成功 scan_run + policy_version 为输入 |
| `jobs/` | 持久化队列、lease 认领、退避 | SQLite 为权威，调度器只触发 |
| `downloads/` | 流式下载、校验、原子提交、恢复 | 先文件后 DB；绝不静默覆盖用户媒体 |
| `persistence/` | SQLAlchemy 模型与仓储 | SQLite WAL + foreign_keys + busy_timeout |
| `api/` | REST + SSE + 静态资源服务 | 统一错误结构；秘密零泄露 |
| `scheduler/` | 定时触发（APScheduler） | 禁止并发扫描；运行中调度合并 |

## 数据流原则

1. **扫描**（不可变清单）→ **差异**（确定性计划）→ **队列**（lease + 退避）→ **下载**（.part → 校验 → fsync → rename → DB）→ **完成判定**（有条件的诚实结论）。
2. 文件提交顺序：rename 成功后才更新 DB；崩溃恢复依据持久化计划收敛孤儿文件。
3. 校验等级：UNVERIFIED / SIZE_MATCH / TRANSFER_VERIFIED / REMOTE_HASH_VERIFIED / CORRUPT；
   本地 SHA-256 单独不能证明与云端一致。

## 关键决策

见 `openspec/changes/reliable-backup-service/design.md`（D1–D9）与
`docs/upstream-audit.md`（上游事实、能力矩阵、capability flags）。
