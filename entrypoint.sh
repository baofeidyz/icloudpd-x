#!/bin/sh
# PUID/PGID 入口（spec §13）：以指定 uid/gid 运行服务。
# 注意：PUID/PGID 由本脚本显式实现，不是自动生效的通用变量。
#
# 内置 Tailscale（可选）：TAILSCALE_ENABLED=true 时在 root 分支后台初始化，
# 同时 gosu 降权运行服务。默认 true（开箱即用）；设为 false 可完全关闭，
# 行为与本文件无 Tailscale 时完全一致。
#
# 运行模式 TAILSCALE_MODE（auto/builtin/external）：
#   builtin  容器内启动 tailscaled（历史行为）
#   external 使用外部挂载的 tailscaled.sock（Unraid Tailscale 插件 "Use Tailscale"
#            会把宿主机插件 socket 挂载到与内置相同的路径），容器内不再起 daemon
#   auto     socket 存在且有监听者 → external；明确拒绝连接（陈旧文件）→ 清理后
#            builtin；不存在 → builtin。默认 auto，无外部 socket 时与 builtin 一致。
# 生效模式经 TS_EFFECTIVE_MODE 传给服务进程，后端只消费、不重复探测。
#
# 注意：本脚本全程不 set -x；TAILSCALE_AUTH_KEY 只以 "$VAR" 形式内联传给 tailscale up，
# 绝不 echo / printf 到日志。
set -e

PUID="${PUID:-1000}"
PGID="${PGID:-1000}"

log() { printf '[entrypoint] %s\n' "$*"; }

# 属主检查/修正原则：绝大多数重启场景挂载点已是 PUID:PGID（首次启动后即不再变动），
# 直接跳过；/photos 严禁递归 chown（原因见函数内注释）。
dir_owner() { stat -c '%u:%g' "$1" 2>/dev/null || true; }

prepare_dirs() {
    # /config、/database 体量小（appdata），递归修正可接受；但属主已匹配时必须跳过：
    # Unraid 数组挂载上即使 chown 是 no-op 也要 fts 遍历整棵树，代价不可控
    for d in /config /database; do
        mkdir -p "$d"
        if [ "$(dir_owner "$d")" = "$PUID:$PGID" ]; then
            continue
        fi
        chown -R "$PUID:$PGID" "$d" 2>/dev/null || true
    done

    # /photos 可能是 Unraid 数组挂载（shfs，数十万文件）：递归 chown 要走遍全库、
    # 耗时可达小时级，且历史上发生在任何日志输出之前——「容器就绪但网页很久才通、
    # docker logs 一片空白」即此。这里只修挂载点本身属主：新文件由服务（以 PUID
    # 运行）写入时自然落成 PUID 属主；存量文件属主不符时请手工对齐
    # （docs/deployment-unraid.md「权限问题」一节）。
    mkdir -p /photos
    if [ "$(dir_owner /photos)" != "$PUID:$PGID" ]; then
        chown "$PUID:$PGID" /photos 2>/dev/null || true
        log "photos: 挂载点属主已修正为 ${PUID}:${PGID}（仅顶层，不递归）"
    fi
}

# —— 出站代理（可选，默认直连，行为与不配置时完全一致）——
# 设置标准代理变量（HTTP_PROXY / HTTPS_PROXY，大小写均可）后，容器内进程的出站 HTTP(S)
# 请求走代理——典型用途：所在网络无法直连 Telegram（api.telegram.org）。代理地址须从
# 容器内可达（宿主机上的代理写 http://<宿主机局域网IP>:端口，勿用 127.0.0.1）。
#
# 代理是进程级的：tailscaled 与 iCloud 客户端都会读到同一组变量（tailscaled 经 Go 的
# httpproxy.FromEnvironment 读取）。为避免干扰 Tailscale、且不让 iCloud 同步/下载改道，
# 设置了代理而 NO_PROXY 为空时补默认排除表：
#   - 本机回环与容器主机名（健康检查、tailscale serve 回源 127.0.0.1:7788）
#   - Tailscale：控制面/登录/DERP（*.tailscale.com、*.tailscale.io）、tailnet（*.ts.net、
#     100.64.0.0/10、MagicDNS 100.100.100.100）——保持直连，与不配代理时一致
#   - 内网/链路本地段、.local
#   - Apple / iCloud（含内容下载域 *.icloud-content.com）——备份主链路保持直连
# 网段条目（10/8、172.16/12、192.168/16、100.64/10、169.254/16）只有 Go 一侧（tailscaled）
# 能识别；Python 标准库按域名后缀匹配，而备份进程只访问 Apple 与 Telegram，已全部覆盖。
# 用户显式给了 NO_PROXY 则原样尊重（想让 Tailscale 也走代理就自行删掉对应条目）。
DEFAULT_NO_PROXY="localhost,127.0.0.1,::1,icloudpd-x,.local,.ts.net,.tailscale.com,.tailscale.io,100.64.0.0/10,100.100.100.100,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,169.254.0.0/16,.icloud.com,.icloud.com.cn,.icloud-content.com,.apple.com,.apple.com.cn"

