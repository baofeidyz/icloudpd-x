# 上游审计报告（M0）

版本固定：**icloudpd v1.35.0**（commit `01c5beeee5d428dca5bccab2353a7d2226b52988`，2026-11-28 发布；master 快照 `28e98412`）
许可证：**MIT**（`pyproject.toml`、LICENSE.md）——镜像与源码分发合规，无额外义务。
审计方式：源码静态审阅；所有"需真实账户验证"项均标记为**未验证**，运行时经 capability flag 暴露。

## 1. 包结构事实

- `src/icloudpd/`：CLI 编排层（`base.py` 主循环 2109 行、`authentication.py`、`download.py`、`server/`）。
- `src/pyicloud_ipd/`：**vendored 的 API 层**（pyicloud fork），含 `base.py`（PyiCloudService，1113 行）、`services/photos.py`（1273 行）、`session.py`。
- 关键依赖：`requests`、`srp`（SRP 密码协议）、`fido2`（安全密钥）、`Flask`+`waitress`（内置 WebUI）。
- Python 要求 `>=3.11,<3.16`。

## 2. 认证与会话（源码确认）

| 事实 | 证据 |
|---|---|
| 认证入口为 `PyiCloudService(domain, username, password_provider_fn, response_observer, cookie_directory, client_id, …)` —— 密码经 provider 回调获取，无 TTY 依赖 | `authentication.py:91-99` |
| 2FA 状态查询：`icloud.requires_2fa` / `requires_2sa`（属性） | `pyicloud_ipd/base.py:647-663` |
| **2FA 提交是纯程序化调用**：`icloud.validate_2fa_code(code)`；SMS 路径 `send_2fa_code_sms(device.id)` / `validate_2fa_code_sms` | `authentication.py:262-276` |
| **上游官方已有 WebUI 驱动的 2FA**：`MFAProvider.WEBUI` + `request_2fa_web`（StatusExchange 状态机：NEED_MFA → SUPPLIED_MFA → CHECKING_MFA → NO_INPUT_NEEDED），`server/` 是配套 Flask 应用（`/code`、`/password` POST 路由） | `authentication.py:117-118,286-338`、`server/__init__.py:102,120` |
| **2026+ Apple 流程**：2FA 前必须 `icloud.trigger_push_notification()`（PUT /verify/trusteddevice/securitycode），失败非致命 | `authentication.py:192-199` |
| 安全密钥（FIDO）：无受信号码的账户走 `get_security_key_challenge()` + `confirm_security_key` —— **需要物理密钥交互，WebUI 无法替代** | `authentication.py:185-190` |
| 会话持久化：LWPCookieJar 文件（`cookie_directory` 参数，0o700 目录），启动时 `authenticate()` 优先 `_authenticate_with_token()` 静默续期 | `pyicloud_ipd/base.py:123-172,296-347` |
| 密码协议：SRP（`_authenticate_srp`）为主，raw password 为回退 | `pyicloud_ipd/base.py:387,534` |
| 密码回写：有效密码经 provider writer 保存到所有已配置 provider | `authentication.py:108-112` |

**结论（D2 解除风险）**：WebUI 内完成登录/2FA 无需上游改造。本项目 Adapter 直接驱动 `PyiCloudService`：
`begin_login` → 构造服务（密码 provider 读 /config 受限文件）；`submit_mfa(code)` → `trigger_push_notification()` + `validate_2fa_code(code)`。非 TTY 可行性确认为**源码级确认**（真实行为仍待真实账户验证）。
受限项：FIDO 安全密钥账户无法纯 WebUI 完成（记录为限制）。

## 3. 照片枚举协议（源码确认）

| 事实 | 证据 |
|---|---|
| 分页：**offset 制，无游标**。POST `{service_endpoint}/records/query`，body 内 offset 递增，page_size 默认 100（可配） | `photos.py:709,716-719,758-764` |
| 终止条件：**空 CPLAsset 页**（`if not asset_records: break`）；无服务端 total 校验 | `photos.py:779-781` |
| 云端计数独立接口：`/internal/records/query/batch` + HyperionIndexCountLookup → `itemCount` | `photos.py:711-721` |
| **CPLAsset 与 CPLMaster 分离；多 Asset 可共享一个 Master**（官方注释明确提及 Photos "Duplicate" 场景）；Master 记录可能不在响应内 → 上游**跳过该 Asset 并 warning**（本项目必须记录为问题，不得静默） | `photos.py:764-796` |
| 版本结构：每版本含 `size` / `downloadURL` / `fileChecksum` / `FileType`，按 `{prefix}Res`/`{prefix}FileType` 字段查找（照片与视频各自 LOOKUP 表） | `photos.py:1218-1252` |
| Live Photo： itemType 区分照片/视频/RAW 等（`AssetItemType`），版本表含原片+伴随视频 | `photos.py:1149-1197` |
| 图库覆盖：`private_libraries` / `shared_libraries`（zone 区分）、`hidden()`、`recently_deleted()` 均有实现 | `photos.py:519-543,616-623` |
| 索引状态：`is_running_indexing_state` / `is_failed_on_missing_index` —— 索引未完成有显式检测 | `photos.py:128-155` |

