# iCloudPD X 停机与恢复验证报告

2026-12-26，本地基线 `4eba859`。Docker Engine 29.8.2，linux/arm64，Compose v5.5.0。测试镜像 `ix-stop:after` 同时包含停机修复和清理页的多选改动，本地镜像 ID 为 `sha256:859ac854294eb515644a4c9fb479e9f7af51b5dd79cb5a8450cc8486f383bbfe`。未发布镜像，未使用生产数据、真实 Apple ID 或 Unraid 主机。

## 根因和证据

在原镜像中让适配器持续处于 CONNECTING，等 Uvicorn 进入应用启动阶段再执行 `docker stop -t 10`。用本地已有镜像挂载原源码时耗时 10.141 秒，重新构建原镜像后耗时 10.185 秒，两次均为 137、OOMKilled=false。相同注入在新镜像上耗时 0.774 秒，退出码 0。这个实验确认了一条可复现的超时路径。缺少故障发生时的 Unraid 进程快照和日志，无法唯一归因那次现场故障。

| 路径 | 审查结果及修改 |
|---|---|
| Dockerfile、entrypoint.sh、run.sh | 原有 Tini 为 PID 1，shell 经 exec、gosu 交接给 Python。迁移在交接前同步运行，内置 tailscaled 由 root 启动，应用随后降权。保留两个脚本和 Tini，新增 STOPSIGNAL SIGTERM 和独立监督进程。 |
| backend/app/lifecycle.py、main.py | 监督进程在单独的会话内拉起入口脚本，记录进程组 ID，转发一次 TERM/INT。服务自己接管 Uvicorn 信号处理，避免退出时重新抛出原信号。独立监督可覆盖 Web 事件循环、线程池或迁移卡住的情况。只向所建进程组发信号，外部 Tailscale 插件不在该组。 |
| api/app.py、api/routers/sse.py | 原有启动等待最长 60 秒，未检查停机。SSE 每次等待队列最多 15 秒，取消协程后线程仍可能阻塞。两者改为每 0.5 秒检查，Web 请求排空限 1 秒，停机时拒绝新请求。 |
| scheduler/scheduler.py、service、inventory | APScheduler 原有 shutdown(wait=False) 无法撤回已运行的作业。下载批间等待本来就用 Event，但原先停机通知晚。现在先关闭任务入口，按页、文件、批次和队列认领检查取消。恢复结束后再启动调度器和工作线程。 |
| jobs、downloads、adapters/icloud/real.py | 下载使用进程内 Python 线程和 vendor HTTP 会话，没有独立的 icloudpd CLI。会话默认请求超时 30 秒，不能限制整次流传输。新增逐块取消、响应 finally 关闭和可取消的会话重试。未更改 vendor 源码。 |
| tailscale/service.py、渠道 | 登录进程的 wait 增加超时，停机拒绝新 CLI 操作。共享渠道管理器停止 Telegram 和 Webhook，和调度器、完成监视器并行清理。 |
| 持久化 | 原来只回收已过期租约，崩溃后可能等待默认 600 秒。现在启动时先恢复编辑版日志，再核对 VERIFYING 文件，最后回收其余活动租约。沿用 SQLite WAL、5 秒 busy_timeout 和作用域会话，退出时释放连接池。无表结构变更。 |

## 时间预算和状态

`SHUTDOWN_TIMEOUT_SECONDS` 默认 8，接受 1–3600 秒，非法值回退到 8。监督进程用收到首个信号的单调时钟计算绝对截止时间。业务组优雅退出窗口最多 5 秒，应用在其中用最多 4.2 秒完成 Web 排空和并行等待，随后释放数据库连接池。逾期仅向受管组发送 SIGKILL，回收最多再等 1 秒，始终受总截止时间限制。更小的配置会缩短这些窗口。Compose 默认 15 秒，Docker 外部限时必须大于内部预算。

日志中 `active` 和 `cancellation_requests` 为信号时活动下载和扫描的快照。检查 `child`、`forced`、`incomplete` 和 `elapsed_ms`。容器退出码 0 表示停止请求已处理，仍须检查日志判断是否有超时清理。阻塞的守护线程在进程退出时由操作系统释放句柄，可能留下待恢复的租约。主进程异常死亡且未收到停止请求时，监督进程清理其余组成员并返回非零。

## 数据边界