apply_proxy_defaults() {
    proxy_set=""
    for v in HTTP_PROXY HTTPS_PROXY http_proxy https_proxy ALL_PROXY all_proxy; do
        eval "val=\${$v:-}"
        if [ -n "$val" ]; then
            proxy_set=1
        fi
    done
    [ -n "$proxy_set" ] || return 0

    if [ -z "${NO_PROXY:-}" ] && [ -z "${no_proxy:-}" ]; then
        NO_PROXY="$DEFAULT_NO_PROXY"
        if [ -n "${HOSTNAME:-}" ]; then
            NO_PROXY="$NO_PROXY,$HOSTNAME"
        fi
        export NO_PROXY
        # 不回显代理地址本身（可能含 user:pass@）
        log "proxy: 已设置出站代理；NO_PROXY 为空 → 使用默认排除表（回环 / Tailscale / 内网 / Apple·iCloud 直连）"
    fi
}

# socket 路径可经环境变量覆盖（Unraid 插件可能挂载到非默认路径），默认与内置/插件一致
TS_SOCKET="${TS_SOCKET:-/var/run/tailscale/tailscaled.sock}"
export TS_SOCKET

# 节点主机名（tailnet 内 MagicDNS 名）：默认 icloudpd-x。容器主机名在 Unraid 上是
# 随机 ID，且登录（up 内部 Start 重置 prefs）会冲掉登录前的设置，故登录后须重设
TS_HOSTNAME="${TAILSCALE_HOSTNAME:-icloudpd-x}"

resolve_tailscale_mode() {
    TS_MODE=$(printf '%s' "${TAILSCALE_MODE:-auto}" | tr '[:upper:]' '[:lower:]')
    case "$TS_MODE" in
        auto|builtin|external) ;;
        *)
            log "tailscale: 无效 TAILSCALE_MODE='$TS_MODE'（应为 auto/builtin/external），回退为 auto"
            TS_MODE=auto
            ;;
    esac

    TS_EFFECTIVE_MODE="$TS_MODE"
    if [ "$TS_MODE" = "auto" ]; then
        if [ -S "$TS_SOCKET" ]; then
            # 仅探测本地监听，不等 CLI 或登录。权限不足或队列满时保留外部 socket。
            if python3 -I - "$TS_SOCKET" <<'PYTHON'
import errno, socket, sys
with socket.socket(socket.AF_UNIX) as sock:
    sock.setblocking(False)
    sys.exit(int(sock.connect_ex(sys.argv[1]) in (errno.ECONNREFUSED, errno.ENOENT)))
PYTHON
            then
                TS_EFFECTIVE_MODE=external
                log "tailscale: 检测到外部 tailscaled socket（Unraid 插件？），使用 external 模式"
            else
                log "tailscale: socket 明确拒绝连接（陈旧文件），清理后使用内置模式"
                rm -f "$TS_SOCKET" 2>/dev/null || true
                TS_EFFECTIVE_MODE=builtin
            fi
        else
            TS_EFFECTIVE_MODE=builtin
        fi
    fi

    export TS_EFFECTIVE_MODE
    log "tailscale: 生效模式 ${TS_EFFECTIVE_MODE}"
}