**结论（扫描器对照）**：本项目 FakeAdapter 用 page_no cursor 建模，真实协议是 offset + 空页终止 + 独立 count 接口 —— 语义等价（游标≈offset），扫描器的"意外空页=协议异常"规则需要修正：**真实协议中空 CPLAsset 页就是正常终止**。已列入 Adapter 实现注记（见 §6 偏差清单）。

## 4. 下载与 checksum（源码确认 + 关键限制）

| 事实 | 证据 |
|---|---|
| 下载支持 **HTTP Range 续传**：`photo.download(session, url, start)`；对 .part 追加；校验 `Content-Range` 起点；**服务端忽略 Range 时从头重下（仅一次）** | `download.py:196-227`、`photos.py:156-171` |
| `fileChecksum`：base64 存储 → 解码后 base32 编码**仅用作临时文件名**；上游**从未将 checksum 与下载内容比对** | `download.py:174-177` |
| 上游无内容校验：下载成功 = 响应 ok + 文件落盘 + （版本）大小用于命名/比较 | 全 `download.py` |

**结论**：`REMOTE_HASH_VERIFIED` 的门槛是对的——`fileChecksum` 的语义（哈希对象是什么、什么算法）**上游未验证**，本项目 capability flag `checksum_semantics_verified=false`，真实账户阶段需专门实验（下载同版本两次比较 checksum 稳定性 + 与本地 SHA/其他摘要比对猜测）。在此之前该等级不可达（T16 达标）。
**Range 续传**：上游已实现且带 CDN 异常防护，本项目 v0.1 简化为"不支持续传、失败整体重下"，避免复杂度；flag `range_resume_verified=false`。

## 5. 限流与错误分类（源码确认）

- `icloudpd/base.py:2078-2094`：认证中断可重试；重试错误分类存在但**以日期/异常类型为中心**，无系统化 429/Retry-After 处理 —— 本项目自建退避/限流层（已实现）。
- 未验证：Apple 实际 429 语义与 Retry-After 行为（需真实账户）。

## 6. 与本规格的偏差清单（ADR 触发点）

1. **ADR-0001（待写）**：分页终止语义 —— 上游 offset+空页终止为**正常终止**，与 spec §6"意外空页→异常"冲突。修正：扫描器将"空页且无更多 offset 请求意图"视为终止信号；仍保留 count 接口对比作为完整性交叉验证。Fake Adapter 与真实 Adapter 的 fetch_page 契约统一为：返回 `terminal=True` 仅在空页/终止时。
2. **ADR-0002（待写）**：checksum 语义未验证 → REMOTE_HASH_VERIFIED 默认不可达；严格模式退化为"重下同版本字节比对"。
3. **ADR-0003（待写）**：v0.1 不做 Range 续传（上游有实现，但为控制复杂度推迟；失败整体重下）。
4. **Master 缺失**：上游跳过+warning；本项目必须记录 fatal 问题并使扫描 INCOMPLETE（防静默丢照片）。

## 7. 能力矩阵（capability flags 初始值）

| 能力 | 状态 | 依据 |
|---|---|---|
| 程序化认证（非 TTY） | 源码确认，**真实行为未验证** | `authentication.py` §2 |
| cn 域（云上贵州）认证流程 | 源码确认存在（`domain` 参数，`com`/`cn` 两分支）；**真实行为未验证** → capability flag `china_domain_verified`（默认 false） | `base.py:108-119` |
| WebUI 2FA（状态机模式） | 源码确认上游已有 | `MFAProvider.WEBUI` |
| SMS 2FA 回退 | 源码确认 | `send_2fa_code_sms` |
| FIDO 安全密钥 | **WebUI 不可替代**（需物理交互） | `authentication.py:185-190` |
| offset 分页 + 空页终止 | 源码确认 | `photos.py:779` |
| 云端计数接口 | 源码确认 | `photos.py:711` |
| 多 Asset 共享 Master | 源码确认（官方处理） | `photos.py:764-796` |
| checksum 内容语义 | **未验证**（上游仅用作文件名） | `download.py:174` |
| Range 续传 | 源码确认；本项目 v0.1 不启用 | §4 |
| 共享图库/隐藏/最近删除枚举 | 源码确认实现；**真实覆盖未验证** | `photos.py:519-543` |
| 429/限流行为 | **未验证** | §5 |
| 会话过期表现 | **未验证**（代码有 token 续期路径） | `base.py:296-347` |

