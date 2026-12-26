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
| `lifecycle.py` | 容器内独立监督进程（Tini 之下）：在独立会话中启动入口脚本，转发一次 TERM/INT 给受管进程组，逾期只对该组 SIGKILL | 应用进入 STOPPING 后关闭任务入口并取消下载和扫描；不区分归属的全局 kill 被禁止，详见 `docs/shutdown.md` |
| `channel/` | 通知渠道：EventHub → ChannelManager（单一扇出线程）→ 各渠道 | 扇出线程同步调用 `on_event`，阻塞的发送必须在渠道自己的线程里做；事件经统一脱敏层 |
| `channel/webhook/` | 阶段事件 → 用户配置的 HTTP 端点（含 MT Photos 扫描预设） | 独立投递线程；密钥只存加密 SecretStore、对外只出掩码；不跟随重定向 |

## 通知机制（事件 → 渠道）

```
发布方（TaskQueue / 扫描 / 适配器 / SyncCompletionWatcher）
   └─► EventHub ──► ChannelManager（单一扇出线程，逐渠道同步调用 on_event）
                       ├─► TelegramChannel（命令 + 推送）
                       └─► WebhookChannel（on_event 只过滤+入队 → 独立投递线程发 HTTP）
```

- **阶段 → 事件** 的映射见 `channel/webhook/models.py` 的 `STAGES`。目前只有一个阶段：
  `backup_completed`，对应 `sync` 事件。
- **「备份完成」**由 `service/sync_completion.py` 的 `SyncCompletionWatcher` 判定并发布
  `sync` 事件（队列里不再有活动任务）。Telegram 的完成汇总与 Webhook 通知都消费这一条
  事件，判定口径只有一个出处。
- 新增阶段：在 `STAGES` 登记阶段与可用变量，并确保有对应的事件发布点。
- 新增渠道：继承 `channel.base.Channel`，实现 `on_event / start / stop`，注册到
  `ChannelManager`（运行期可注册，列表受锁保护）。

## 数据流原则

1. **扫描**（不可变清单）→ **差异**（确定性计划）→ **队列**（lease + 退避）→ **下载**（.part → 校验 → fsync → rename → DB）→ **完成判定**（有条件的诚实结论）。
2. 文件提交顺序：rename 成功后才更新 DB；崩溃恢复依据持久化计划收敛孤儿文件。
3. 校验等级：UNVERIFIED / SIZE_MATCH / TRANSFER_VERIFIED / CORRUPT；
   最高一级表示字节与下载时记录的摘要一致。iCloud 的 fileChecksum 不是所交付字节的哈希，不参与比对。

## 关键决策

见 `openspec/changes/reliable-backup-service/design.md`（D1–D9）与
`docs/upstream-audit.md`（上游事实、能力矩阵、capability flags）。
