# 脱敏 Fixture

按上游 icloudpd v1.35.0 源码结构建模的响应样例，全部为合成数据：
无真实账号、无真实照片、无有效签名 URL。

- `photos_page.json`：/records/query 分页响应结构（CPLAsset + CPLMaster，含共享 Master 场景）
- `asset_versions.json`：CPLMaster/CPLAsset 的 Res/FileType/downloadURL/fileChecksum 字段结构
- `count_batch.json`：/internal/records/query/batch 计数响应结构
