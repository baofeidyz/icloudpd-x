# Unraid 部署指南

> **⚠️ 数据安全与免责声明**：磁盘故障、软件缺陷或误操作都可能造成备份目标数据丢失。**请务必自行保留独立的多份备份**，不要把本服务（或任何单一副本）当作唯一备份。**禁止把 7788 端口直接映射/转发到公网**——WebUI 未做公网加固，远程访问请使用内置 Tailscale 或反向代理 + HTTPS。本项目按「现状」提供，作者不对数据丢失或损坏承担责任。

## 前置要求

- Unraid 6.10+（含 Docker 与 Compose Manager 插件）
- 建议数据目录位于 XFS/本地文件系统。**数据库卷（/database）绝对不可放在 SMB/NFS 挂载路径上** —— SQLite 的可靠锁依赖本地文件系统语义，放在网络挂载上会导致数据损坏风险。

## 方式 A：从 registry 拉取（推荐）

官方镜像：`baofeidyz/icloudpd-x`（Docker Hub，Unraid CA 模板默认源），
同一镜像同步发布到 `ghcr.io/baofeidyz/icloudpd-x`，多架构（linux/amd64 + linux/arm64），
由 CI 在推送 `v*` tag 后自动构建发布。

> **镜像可用性**：仓库镜像在 GitHub 上推送首个 `v*` tag（CI 发布流程跑绿）后才存在。
> 在此之前请使用[方式 B：本地构建](#方式-b本地构建)。
> GHCR package 首次发布后默认为 private，需在 GitHub → Packages → icloudpd-x →
> Package settings 中改为 public（一次性操作）。

### 参数基线（三种安装粒度通用）

| 配置项 | 值 |
|---|---|
| WebUI 端口 | 容器 7788 → 主机 7788（可自定） |
| `/config` | Appdata 路径，如 `/mnt/user/appdata/icloudpd-x/config`（含认证会话，权限受限） |
| `/database` | 本地文件系统路径，如 `/mnt/user/appdata/icloudpd-x/database`（SQLite WAL，勿放 SMB/NFS） |
| `/photos` | 备份目标，如 `/mnt/user/photos`（Sharded 共享卷可写） |
| 旧目录迁移 | 额外只读挂载到 `/legacy-photos`（可选，迁移用，见 README） |
| `PUID` / `PGID` | 与目标目录属主一致（Unraid 默认 `99`/`100` 为 nobody/users，按需设置） |
| `TZ` | 如 `Asia/Shanghai` |
| `HTTPS_PROXY` / `HTTP_PROXY` | 留空 = 直连（默认）。所在网络无法直连 Telegram 时填代理地址（见「出站代理」一节） |
| `NO_PROXY` | 留空 = 设了代理时自动使用默认排除表（回环 / Tailscale / 内网 / Apple·iCloud 直连） |

### A-1：Community Applications 模板（最省事）

仓库提供 CA 模板 `unraid/icloudpd-x.xml`（参数即上表基线，bridge 网络、
`--restart unless-stopped`、PUID=99/PGID=100）：

- **在线模板**（CA 收录后）：Apps → 搜索 "icloudpd-x" → Install。
- **手动导入**（收录前）：Apps → （左下）Install from template / 或把模板文件拷到
  Unraid 的 `/boot/config/plugins/dockerMan/templates-user/` 后在 Add Container 页选择。
- 按需调整 Photos 路径与 PUID/PGID → Apply → 打开 WebUI。

### A-2：docker run

```bash
docker run -d \
  --name icloud-backup \
  --restart unless-stopped \
  -p 7788:7788 \
  -e TZ=Asia/Shanghai -e PUID=99 -e PGID=100 \
  -v /mnt/user/appdata/icloudpd-x/config:/config \
  -v /mnt/user/appdata/icloudpd-x/database:/database \
  -v /mnt/user/photos:/photos \
  ghcr.io/baofeidyz/icloudpd-x:latest
```

### A-3：docker compose pull

克隆仓库后无需本地构建，直接拉取镜像（Compose Manager 指向仓库 `compose.yaml` 时，
把 `build:` 段注释掉、`image:` 改为 `ghcr.io/baofeidyz/icloudpd-x:latest`）：

```bash
cd /mnt/user/apps/icloudpd-x
docker compose pull && docker compose up -d --wait
```

`--wait` 会阻塞到容器 HEALTHCHECK（`/health/ready`，含数据库探测）翻转为 healthy，
即 WebUI 真正可用；不带它时命令立即返回，此时迁移/初始化可能仍在进行，稍等片刻再访问。

首次启动后访问 `http://<unraid-ip>:7788`。

## 方式 B：本地构建

无网络拉取条件（或镜像尚未发布）时，将仓库克隆到 Unraid 主机本地构建：

1. 例如克隆到 `/mnt/user/apps/icloudpd-x`：

   ```bash
   cd /mnt/user/apps/icloudpd-x
   docker compose up -d --build
   ```

2. Unraid Compose Manager 也可直接指向仓库根目录的 `compose.yaml`。

3. 首次启动后访问 `http://<unraid-ip>:7788`（compose 默认只绑定本机回环 —— 如需局域网访问，把 ports 改为 `'7788:7788'`，**公网仍禁止直接暴露——务必经反向代理 + HTTPS**）。

## 首次使用流程（全程 WebUI）

1. 打开 WebUI → 创建管理员密码（首次进入自动引导）。
2. 认证设置页 → 输入 Apple ID → 输入手机收到的 2FA 验证码 → 状态变为已认证。
   - 前提：iPhone 上已开启「设置 > Apple ID > iCloud > 在网络上访问 iCloud 数据」，并**关闭高级数据保护（ADP）**，否则 Apple 服务器返回 ACCESS_DENIED。
3. 仪表盘 → 立即扫描 → 开始备份。扫描只生成清单，点「开始备份」才会下载；备份完成后需再次扫描发现新文件才能重新备份。
4. 首次备份完成后系统自动做一次确认扫描；确认一致后才显示"已验证备份（范围/时间点/校验等级）"。

## 远程访问：内置 Tailscale（Unraid 下推荐）

镜像内置 Tailscale，默认关闭。启用后 WebUI 只暴露到你自己的 tailnet，**无需把 7788
端口映射到公网**，也无需自建反向代理。默认 userspace-networking 模式
（`TAILSCALE_USERSPACE=true`）**不依赖 `/dev/net/tun`、不需要 NET_ADMIN**，
在任何 Unraid 版本上开箱即用。

登录方式（二选一）：

- **WebUI 登录（推荐，无需 auth key）**：WebUI「远程访问」页 →「登录 Tailscale」→
  在任意已登录同一 tailnet 的设备上打开认证链接完成认证。
- **auth key 静默登录**：启动时自动完成，适合无人值守。

### 方式一：仅用内置 Tailscale（不装 Unraid 插件）

1. 编辑仓库根目录 `compose.yaml`，取消 Tailscale 注释块中最少一项：

   ```yaml
   environment:
     TAILSCALE_ENABLED: 'true'
     # 可选，无人值守时才需要：
     # TAILSCALE_AUTH_KEY: 'tskey-auth-xxxxxxxx'
   ```

   `docker run` 方式追加 `-e TAILSCALE_ENABLED=true`（auth key 可选）。

2. （仅 auth key 方式）生成 auth key：登录 <https://login.tailscale.com/admin/settings/keys> →
   Generate auth key，选 **Reusable**（容器重启自动重登录不失效）。key 是敏感凭据，
   不要提交进仓库。

3. `docker compose up -d`，打开 WebUI →「远程访问」→「登录 Tailscale」→
   在手机/笔记本（已装 Tailscale 并登录同一 tailnet）打开认证链接。完成后页面直接展示
   Tailnet IPv4 与 MagicDNS 名称。

4. **拿 tailnet 访问地址**：

   - HTTPS（推荐，需管理台开启 MagicDNS 与 HTTPS 证书）：
     `https://<机器名>.<tailnet 名>.ts.net`（「远程访问」页可开关 serve，自动反代到 WebUI）
   - tailnet IP 直连：`http://<远程访问页展示的 100.x 地址>:7788`
     （或 `docker exec icloud-backup tailscale ip -4` 查看）

### 方式二：适配 Unraid Tailscale 插件（宿主机 daemon）

Unraid 7 / 官方 Tailscale 插件的容器 **"Use Tailscale"** 开关会把宿主机插件的
`tailscaled.sock` 挂载进容器（默认路径与内置模式一致），容器以独立节点身份加入 tailnet。
本镜像 `TAILSCALE_MODE=auto`（默认）会自动检测外部 socket 并切换为 **external 模式**：
容器内不再启动 `tailscaled`，WebUI「远程访问」页直接操作插件管理的节点，不会产生多余节点。

启用步骤：

1. 在 Unraid 插件设置中完成宿主机 Tailscale 登录。
2. 编辑本容器：启用 **"Use Tailscale"**（Unraid 7 在 Docker 容器设置内勾选；
   旧版插件方式按插件说明为容器添加 socket 挂载），设置 Tailscale hostname（如 `icloudpd-x`）。
3. 容器环境变量加 `TAILSCALE_ENABLED: 'true'`（`TAILSCALE_MODE` 保持默认 `auto`；
   如需强制外部模式可显式设 `external`）。容器建议以 root（PUID=0 或模板默认）运行，
   否则可能无权访问 socket（WebUI 会给出指引）。
4. 认证：容器日志或 Unraid 插件的 "Tailscale Show" 会给出登录链接；也可在 WebUI
   「远程访问」页点击登录（外部模式同样走 WebUI URL 流程）。
5. 访问：容器端口经节点 Tailnet IP 直达（`http://<节点 100.x>:7788`）。**external 模式下
   serve 由宿主机插件管理**，WebUI 中 serve 开关不可用（页面有说明）。

也可以只装 Unraid 插件、不开 "Use Tailscale"：bridge 网络下容器服务本就经 Unraid 的
tailnet IP + 端口映射可达，此时无需任何容器内 Tailscale 配置。

说明：

- 状态持久化在 `/config/.tailscale`（appdata 卷内），容器重启不失联（builtin 模式）。
- 若想用内核 tun 模式（`TAILSCALE_USERSPACE=false`，支持容器出站访问 tailnet 其他设备），
  需额外 `cap_add: NET_ADMIN` 与 `/dev/net/tun` 设备映射（见 compose.yaml 注释）；
  仅需要远程访问 WebUI 时无需切换。
- tailscale 登录状态不影响容器健康判定（HEALTHCHECK 打容器内 `127.0.0.1:7788/health/ready`，
  健康判定含数据库探测；docker ps 显示 `(healthy)` 即服务真正可用）。
- 停止容器时 tailscaled 随容器退出；下次启动凭持久化状态自动重连。
- builtin 模式下容器内 socket 会调整组权限（chgrp PGID + chmod 660）使降权后的服务进程
  可经 CLI 操作；external 模式的 socket 属宿主机文件，权限不足时 WebUI 会显示修复指引。

## 出站代理（可选，用于 Telegram）

Telegram Bot API（`api.telegram.org`）在部分网络无法直连，表现为「Telegram 渠道」页显示
轮询异常、无法连接。此时在容器上设置**标准代理环境变量**即可，WebUI 无需其他配置：

```text
HTTPS_PROXY   http://192.168.1.10:7890   （代理地址须从容器内可达：宿主机/局域网上的代理
                                           写宿主机局域网 IP，勿写 127.0.0.1）
NO_PROXY      留空即可
```

`NO_PROXY` 留空时，入口脚本会自动补一张默认排除表，保证代理**只承载 Telegram 流量**：

- 本机回环与容器主机名（健康检查、`tailscale serve` 回源）；
- Tailscale 自身：控制面 / 登录 / DERP（`*.tailscale.com`、`*.tailscale.io`）与 tailnet
  （`*.ts.net`、`100.64.0.0/10`、MagicDNS `100.100.100.100`）——保持直连，不干扰内置 Tailscale；
- 内网与链路本地网段、`.local`；
- Apple / iCloud（含照片下载域 `*.icloud-content.com`）——备份主链路保持直连，不改道。

自己填了 `NO_PROXY` 则原样生效、不做合并。如果你的 Tailscale 也需要经过代理，或代理同时
能访问 Apple，可自行删减条目。启动日志出现 `proxy: 已设置出站代理…` 即表示已生效；日志不会
回显代理地址（可能含账号密码）。

## 反向代理建议

- Nginx Proxy Manager / SWAG 均可：转发 7788，开启 HTTPS 与基础认证之外的额外保护。
- **禁止将 7788 直接映射/端口转发到公网**（WebUI 未做公网加固）；远程访问用内置 Tailscale 或反向代理 + HTTPS。
- 启用内置 Tailscale 后，远程访问可以完全不走端口映射（甚至可把 ports 保持在
  `127.0.0.1:7788:7788` 只在本机访问），Tailscale 即 VPN 路径。

## 故障排查

- 容器反复重启：`docker logs icloud-backup` 查看迁移错误；最常见是 /database 在网络挂载上。
- Telegram 渠道显示轮询异常 / 无法连接：多为所在网络无法直连 Telegram，按「出站代理」一节
  设置 `HTTPS_PROXY`；设了代理后若 Tailscale 或 iCloud 同步反而异常，检查是否改写了 `NO_PROXY`
  丢掉了 Tailscale / Apple 的排除条目。
- 认证过期：仪表盘会显示"等待认证"，在认证设置页重新输入 2FA 即可，队列自动恢复。
- 权限问题：确认 PUID/PGID 与 /photos 属主匹配；入口脚本仅在 root 启动时 chown（属主已匹配则零操作）。注意：/photos 只修正挂载点本身属主、不递归——存量文件属主不符时请手工 `chown -R`（`/mnt/user/photos` 在 shfs 上递归 chown 遍历数十万文件可能耗时小时级，启动期自动执行会表现为"容器就绪但网页迟迟不通"）。

## 停机与恢复

使用含停机修复的镜像时，原 CA 模板无需增加参数。默认内部预算为 8 秒，外部停止超时应大于该值。若通过可选环境变量 `SHUTDOWN_TIMEOUT_SECONDS` 调整预算，请同步核对外部超时。不要让两个实例共用同一数据库。查看[恢复范围、实测数据和现场验收步骤](shutdown.md)。