- 现有下载器在目标同目录写 .part，完成传输校验后 fsync、原子替换并同步父目录，再写 LocalFile 和任务终态。新增提交锁内的同名资源复核。中断不触发云端清理或删除完整文件。启动仅清理符合下载临时文件格式且未登记的残片。
- 正常取消退回 PENDING，清除租约、进度并退还本次尝试。崩溃遗留的 DOWNLOADING 和 VERIFYING 也会回收。若已有有效传输记录，核对路径、尺寸、SHA-256 和哈希期间文件稳定性后才补交成功。只有文件而没有校验记录时保留文件并重下该资源。未完成文件从头下载。既有唯一活动任务索引和令牌检查防止重复领取。
- 同一数据库只运行一个实例。启动不会逐一重算全库哈希，历史文件继续由对账和周期校验覆盖。仅恢复已持久化的任务。尚未提交入队事务的请求没有可恢复记录。
- 遗留全量扫描标为 CANCELLED / INTERRUPTED。若该库最新记录仍是中断状态，启动时对已认证且未暂停的账号重扫选定范围。增量扫描沿用已提交的游标。扫描不会隐式授权下载。失效会话仍受 Apple 的认证和 2FA 要求约束。

## 实测

测试使用独立容器 ID、临时目录和 fake 适配器。下表为单次墙钟时间，包含 Docker 命令开销。正常停止均为 exited、退出码 0、OOMKilled=false、Error 为空。唯一预期 137 来自主动发送 SIGKILL 的测试。

| 场景 | 秒 | 结果 |
|---|---:|---|
| 空闲、定时器等待 | 0.436 | 正常退出 |
| CONNECTING | 0.776 | 取消启动等待 |
| 等待 MFA，SIGINT | 0.429 | 正常退出 |
| 扫描中 | 0.446 | 重启后重扫完成 |
| 照片流 | 0.501 | 重启恢复 |
| 模拟大视频持续写块 | 0.379 | 重启恢复 |
| 限流退避 | 0.348 | 已观察到 RETRY_WAIT，停止后退出 |
| socket 阻塞读 | 4.470 | 等待到限，守护线程随进程退出，重启恢复 |
| 忽略 TERM 的子孙进程，重复 TERM | 5.240 | 仅对受管组升级信号，单次清理 |
| 人工 docker kill | 0.125 | 预期 137，重启恢复 |
| docker restart -t 10 | 1.693 | 含重新开始监听 |
| docker compose down | 0.610 | 临时 Compose 项目 |
| 仓库 Compose 副本 | 0.632 | 更换镜像、容器名、端口及临时数据目录，关闭 Tailscale，健康后 down |
| 内置 tailscaled，无外网 | 1.017 | 应用内部计时，同组、无强制终止 |
| 内置 tailscaled，PUID 99 / PGID 100 | 1.161 | 同组、无强制终止，内部 1030 ms |
| 2 秒预算，忽略 TERM | 1.538 | 应用内部计时，受管组升级信号 |

启动后 0.1、0.4、0.7 秒分别停止，覆盖入口准备、迁移和服务导入阶段，耗时 0.164、0.154、0.157 秒，均退出 0。SSE 事件流保持打开时停止，原镜像 0.58 秒、退出码 143，新镜像 0.62 秒、退出码 0。没有模拟迁移 DDL 写入瞬间的物理断电。

照片、模拟大视频、阻塞读和 SIGKILL 四组测试均先完成一个文件，再中断第二个文件。重启后 52 个任务均 VERIFIED，最大 attempt_count 为 1，首文件 SHA-256 不变、执行日志只出现一次，未残留下载临时文件。单元测试还覆盖文件入库后任务未提交、同尺寸内容损坏及二次恢复。

## 复测

```sh
uv run ruff check backend tests
uv run pytest -q
cd frontend && npm test && npm run build
docker build -t ix-stop:after .
python3 tests/docker/shutdown.py ix-stop:after
```

本地 Ruff 和 Compose 配置检查通过。pytest 811 通过、3 项真实 iCloud 测试跳过、1 条 Starlette 测试客户端弃用警告。前端 vitest 125 通过，类型检查和构建通过。CI 已配置 amd64 构建后执行容器脚本，远端运行结果尚未验证。

## Unraid 现场验收

保留原 CA 模板、密钥、PUID/PGID 和三个数据映射。无需额外 init、Docker Socket 或特权模式。使用包含修复的镜像后，在维护窗口分别验证空闲和下载中停止。以下命令假设模板默认容器名。

```sh
docker stop -t 10 icloudpd-x
docker inspect --format 'status={{.State.Status}} exit={{.State.ExitCode}} oom={{.State.OOMKilled}} error={{.State.Error}}' icloudpd-x
docker logs --tail 80 icloudpd-x
docker start icloudpd-x
docker restart -t 10 icloudpd-x
```

确认任务恢复后，再在 Unraid 管理界面按现场维护流程停止 Docker 服务和 Array，核对缓存盘是否释放。若日志出现 incomplete reap，检查宿主机进程状态、存储错误及挂载占用。Linux D 状态、损坏的文件系统和设备失联无法由容器内代码保证退出。上述宿主机操作未在本地执行。
