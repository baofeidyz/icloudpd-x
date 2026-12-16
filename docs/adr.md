# 架构决策记录（ADR）

依据 `docs/upstream-audit.md`（v1.35.0 源码审计）得出。修订规格时先改这里。

## ADR-0001 分页终止语义：空 CPLAsset 页即正常终止

- **背景**：spec §6 将"意外空页"列为协议异常；上游实测协议为 offset 分页，
  空 CPLAsset 页即终止信号（`photos.py:779`），另有独立 count 接口可交叉验证。
- **决策**：扫描器将"空页"视为正常终止（Adapter 层返回 `terminal=True`）；
  保留 count 接口对比作为完整性交叉验证（数量不一致仍为 fatal）。
  游标循环/无进展页/跨页重复的检测保持不变。
- **影响**：`InventoryScanner._enumerate_pages` 的空页分支；FakeAdapter 建模一致。

## ADR-0002 云端 checksum 语义未验证 → REMOTE_HASH_VERIFIED 默认不可达

- **背景**：上游 `fileChecksum` 仅 base64→base32 用作临时文件名，
  从未与内容比对（`download.py:174`）。其哈希对象/算法未知。
- **决策**：`checksum_semantics_verified` flag 默认 false；完成判定不使用
  REMOTE_HASH_VERIFIED；严格模式退化为"重新下载同版本字节比对"。
  真实账户阶段实验解锁（下载两副本对比 checksum 稳定性 + 候选摘要算法）。
- **影响**：UI 不显示"云端 hash 已验证"（T16）；迁移匹配只到 HEURISTIC 级。

## ADR-0003 v0.1 不启用 Range 续传

- **背景**：上游已实现 Range 续传（含 CDN 忽略 Range 的防护），
  但接入会增加 .part 管理复杂度。
- **决策**：v0.1 下载失败整体重下（退避控制成本）；flag `range_resume_verified=false`。
  后续版本可在 Adapter 层引入，需先经真实账户验证 CDN 行为。

## ADR-0004 Master 缺失的 Asset 记为 fatal 问题

- **背景**：上游对 Master 未随响应返回的 Asset 是"跳过 + warning"——
  会静默丢失照片（审计 §3）。
- **决策**：Adapter 产出带 `uncategorized_components` 标记的 Asset，
  扫描器记为 fatal 问题 → 扫描 INCOMPLETE，绝不静默。

## ADR-0005 上游依赖以 vendor 方式引入

- **背景**：PyPI `icloudpd` wheel 不含 `pyicloud_ipd`（仅源码仓库内 vendored）；
  git 依赖在 NAS 构建环境有直连不稳风险。
- **决策**：vendor `pyicloud_ipd` + `foundation` + `icloudpd/paths.py`
  （v1.35.0，MIT）至 `backend/vendor/`，PROVENANCE.md 记录出处与升级流程。
  升级 = 替换目录 + 全量回归。
