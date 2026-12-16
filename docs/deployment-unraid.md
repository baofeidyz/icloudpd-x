# Unraid 部署指南

## 前置要求

- Unraid 6.10+（含 Docker 与 Compose Manager 插件）
- 建议数据目录位于 XFS/本地文件系统。**数据库卷（/database）绝对不可放在 SMB/NFS 挂载路径上** —— SQLite 的可靠锁依赖本地文件系统语义，放在网络挂载上会导致数据损坏风险。

## 方式 A：Docker Compose（推荐）

1. 将仓库克隆到 Unraid 主机，例如 `/mnt/user/apps/icloudpd-x`：

   ```bash
   cd /mnt/user/apps/icloudpd-x
   docker compose up -d --build
   ```

2. Unraid Compose Manager 也可直接指向仓库根目录的 `compose.yaml`。

3. 首次启动后访问 `http://<unraid-ip>:8090`（compose 默认只绑定本机回环 —— 如需局域网访问，把 ports 改为 `'8090:8080'`，**并务必配置反向代理 + HTTPS 后再暴露公网**）。

## 方式 B：Community Applications 惯例参数

若制作 CA 模板或手工 `docker run`，按以下参数映射：

| 配置项 | 值 |
|---|---|
| WebUI 端口 | 容器 8080 → 主机 8090（可自定） |
| `/config` | Appdata 路径，如 `/mnt/user/appdata/icloudpd-x/config`（含认证会话，权限受限） |
| `/database` | 本地文件系统路径，如 `/mnt/user/appdata/icloudpd-x/database`（SQLite WAL，勿放 SMB/NFS） |
| `/photos` | 备份目标，如 `/mnt/user/photos`（Sharded 共享卷可写） |
| 旧目录迁移 | 额外只读挂载到 `/legacy-photos`（可选，迁移用，见 README） |
| `PUID` / `PGID` | 与目标目录属主一致（Unraid 默认 `99`/`100` 为 nobody/users，按需设置） |
| `TZ` | 如 `Asia/Shanghai` |

```bash
docker run -d \
  --name icloud-backup \
  --restart unless-stopped \
  -p 8090:8080 \
  -e TZ=Asia/Shanghai -e PUID=99 -e PGID=100 \
  -v /mnt/user/appdata/icloudpd-x/config:/config \
  -v /mnt/user/appdata/icloudpd-x/database:/database \
  -v /mnt/user/photos:/photos \
  icloudpd-x:latest
```

## 首次使用流程（全程 WebUI）

1. 打开 WebUI → 创建管理员密码（首次进入自动引导）。
2. 认证设置页 → 输入 Apple ID → 输入手机收到的 2FA 验证码 → 状态变为已认证。
   - 前提：iPhone 上已开启「设置 > Apple ID > iCloud > 在网络上访问 iCloud 数据」，并**关闭高级数据保护（ADP）**，否则 Apple 服务器返回 ACCESS_DENIED。
3. 仪表盘 → 立即扫描 → 完成后自动生成下载计划并开始同步。
4. 首次备份完成后系统自动做一次确认扫描；确认一致后才显示"已验证备份（范围/时间点/校验等级）"。

## 远程访问：内置 Tailscale（Unraid 下推荐）

镜像内置 Tailscale，默认关闭。启用后 WebUI 只暴露到你自己的 tailnet，**无需把 8090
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
   - tailnet IP 直连：`http://<远程访问页展示的 100.x 地址>:8080`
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
5. 访问：容器端口经节点 Tailnet IP 直达（`http://<节点 100.x>:8080`）。**external 模式下
   serve 由宿主机插件管理**，WebUI 中 serve 开关不可用（页面有说明）。

也可以只装 Unraid 插件、不开 "Use Tailscale"：bridge 网络下容器服务本就经 Unraid 的
tailnet IP + 端口映射可达，此时无需任何容器内 Tailscale 配置。

说明：

- 状态持久化在 `/config/.tailscale`（appdata 卷内），容器重启不失联（builtin 模式）。
- 若想用内核 tun 模式（`TAILSCALE_USERSPACE=false`，支持容器出站访问 tailnet 其他设备），
  需额外 `cap_add: NET_ADMIN` 与 `/dev/net/tun` 设备映射（见 compose.yaml 注释）；
  仅需要远程访问 WebUI 时无需切换。
- tailscale 登录状态不影响容器健康判定（HEALTHCHECK 仍打容器内 127.0.0.1:8080）。
- 停止容器时 tailscaled 随容器退出；下次启动凭持久化状态自动重连。
- builtin 模式下容器内 socket 会调整组权限（chgrp PGID + chmod 660）使降权后的服务进程
  可经 CLI 操作；external 模式的 socket 属宿主机文件，权限不足时 WebUI 会显示修复指引。

## 反向代理建议

- Nginx Proxy Manager / SWAG 均可：转发 8090，开启 HTTPS 与基础认证之外的额外保护。
- 不要将 8090 直接端口转发到公网。
- 启用内置 Tailscale 后，远程访问可以完全不走端口映射（甚至可把 ports 保持在
  `127.0.0.1:8090:8080` 只在本机访问），Tailscale 即 VPN 路径。

## 故障排查

- 容器反复重启：`docker logs icloud-backup` 查看迁移错误；最常见是 /database 在网络挂载上。
- 认证过期：仪表盘会显示"等待认证"，在认证设置页重新输入 2FA 即可，队列自动恢复。
- 权限问题：确认 PUID/PGID 与 /photos 属主匹配；入口脚本仅在 root 启动时 chown。