# 后端以 PUID:PGID 降权运行，需要 group 读写 socket 才能通过 CLI 操作 tailscaled。
# external 模式下 socket 是宿主机文件，chgrp 会落到宿主机 inode 且插件重建后权限回落：
# 失败仅告警，由后端在权限不足时给出明确指引。
adjust_socket_perms() {
    if chgrp "$PGID" "$TS_SOCKET" 2>/dev/null && chmod 660 "$TS_SOCKET" 2>/dev/null; then
        return 0
    fi
    log "tailscale: 警告：无法调整 socket 权限；若 WebUI 提示无权限，请以 root 运行容器或检查插件挂载"
    return 1
}

start_builtin_daemon() {
    TS_STATE_DIR="${TAILSCALE_STATE_DIR:-/config/.tailscale}"
    mkdir -p "$TS_STATE_DIR"

    TS_TUN_ARGS="--tun=userspace-networking"
    if [ "${TAILSCALE_USERSPACE:-true}" = "false" ]; then
        TS_TUN_ARGS=""
        log "tailscale: 使用内核 tun 模式（需要 NET_ADMIN 与 /dev/net/tun，缺一不可）"
    fi

    # 固定节点主机名：默认取容器主机名会是 Docker 随机 ID（如 609ae4dbbd75），
    # tailnet 里的 MagicDNS 名随之不可读；显式指定（全局 TS_HOSTNAME）。
    # 注意 tailscaled 没有 --hostname flag（曾误加导致 daemon 起不来），须用 CLI set 设置

    log "tailscale: 启动 tailscaled（状态目录 ${TS_STATE_DIR}）"
    # 必须用 --statedir（而非 --state=文件）：HTTPS 证书的存储根（varroot）由
    # statedir 派生，只传 --state 时 varroot 为空，serve 的 TLS 握手报
    # "no TailscaleVarRoot"；statedir 同时让证书落盘到挂载卷，重建容器不需重签
    tailscaled \
        ${TS_TUN_ARGS} \
        --statedir="${TS_STATE_DIR}" \
        --socket="${TS_SOCKET}" &

    # 等守护进程就绪（最多 10 秒）；超时不退出，下面的 up/status 会给出警告
    i=0
    while [ "$i" -lt 10 ]; do
        if [ -S "${TS_SOCKET}" ]; then
            break
        fi
        i=$((i + 1))
        sleep 1
    done

    log "tailscale: 内置 daemon socket 等待结束"
    adjust_socket_perms || true

    # 节点主机名（EditPrefs）：root 调用无权限问题；未登录状态下设置的是默认
    # profile，登录后若被 prefs 重置冲掉，会回落到容器主机名（compose 已固定 icloudpd-x）
    if tailscale --socket="$TS_SOCKET" set --hostname="$TS_HOSTNAME" >/dev/null 2>&1; then
        log "tailscale: 节点主机名 ${TS_HOSTNAME}"
    else
        log "tailscale: 警告：设置节点主机名失败（daemon 未就绪？）"
    fi
}

# 登录（authkey up / WebUI up）内部会经 Start 重置 prefs，把登录前设置的主机名冲掉，
# 节点回落到容器主机名（Docker 随机 ID；Unraid 模板不固定 hostname，必现）。
# 登录成功后必须重设一次。external 模式 daemon 属宿主机插件，节点名由宿主管理，不代管。
reapply_hostname() {
    if [ "$TS_EFFECTIVE_MODE" = "external" ]; then
        return 0
    fi
    if tailscale --socket="$TS_SOCKET" set --hostname="$TS_HOSTNAME" >/dev/null 2>&1; then
        log "tailscale: 节点主机名已重设为 ${TS_HOSTNAME}（登录重置过 prefs）"
    else
        log "tailscale: 警告：重设节点主机名失败；tailnet 内可能显示为容器随机 ID"
    fi
}