## 8. 脱敏 fixture

`tests/fixtures/` 提供：分页响应结构（CPLAsset/CPLMaster）、版本字段（Res/FileType/downloadURL/fileChecksum）、count batch 响应 —— 全部为结构样例，无真实数据（见 tests/fixtures/README.md）。

## 9. 遗留待真实账户验证（M3/用户验收）

1. SRP 认证 + 2FA 全流程实测（含 trigger_push_notification 必要性）
2. 会话过期与静默续期行为
3. 429 / ACCESS_DENIED 实际形态
4. checksum 语义实验（REMOTE_HASH_VERIFIED 解锁）
5. 共享图库/隐藏/最近删除的实际枚举范围
6. 大视频 URL 过期频率

---

## 深度审计补充（并行深度审计代理复核，2026-12-07）

以下为逐行深度审计后新增/修正的事实（与上文冲突处以本节为准）。

### 修正项

1. **分页 resultsLimit = page_size × 2**：默认 page_size=100 时每页实际请求 200 条
   （`photos.py:847`）。本系统 fetch_page 契约不受影响（terminal 语义等价）。
2. **2SA/SMS 路径同样程序化**：旧式 2SA `trusted_devices` + `send_verification_code` /
   `validate_verification_code`（base.py:668,773,781）；SMS fallback
   `send_2fa_code_sms(device_id)` / `validate_2fa_code_sms`（base.py:741,805）。
   当前 RealICloudAdapter 只实现了推送码分支 —— **SMS/2SA 设备选择列入待补**
   （编排 `get_trusted_phone_numbers` → `send_2fa_code_sms` → `validate_2fa_code_sms`）。
3. **共享相册（Shared Albums，订阅型）上游完全不支持**；`--library` 支持的是
   iOS 16 共享图库（多 zone）。能力矩阵修正：共享相册 = unsupported（明确），
   共享图库 = 有实现、真实覆盖未验证。
4. **默认枚举排除 Hidden 与 Recently Deleted**（list_type
   `...WithoutHiddenOrDeleted`，photos.py:213-217）；`hidden`/`recently_deleted`
   属性存在但上游 CLI 从不使用。二者属"有入口未接线"，真实覆盖未验证。
5. **ID 语义澄清**：`PhotoAsset.id` = **master** recordName；asset 自身的
   recordName 才是 assetId 语义。本系统 DTO 用 asset recordName 作外部身份 ——
   与深度审计建议的幂等去重键一致 ✓。
6. **文件名是加密的**：`filenameEnc` 为 STRING 或 ENCRYPTED_BYTES(base64)
   （photos.py:1029-1069）—— v0.1 以资源键命名是对安全回退；filename 解密
   列入真实账户阶段工作。
7. **Rank 漂移风险**：offset 分页中云端插入/删除会使 rank 移动，中断后按
   offset 续扫不可靠 —— 应以 asset recordName 幂等去重（本项目扫描器已全量
   去重 ✓，恢复策略 = 重扫，符合 spec §6.7）。

### 上游可靠性短板（本项目管线已规避）

| 上游短板 | 证据 | 本项目对策 |
|---|---|---|
| 默认 MAX_RETRIES=0，一次失败即弃 | constants.py:6-7 | 退避 8 次 + 抖动 |
| 200 OK + HTML 错误页无检测，原样落盘 | download.py:95-137 | NON_MEDIA_RESPONSE 校验 |
| chunk_size=1024，大文件低效 | download.py:121 | 1 MiB 流式块 |
| checksum 仅作临时文件名，从不校验内容 | download.py:174 | REMOTE_HASH_VERIFIED 门控（ADR-0002） |
| 每次下载后重写 session 文件 | session.py:56-115 | 已知（低成本，接受） |

### 上游内置 WebUI server 的安全警示

上游 Flask server（`server/`）**无任何鉴权且默认绑 0.0.0.0**（cli.py:466-470）——
能连上端口即可提交密码/验证码。本项目**不使用**上游 server；自有 API 层有
管理员认证 + CSRF + 登录限速，compose 默认仅绑回环。

### 新增待真实账户验证项（并入 README 限制清单）

- `res*Fingerprint` 字段：请求了但上游从不解析 —— 抓包确认值与算法，
  可能成为最可靠的幂等指纹
- 排序方向：`direction=ASCENDING` 与上游自身注释 "newest first" 矛盾
  （photos.py:843 vs icloudpd/base.py:1300）—— 依赖时间序前必须实测
- 下载 URL 有效期 TTL
- `filenameEnc` 解密
- client_id：应每账户固定持久化（上游存 session 文件，base.py:143-147）——
  RealICloudAdapter 尚未传 client_id，列入待补
