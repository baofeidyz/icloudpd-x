<p align="center">
  <a href="README.md">English</a> | <b>简体中文</b>
</p>

# icloudpd-x — 可靠的 iCloud 照片备份

> [!WARNING]
> **icloudpd-x 目前处于 Beta 测试阶段，可能存在 Bug。** 备份可能遗漏文件，进度显示也可能不准确。请另外保留一份独立的照片和视频副本，删除原件前务必核验备份。
>
> Beta 版本按 `v0.0.8-beta.1`、`v0.0.8-beta.2` 的格式递增。Docker 镜像标签省略开头的 `v`。测试期间，`latest` 也可能指向 Beta 版本。

基于 [icloudpd](https://github.com/icloud-photos-downloader/icloud_photos_downloader)（icloud-photos-downloader）
**二次开发**的增强版：同样的成熟下载引擎，套上一层完全托管的使用体验。

- **全程 WebUI 或 Telegram Bot 操作** —— 登录、2FA、备份范围、调度、校验，无需终端
- **内置 Tailscale** —— 浏览器一键登录并自动获得 HTTPS 证书，无需公网端口、无需自建反代
- **多国语言界面** —— 简体中文、繁體中文、English、日本語、한국어
- **默认支持云上贵州** —— 中文界面自动勾选「云上贵州（中国大陆 iCloud）」，大陆 Apple ID 开箱即用
- **对图库做真实盘点** —— 备份进度实时可见、四级文件校验、诚实的完成结论，绝无盲目"已完成"

核心原则：**避免下载进程提前退出却误报完成** —— 扫描可信、任务可恢复、校验诚实。

## ⚠️ 数据安全与免责声明

- **请务必自行备份重要数据。** 照片与视频是不可再生的个人资产：磁盘故障、文件系统损坏、软件缺陷、误操作都可能造成备份目标上的数据丢失。请为重要数据保留**独立的多份备份**（例如：本服务之外，再保留云端原件 + 另一块独立物理介质），**不要把任何单一副本当作唯一备份**。
- **禁止将服务端口直接映射/转发到公网。** WebUI 界面未做公网环境加固（HTTP 明文传输、无防暴力破解基础设施之外的网络层防护），直接暴露公网有被扫描、入侵与数据泄露的风险。远程访问请使用**内置 Tailscale**（推荐，零公网暴露）或**反向代理 + HTTPS**。
- 本项目按「现状」（AS IS）提供，不附带任何明示或默示的担保（包括但不限于适销性与特定用途适用性）。使用本项目即表示您理解并同意：**作者与贡献者不对任何数据丢失、损坏或由此产生的衍生损失承担责任**。
- 建议开启周期校验（scrub）与 Telegram 完成通知，及时发现备份异常；更换/迁移磁盘前先完整校验一遍。

## 界面预览

![仪表盘——真实进度与有条件的备份结论](docs/screenshots/dashboard-zh.jpg)

| iCloud 认证（全程 WebUI，含 2FA） | 扫描与任务 |
|---|---|
| ![iCloud 认证](docs/screenshots/auth-zh.jpg) | ![扫描与任务](docs/screenshots/scans-zh.jpg) |

| 校验报告 | Telegram 远程操控 |
|---|---|
| ![校验报告](docs/screenshots/verify-zh.jpg) | ![Telegram](docs/screenshots/telegram-zh.jpg) |

## 特性

- 全量扫描云端资源并建立持久化不可变清单（offset 分页 + 云端计数交叉验证）
- 按资源身份及版本计算云端与本地差异（不信任数据库状态，核验磁盘实况）
- 独立下载任务：lease 认领、指数退避重试、429 限流暂停、容器重启恢复
- 四级校验模型（UNVERIFIED → TRANSFER_VERIFIED，即字节与下载时记录的摘要一致）+ 周期性 scrub
- WebUI 展示真实进度与**有条件的**备份结论（绝无无条件"全部永久完整"）
- 旧 icloudpd 目录只读迁移（dry-run 先行，不移动不删除）
- Telegram Bot 远程操控（白名单命令全集 + 客户端菜单按钮）+ WebUI 页面配置与 chat_id 自动发现；状态与事件推送与 WebUI SSE 同源
- Webhook 通知：备份完成等阶段向你自己的服务发 GET/POST（支持 `{{模板变量}}`），内置 MT Photos 图库扫描预设；密钥加密存储、可手动测试发送
- 单向备份不会自动删除文件。清理页可手动将已备份的云端项目移入「最近删除」，保留本地备份

架构见 [ARCHITECTURE.md](ARCHITECTURE.md)；上游审计见 [docs/upstream-audit.md](docs/upstream-audit.md)；
关键决策见 [docs/adr.md](docs/adr.md)。

## 使用条件（Apple 账户要求）

本工具依赖 Apple「在网络上访问 iCloud 数据」接口（上游 [icloudpd 的 iCloud Prerequisites](https://github.com/icloud-photos-downloader/icloud_photos_downloader#icloud-prerequisites) 同样要求），使用前账户须满足：

- **开启「在网络上访问 iCloud 数据」**：iPhone / iPad → 设置 → [你的名字] → iCloud → 在网络上访问 iCloud 数据
- **关闭高级数据保护（ADP）**：设置 → [你的名字] → iCloud → 高级数据保护 → 关闭（上游要求；ADP 开启时 Apple 服务端会返回 ACCESS_DENIED）
- **使用 Apple ID 主密码登录，且账户已开启双重认证（2FA）**：App 专用密码不适用于 iCloud 照片（上游限制，见 [issue #948](https://github.com/icloud-photos-downloader/icloud_photos_downloader/issues/948)）

不满足以上条件时，Apple 服务端会拒绝访问（ACCESS_DENIED）或无法登录——这是 Apple 侧的限制，本项目与上游都无法绕过。

## 快速开始（Docker Compose）

**方式 1：拉取官方镜像（推荐）**——多架构（amd64/arm64），CI 在推送 `v*` tag 后自动发布到 GHCR 与 Docker Hub：

```bash
docker run -d --name icloud-backup --restart unless-stopped \
  -p 7788:7788 \
  -e TZ=Asia/Shanghai -e PUID=99 -e PGID=100 \
  -v /mnt/user/appdata/icloudpd-x/config:/config \
  -v /mnt/user/appdata/icloudpd-x/database:/database \
  -v /mnt/user/photos:/photos \
  ghcr.io/baofeidyz/icloudpd-x:latest
# Docker Hub 同步发布，二选一：docker.io/baofeidyz/icloudpd-x:latest
```

> 镜像在推送 GitHub tag 后才可用（此前请用方式 2）。Unraid 用户可用 CA 模板一键安装，见 [docs/deployment-unraid.md](docs/deployment-unraid.md)。

**方式 2：本地构建**

```bash
git clone https://github.com/baofeidyz/icloudpd-x && cd icloudpd-x
npm install --prefix frontend --no-package-lock --registry=https://registry.npmjs.org/ && npm run build --prefix frontend   # 生成前端产物
docker compose up -d --build
```

访问 `http://127.0.0.1:7788`。**Unraid 部署见 [docs/deployment-unraid.md](docs/deployment-unraid.md)**。

### 使用流程（全程 WebUI，无终端操作）

1. 首次打开 → 设置管理员密码
   - **登录安全**（可选增强）：TOTP 双因素（验证器 App）与通行密钥（Passkey，需 HTTPS 或 localhost）
     可在「登录安全」页绑定；注册通行密钥后密码登录自动禁用（删全部通行密钥自动恢复）
   - **不提供管理员密码重置**：无任何"忘记密码"入口。全部登录凭证（密码 / TOTP / 通行密钥）
     同时丢失时，唯一恢复方式是停止服务、清空 `config` 目录后重新初始化；
     备份进度数据在 `database` 目录，不受影响
2. 「iCloud 认证」页 → 输入 Apple ID 和**登录密码** → 手机收到验证码后输入 → 状态变为 AUTHENTICATED
   （密码仅写入受限文件 `/config/apple-id-password`，0600，不入日志）
   - 账户需开启「设置 > Apple ID > iCloud > **在网络上访问 iCloud 数据**」并**关闭高级数据保护（ADP）**，否则 Apple 返回 ACCESS_DENIED（上游要求）
   - 登录须使用 **Apple ID 主密码**，且账户已开启双重认证（2FA）；**App 专用密码不适用于 iCloud 照片，无法登录**（上游 icloudpd 同样不支持，见 [issue #948](https://github.com/icloud-photos-downloader/icloud_photos_downloader/issues/948)）
3. 仪表盘 → **立即扫描** → **开始备份**。扫描只生成清单，不会自动下载；点「开始备份」才开始下载。
   备份完成后按钮会禁用，并提示「备份完成」，直到再次扫描发现尚未备份的新文件才能重新备份。
   （扫描同时会索引备份目录中**已有的文件**：按文件名+大小匹配到的即计入完成度，
   并由后台自动逐批做哈希核验，已有的历史文件不会被重新下载；核验不通过的
   会被隔离并重新下载。顶部「已验证备份」仍以核验结果为准）
4. 全部任务完成后系统自动触发确认扫描；两次扫描一致且全部校验达标后才显示
   **"已验证备份（范围 / 时间点 / 校验等级）"**——这是本系统唯一的"完成"表述

### 增量扫描、编辑版与本地校验

升级前先停服务并备份配置目录、SQLite 数据库和媒体目录。首次完整扫描会为支持的图库建立基线。随后可在扫描页手动选择增量。没有有效基线时请重新完整扫描。空增量跳过本地目录遍历，不能用来判断本地文件是否完好。增量结果不能单独证明备份完成或用于清理。

自动模式默认运行完整扫描。先将手动增量结果与完整扫描比对，再为通过比对的图库设置服务环境变量 `ICLOUDPD_AUTO_DELTA`，值为逗号分隔的 `account_id:library`（取自 `GET /api/v1/status` 的 `library_checkpoints`）。重启后生效。基线满 7 天或范围改变时自动重建。移除变量并重启可关闭自动增量。

启用前用只读工具把增量结果与一次独立的全量枚举比对：

```sh
.venv/bin/python scripts/shadow_compare.py --config-from <配置目录> --route library --rounds 2
.venv/bin/python scripts/shadow_compare.py --config-from <配置目录> --route shared-lib:<图库名> --rounds 2
```

它把已有会话复制到临时目录（不复制已存密码），使用临时数据库，不下载媒体、不触发备份。报告只含计数和不可逆的记录标签。结论为 `consistent` 才为该图库开启自动增量；`differences` 表示有变化没被增量反映，应保持关闭。

扫描页会显示某个图库上次没有走增量、改用完整扫描的原因（变更令牌过期、记录形态无法解析、变更过多等），以及回退次数。没有变化的增量和只改了收藏、隐藏等属性的增量不产生新清单，也不撤销已完成的确认。

性能参考（合成图库实测，离线）：1 万资产全量约 7 秒、10 万约 65 秒；空增量在任意规模下都是 1 次变化请求、零枚举、零磁盘遍历、零文件哈希。有变化的增量会保留一份清单快照，约每 1 万资产 1 MB、10 万资产 11 MB、不到 1 秒，按历史保留期（默认 365 天）清理。

在“iCloud 认证”页的“备份照片版本”里勾选“编辑后 JPEG（adjusted）”后，编辑过的照片和视频会随备份下载。每次编辑各存一个文件（`-adjusted` 后缀），不覆盖原片，也不覆盖任何已有文件。该选项默认勾选，保存后需重新扫描才生效；取消勾选后下一次扫描会重建增量基线，已下载的文件保留。“替代格式（alternative，-edited 后缀）”是另一个独立选项，同样各存一份。两次扫描之间已撤销的编辑可能无法获取。

校验页的完整校验会重新读取文件内容。快速筛查可跳过大小和修改时间未变的已有基线文件，可能漏掉等长损坏。历史报告可导出 CSV 或 JSON，包含相对路径，请妥善保管。

### iCloud文件清理

在清理页选择账号，按文件大小查看最近完整扫描的清单。清单来自数据库，可能与 iCloud 当前状态有差异。

- 默认使用网格，也可以切换到列表。浏览器会记住选择。网格按需加载 iCloud 缩略图和设备信息，显示文件大小、拍摄时间（浏览器本地时区）和设备型号。设备信息取自媒体元数据，部分文件没有记录。浏览网格会消耗流量，无需下载原片。
- 点击缩略图或文件名可预览单个图片或视频，使用播放器进度条跳转。优先读取本地已验证副本，本地文件不可用或无法播放时，优先请求 iCloud 自带的预览（按该行是原片还是编辑版取对应画面；中等尺寸，缺失时用较大或小尺寸），失败后尝试云端原文件，会消耗流量。预览不转码，HEIC、HEVC 等格式能否显示取决于浏览器和设备。
- 可勾选多个已备份项目，按住 Shift 点击另一项可连续选择当前页的一段。范围内未完成备份的项目会自动跳过。检查所选项目后，输入一次确认语即可批量移入「最近删除」。
- **按整项照片或视频删除。** 例如，选择实况照片的 MOV 文件也会影响配对照片。共享图库操作可能影响其他成员。
- 检查弹窗中的文件和影响范围，手动输入 `我已备份确认删除` 后确认。其他界面语言请按弹窗提示输入对应文字。
- 服务端会复查本地备份，并从 iCloud 流式读取关联文件来比对内容。大文件会消耗相应的下载流量，验证期间请耐心等待。仅文件名与大小匹配不足以放行。未完成备份或无法验证时，本模块拒绝删除。未完成备份的项目在此只读。如需删除，请使用 iOS、iPadOS 或 macOS 上的「照片」App。
- 成功后云端项目移入「最近删除」，本地备份保留。若请求结果不明，请先在 Apple 设备上核实，再重新扫描。

### 旧目录迁移

「迁移」页 → 输入旧 icloudpd 目录路径（容器内，可额外只读挂载）→ dry-run 预览
匹配/歧义/缺失计数 → 确认纳管。未强验证的候选按策略重新下载到独立路径；
**系统不会移动或删除你的旧文件**。

### 多账号体系

支持同一部署备份多个 Apple ID：「iCloud 认证」页输入新的 Apple ID 即可添加账号
（已认证账号重新输入同一 Apple ID 则触发重新登录）。每个账号：

- 独立 iCloud 会话与凭据（`/config/accounts/<id>/`，互不可见；首个账号沿用
  `/config` 根以兼容单账号部署）
- 独立图库清单与下载计划；文件按账号分目录存放（`<PHOTOS_DIR>/account-<id>/`）
- 独立完成判定；仪表盘展示逐账号进度，聚合结论为全账号诚实合并（AND，不取最优）

2FA 支持推送验证码与**短信验证码**（push 失败时可选择可信号码发送）；
每日扫描与确认扫描按账号独立调度。

## 停机与中断恢复

Docker CLI 可用 `docker stop -t 10 <容器名>` 或 `docker restart -t 10 <容器名>`。镜像内置 Tini，Unraid 保持原模板和目录映射即可。Compose 默认给容器 15 秒。可选环境变量 `SHUTDOWN_TIMEOUT_SECONDS` 默认为 8 秒，支持 1 到 3600 秒，外部停止超时须更长。业务进程组最多等待 5 秒，超时后只终止该组，回收最多等 1 秒。查看 `docker logs` 中的 `forced`、`incomplete` 和 `elapsed_ms` 判断退出情况。

每套持久化目录只运行一个实例。重启会回收中断任务并重新下载未完成的文件。已落库但任务尚未提交的文件须通过大小和 SHA-256 核验。已登录账号会重新执行中断的扫描，扫描本身不会启动新备份。保留 `/config`、`/database`、`/photos` 及原密钥，勿手工删除 SQLite WAL 或临时文件。详见[停机与恢复报告](docs/shutdown.md)。

## 开发

```bash
uv sync                                   # 后端（含锁文件 uv.lock）
uv run pytest -m "not real_icloud"        # 全部模拟测试（105+）
uv run pytest -m real_icloud              # 真实账户 smoke test（需环境变量，默认跳过）
uv run ruff check backend tests
npm install --prefix frontend --no-package-lock --registry=https://registry.npmjs.org/ && npm run build --prefix frontend
docker compose up -d --build
```

配置：环境变量 `ICLOUD_BACKUP_DB`（SQLite 路径，**必须本地文件系统，勿放 SMB/NFS**）、
`PHOTOS_DIR`、`PUID`/`PGID`、`PORT`、`BIND_HOST`、`TZ`、`FRONTEND_DIST`。

### Telegram Bot（可选）

推荐全程在 WebUI 配置（底部 dock「Telegram」页），无需终端：

1. 在 Telegram 找 [@BotFather](https://t.me/BotFather) 建一个 bot，拿到 token
2. WebUI「Telegram」页填入 token 并保存（AES-GCM 加密存储，页面只回显尾 4 位掩码）
3. 用你的 Telegram 账号给这个 bot 发任意一条消息 —— 该 chat 会自动出现在页面
   「待发现」面板（SSE 实时推送，无需手动查 chat_id）
4. 点「允许」将其加入白名单
5. 点「发送测试消息」验证链路

**配置来源与兼容**：优先级为环境变量（`TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_IDS`）>
WebUI 加密存储 > 旧文件 `/config/telegram.token` + `/config/telegram.chat_ids`（只读兼容）。
env 用户升级后行为不变；检测到旧文件时页面提供一键迁移（迁入加密存储并删除旧文件，
删除失败仅警告不阻断）。配置保存后热生效，无需重启容器；未配置时功能完全禁用（零网络请求）。

**命令菜单**（channel 启动时经 `setMyCommands` 注册，Telegram 客户端菜单按钮可见；
仅白名单 chat 响应，白名单外消息零副作用）：

`/status /accounts /tasks /scan /pause /resume /retry_failed /verify /scrub /settings /help`

登录与 2FA **仅限 WebUI**：bot 不提供任何接受 Apple ID、密码或验证码的命令；
白名单外或疑似凭证的消息不处理、不回显、不写日志，仅提示经 WebUI 登录。
任务终态、扫描完成、认证暂停等事件会自动推送到允许列表中的聊天
（与 WebUI SSE 同一事件源，内容脱敏；Telegram 页面状态刷新同样以 SSE 为主、轮询兜底）。

### Webhook 通知（可选）

在「备份完成」等阶段向**你自己的服务**发送 HTTP 请求（GET / POST），可带模板变量；
内置 **MT Photos 图库扫描**预设 —— 备份一完成就让新照片出现在 MT Photos 里。
在 WebUI 底部 dock「Webhook」页配置，无需终端：

- **通用 Webhook**：填地址、方法、请求头与请求体。地址 / 请求头 / 请求体里都能写 `{{变量}}`
  （如 `{{verified}}`、`{{failed}}`、`{{time}}`、`{{event}}`）；写在 JSON 值位置时保留类型
  （数字不带引号、布尔为 true/false、对象整体展开），写在引号内则作为文本插入。
- **MT Photos 扫描**：填服务器地址、API Key，点「加载图库列表」选择要扫描的图库即可。
  实际调用的是 MT Photos 的 `GET /gallery/scan/{图库ID}`，请求头带 `x-api-key`。
  API Key 需在 MT Photos 后台由**管理员**账号创建（该接口仅限管理员调用）。
- **调试**：每个端点都有「发送测试请求」，也可对**尚未保存**的表单直接测试；页面回显实际
  发出的请求（密钥已掩码）、响应体与耗时，并区分超时 / 连不上 / TLS / 重定向 / HTTP 错误码。
  注意：对 MT Photos 预设测试会**真的触发一次图库扫描**。

**安全**：端点配置（含 API Key、鉴权头）整体存入 AES-256-GCM 加密存储，页面与日志只出现
尾 4 位掩码；编辑时留空或回传掩码值即保持原密钥。仅允许 `http://` / `https://`，不允许在
地址里内嵌账号密码；**不跟随重定向**（避免把密钥带到别的主机）。全部端点需要管理员登录，
写操作受 CSRF 防护。保存 / 启停 / 删除即时生效，无需重启容器。

**「备份完成」的判定**与本服务其它地方同源：队列里不再有进行中 / 待处理 / 重试等待的任务。
如果本轮有文件最终失败或因需要重新认证而暂停，请求里的 `failed` / `auth_required` 会如实
给出数量（`has_failures` 为 `true`），是否仍触发扫描由你在对端决定。

### 远程访问（内置 Tailscale，可选）

镜像内置 Tailscale，可将 WebUI 安全暴露到你自己的 tailnet —— 这是**推荐的远程访问路径**之一
（spec §13 的"HTTPS 反代或受信 VPN"中 VPN 一项即指此类方案），无需公网暴露端口、无需自配反代。
默认关闭（`TAILSCALE_ENABLED=false`），零额外进程，行为与之前完全一致。

**登录方式（二选一，可叠加）**：

1. **WebUI 登录（推荐，无需 auth key）**：启用后在 WebUI「远程访问」页点击「登录 Tailscale」，
   点击/复制认证链接到任意已登录同一 tailnet 的设备完成认证即可（10 分钟内有效）。
2. **auth key 静默登录**：启动时自动完成，适合无人值守部署。

```yaml
# compose.yaml（完整注释示例见 compose.yaml 内 Tailscale 块）
environment:
  TAILSCALE_ENABLED: 'true'
  # TAILSCALE_AUTH_KEY: 'tskey-auth-xxxxxxxx'   # 可选；见下方"获取 auth key"
```

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `TAILSCALE_ENABLED` | `false` | 启用 Tailscale 管理功能（builtin 模式需 root 运行容器） |
| `TAILSCALE_MODE` | `auto` | `auto`：检测到外部挂载的 `tailscaled.sock`（如 Unraid 插件 "Use Tailscale"）即用外部 daemon，否则启动容器内 `tailscaled`；`builtin`：强制容器内 daemon；`external`：强制外部 socket（容器内不起 daemon） |
| `TS_SOCKET` | `/var/run/tailscale/tailscaled.sock` | tailscaled socket 路径（Unraid 插件挂载到非默认路径时覆盖） |
| `TAILSCALE_AUTH_KEY` | — | 一次性登录 auth key；仅作为 CLI 参数传递，**不会打印到日志**。未设置时服务照常启动，可在 WebUI 登录 |
| `TAILSCALE_EXTRA_ARGS` | — | 透传给 `tailscale up` 的额外 flags，如 `--advertise-exit-node`、`--ssh` |
| `TAILSCALE_STATE_DIR` | `/config/.tailscale` | tailscaled 状态目录（在 /config 卷内，重启不失联） |
| `TAILSCALE_USERSPACE` | `true` | 默认 userspace-networking 模式，**无需 `/dev/net/tun` 与 NET_ADMIN**（Unraid 可用）。设 `false` 切换内核 tun（需 `cap_add: NET_ADMIN` + `/dev/net/tun` 设备映射，见 compose.yaml 注释） |
| `TAILSCALE_SERVE` | `true` | 登录成功后自动 `tailscale serve`，WebUI 以 HTTPS 暴露到 tailnet；失败仅警告不阻断。**仅 builtin 模式**（external 模式下 serve 由宿主机插件管理，容器端口可经节点 Tailnet IP 直达） |
| `TAILSCALE_SERVE_PORT` | 与 `PORT` 一致（7788） | serve 代理的目标端口 |
| `HTTPS_PROXY` / `HTTP_PROXY` | 空（直连） | 出站代理（可选）：所在网络无法直连 Telegram（api.telegram.org）时设置，Telegram 渠道自动经代理连接。地址须从容器内可达（勿用 `127.0.0.1`） |
| `NO_PROXY` | 空 = 默认排除表 | 不经代理的地址。留空时入口脚本自动排除：本机回环 / 内置 Tailscale 与 tailnet / 内网段 / Apple·iCloud——代理只承载 Telegram 流量，**不干扰 Tailscale**，iCloud 同步保持直连。自行填写则原样生效（详见 `docs/deployment-unraid.md`） |

**Unraid Tailscale 插件适配**：Unraid 7 / 官方插件的容器 "Use Tailscale" 开关会把宿主机
插件的 `tailscaled.sock` 挂载进容器（路径与本容器一致），`TAILSCALE_MODE=auto` 会自动检测
并切换为 external 模式——WebUI「远程访问」页直接操作该节点（登录/状态/登出），不会再起
容器内 `tailscaled` 产生多余节点。详见 `docs/deployment-unraid.md`。

**获取 auth key**：登录 [Tailscale 管理台](https://login.tailscale.com/admin/settings/keys) →
Generate auth key，建议选 **Reusable**（重启重登录不失效）。auth key 是敏感凭据，
建议经 env 文件注入而非写进 compose.yaml 提交仓库。

**如何访问**：登录成功后，WebUI 可经两条路径访问——

1. **tailnet IP 直连**：`http://<容器节点的 100.x.x.x>:7788`（WebUI「远程访问」页直接展示节点 IP）
2. **HTTPS（推荐）**：`https://<机器名>.<tailnet 名>.ts.net`（需在管理台开启 MagicDNS 与 HTTPS 证书，`tailscale serve` 自动反代，免自配证书；builtin 模式可在 WebUI 直接开关 serve）

说明：userspace-networking 模式下**入站访问 WebUI 完全可用**；若还需容器内主动访问
tailnet 其他设备（出站），userspace 模式需额外配置 SOCKS/HTTP 代理，或改用内核 tun
模式（`TAILSCALE_USERSPACE=false`）。容器健康检查仍打 `127.0.0.1:7788`，Tailscale
登录状态不参与健康判定（未登录不会导致容器被标记 unhealthy）。停止容器时 tailscaled
随容器一起退出（tini/容器运行时统一收尾）；依赖状态持久化，下次启动自动重连，不做
显式 `tailscale down`（若不 exec 而改用 trap + wait 方式则需自担信号转发复杂度，收益有限）。

## ⚠️ 限制与未实测项（诚实披露）

以下能力经源码审计**实现存在**，但**未经真实 iCloud 账户验证**：

1. **真实认证/2FA 全流程**（SRP 协议、push notification 触发）—— 程序化路径源码确认，真实行为待用户验收；**SMS 验证码 / 2SA 设备选择的 WebUI 编排待补**（当前仅支持推送码）
2. **与云端内容是否一致** —— Apple 的 `fileChecksum` 不是所交付字节的哈希（2026-12 用本地文件核对过），所以校验只能证明文件与下载时记录的摘要一致，不能证明与云端一致。只有清理功能会在删除前逐字节比对云端
3. **Range 断点续传** —— 上游有实现，v0.1 未启用（ADR-0003），失败整体重下
4. **图库范围** —— 共享相册（订阅型）上游不支持；共享图库（iOS 16 多 zone）/ 隐藏 / 最近删除有实现入口但真实覆盖待验证，UI 以 unknown 标示
5. **429 / ACCESS_DENIED 的真实形态与 Retry-After 行为**
6. **FIDO 安全密钥账户**无法纯 WebUI 完成认证（需物理密钥，上游限制）
7. 两次扫描一致**不能证明** Apple 服务端没有系统性遗漏；"已验证备份"仅指接口可见范围内
8. **文件名解密（filenameEnc）与 `res*Fingerprint` 语义**、下载 URL 有效期、分页排序方向（上游源码自相矛盾）—— 均待真实账户实测；v0.1 文件以资源键确定性命名

非目标：照片浏览、AI 分类、双向同步、自动或永久删除云端文件、跨账户去重、高并发下载。

### 重启后的自动恢复与自动重登

服务重启后会先复用落盘 session token 静默恢复登录态；Apple 对刚完成 2FA 的新 token
有约 5-7 分钟的恢复拒绝窗口（cn 域实测更明显），期间恢复失败会每 90 秒自动重试、最多
5 次。全部重试失败（token 确认失效）后，适配器会用落盘的 Apple ID 密码**自动重新
登录**：你的 iPhone 会收到一次 2FA 推送，**批准即可**，全程无需在 WebUI 重输用户名
和密码；推送不可用时 WebUI 会照常引导输入验证码（PENDING_MFA / SMS 分支）。不希望
自动重登触发推送的话，删除配置目录下的 `apple-id-password` 文件即可（之后恢复失败需
手动登录）。

## 故障排查

| 现象 | 处理 |
|---|---|
| 容器反复重启 | `docker logs icloud-backup`；最常见是 /database 在网络挂载上 |
| ACCESS_DENIED | 检查「在网络上访问 iCloud 数据」已开启、ADP 已关闭 |
| 仪表盘"等待认证" | 会话过期，到「iCloud 认证」页重新提交 2FA，队列自动恢复 |
| 任务 RETRY_WAIT 不动 | 指数退避中（默认最长 1 小时）；手动重试会重置计数 |
| 文件校验失败 | 「校验报告」页手动 scrub；损坏文件隔离保留原件，自动生成修复任务 |

## Star History

[![Star History Chart](https://api.star-history.com/svg?repos=baofeidyz/icloudpd-x&type=Timeline)](https://star-history.com/#baofeidyz/icloudpd-x&Timeline)

## 致谢

- [icloud-photos-downloader/icloud_photos_downloader](https://github.com/icloud-photos-downloader/icloud_photos_downloader)
  —— 本项目基于 icloudpd 二次开发；`backend/vendor/` 内的 pyicloud_ipd 亦取自其源码。
- [boredazfcuk/docker-icloudpd](https://github.com/boredazfcuk/docker-icloudpd)
  —— 广受使用的 icloudpd Docker 容器方案，其设计（如 `PHOTO_SIZE` 语义）为本项目提供了参考。

## 许可

MIT（见 [LICENSE](LICENSE)）。`backend/vendor/` 内为 icloud_photos_downloader v1.35.0 的
pyicloud_ipd / foundation（MIT），出处见 [backend/vendor/PROVENANCE.md](backend/vendor/PROVENANCE.md)。