maybe_auto_login() {
    if [ -n "${TAILSCALE_AUTH_KEY:-}" ]; then
        # auth key 经环境变量直接传给 CLI，命令行不回显内容（不落日志）。
        # EXTRA_ARGS 不加引号：允许用户传多个 flag（如 --advertise-exit-node --ssh）。
        # stdout 丢弃：非交互 up 理论上不输出，但认证 URL 若出现即属泄露面；
        # stderr 保留，key 无效等错误仍可见。
        if tailscale --socket="${TS_SOCKET}" up \
            --authkey="${TAILSCALE_AUTH_KEY}" ${TAILSCALE_EXTRA_ARGS:-} >/dev/null; then
            log "tailscale: 登录成功"
            reapply_hostname
        else
            # 失败不阻断服务启动；state 已持久化，修复 key 后重启或在 WebUI 重试登录
            log "tailscale: 警告：登录失败（auth key 无效/过期？）。服务继续启动，可在 WebUI 重新登录"
        fi
    else
        log "tailscale: 未设置 TAILSCALE_AUTH_KEY，跳过自动登录；可在 WebUI 中点击登录完成认证"
    fi
}

# serve 仅限 builtin 模式：serve 的代理目标是 daemon 所在网络命名空间的 127.0.0.1，
# external 模式下 daemon 在宿主机，代理会打到宿主机端口而非容器 WebUI；
# 插件模式下容器端口本身可经节点 tailnet IP 直达，无需 serve。
maybe_serve() {
    if [ "$TS_EFFECTIVE_MODE" = "external" ]; then
        log "tailscale serve: external 模式下由宿主机插件管理暴露，容器内不配置 serve"
        return 0
    fi
    if [ "${TAILSCALE_SERVE:-true}" != "false" ]; then
        TS_SERVE_PORT="${TAILSCALE_SERVE_PORT:-${PORT:-7788}}"
        # 先清残留：state 持久化的 serve 记录可能挂在旧主机名上（曾用随机 ID 注册），
        # 不清则按当前名访问无路由、也无对应证书
        tailscale --socket="${TS_SOCKET}" serve reset >/dev/null 2>&1 || true
        if tailscale --socket="${TS_SOCKET}" serve --bg \
            "http://127.0.0.1:${TS_SERVE_PORT}"; then
            log "tailscale serve: WebUI 已通过 HTTPS 暴露到 tailnet（代理到 127.0.0.1:${TS_SERVE_PORT}）"
        else
            log "tailscale serve: 警告：配置失败（未登录或 tailnet 未开启 HTTPS/MagicDNS），不影响服务启动；仍可用 tailnet IP 直连"
        fi
    fi
}

# 确保运行时用户与 PUID/PGID 一致：镜像构建期已预建系统用户 icloudx（uid/gid 999 系统段），
# 直接 useradd 会因同名用户已存在而失败（错误被 || true 吞掉），icloudx 的 uid 便与
# WebUI 实际运行 uid（PUID）不一致，导致按用户名授权的机制（tailscale operator）失效。
ensure_runtime_user() {
    # 绝不用 userdel -r：home 是 /config，会连带删除用户数据
    userdel icloudx 2>/dev/null || true
    groupdel icloudx 2>/dev/null || true
    groupadd -o -g "$PGID" icloudx 2>/dev/null || true
    useradd -o -u "$PUID" -g "$PGID" -d /config -s /usr/sbin/nologin icloudx 2>/dev/null || true
}

# 给降权运行的后端授权：sudo 免密执行 tailscale CLI（仅限本 daemon socket）。
# 后端（PUID 用户）必须以 root 调 CLI：operator 方案不可靠——未登录 daemon 上
# `up` 内部的 /start 会重置 prefs 清掉 OperatorUser，随后的 login 即被拒。
TS_SUDOERS_FILE="${TS_SUDOERS_FILE:-/etc/sudoers.d/icloudx-tailscale}"

grant_cli_sudo() {
    # 限定命令前缀（二进制 + socket 参数），* 只放开后续子命令与参数
    printf '%s ALL=(root) NOPASSWD: /usr/bin/tailscale --socket=%s *\n' \
        icloudx "$TS_SOCKET" > "$TS_SUDOERS_FILE"
    chmod 0440 "$TS_SUDOERS_FILE" 2>/dev/null || true
    if visudo -cf "$TS_SUDOERS_FILE" >/dev/null 2>&1; then
        export TS_CLI_SUDO=true
        log "tailscale: 已授权 WebUI 经 sudo 调用 tailscale CLI"
    else
        rm -f "$TS_SUDOERS_FILE" 2>/dev/null || true
        log "tailscale: 警告：sudoers 校验失败，WebUI 无法操作 Tailscale"
    fi
}

configure_tailscale() {

    if [ "$TS_EFFECTIVE_MODE" = "external" ]; then
        if [ ! -S "$TS_SOCKET" ]; then
            # 不阻断：服务照常启动，WebUI 显示 unavailable 并给出修复指引
            log "tailscale: 警告：external 模式但 socket 不存在；服务继续启动，WebUI 将显示 unavailable"
        else
            adjust_socket_perms || true
        fi
    else
        start_builtin_daemon
    fi

    # 仅警告不退出：tailscale 状态不参与容器健康判定（HEALTHCHECK 仍打 127.0.0.1:7788）
    if ! tailscale --socket="${TS_SOCKET}" status >/dev/null 2>&1; then
        log "tailscale: 警告：tailscale status 异常（可能未登录），不影响本地服务"
    fi

    maybe_auto_login
    maybe_serve

    # operator 必须最后设置：未登录时 up/serve 等 CLI 会内部走 Start 重置 prefs，
    # 把先前设置的 OperatorUser 一并清掉（实测 serve --bg 即触发）。放最末尾确保
    # 设置不被冲掉。降权后的 WebUI（PUID 用户）对 tailscaled 默认只读，无 operator
    # 时 up/serve 等写操作报 "checkprefs access denied"。builtin 模式下 daemon 是本
    # 容器的，由 root 设置；external 模式 daemon 属宿主机插件，operator 由宿主管理。
    if [ "$TS_EFFECTIVE_MODE" = "builtin" ]; then
        TS_OPERATOR="${TAILSCALE_OPERATOR:-icloudx}"
        if tailscale --socket="$TS_SOCKET" set --operator="$TS_OPERATOR" >/dev/null 2>&1; then
            log "tailscale: operator 已设为 ${TS_OPERATOR}（WebUI 可直接操作）"
        else
            log "tailscale: 警告：设置 operator 失败；WebUI 登录可能提示 access denied"
        fi
    fi
}

# 测试接缝：shell 测试 source 本文件后直接调用各函数，不执行主流程
if [ -z "${ENTRYPOINT_SKIP_MAIN:-}" ]; then

if [ "$(id -u)" = "0" ]; then
    # 启动进度日志必须先于任何可能变慢的步骤（目录准备/迁移）：曾因 chown -R /photos
    # 在 Unraid 数组挂载上遍历数十万文件而数小时无任何输出，无法用 docker logs 定位
    log "starting (uid=0, PUID=${PUID} PGID=${PGID})"
    ensure_runtime_user
    log "preparing dirs (config/database 递归、photos 仅挂载点)"
    prepare_dirs
    log "dirs ready"
    # 必须先于 tailscaled 启动：daemon 与服务进程继承同一组代理变量
    apply_proxy_defaults
    grant_cli_sudo
    if [ "${TAILSCALE_ENABLED:-true}" = "true" ]; then
        # 父进程导出生效模式，后台任务留在受监督的进程组内。
        resolve_tailscale_mode
        configure_tailscale &
    fi
    log "handing over to service (gosu ${PUID}:${PGID} /run.sh)"
    exec gosu "$PUID:$PGID" /run.sh
fi

# 非 root 启动：无法启动 tailscaled（需要 root）。external 模式不依赖本地 daemon，
# 只要 socket 权限允许仍可在 WebUI 中操作。
if [ "${TAILSCALE_ENABLED:-true}" = "true" ]; then
    case "${TAILSCALE_MODE:-auto}" in
        external)
            if [ ! -S "$TS_SOCKET" ]; then
                log "tailscale: 提示：external 模式但 socket 不存在；服务继续启动，WebUI 将显示 unavailable"
            fi
            ;;
        *)
            log "tailscale: 警告：当前非 root 启动，无法运行 tailscaled；请以 root 运行容器后再启用"
            ;;
    esac
fi

log "starting (uid=$(id -u), PUID=${PUID} PGID=${PGID})"
apply_proxy_defaults
prepare_dirs
exec /run.sh

fi # ENTRYPOINT_SKIP_MAIN
