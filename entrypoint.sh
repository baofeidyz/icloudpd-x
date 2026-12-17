#!/bin/sh
# PUID/PGID 入口（spec §13）：以指定 uid/gid 运行服务。
# 注意：PUID/PGID 由本脚本显式实现，不是自动生效的通用变量。
#
# 内置 Tailscale（可选）：TAILSCALE_ENABLED=true 时在本 root 分支先启动 tailscaled，
# 登录成功后再 gosu 降权运行服务。默认 false，行为与本文件无 Tailscale 时完全一致。
#
# 运行模式 TAILSCALE_MODE（auto/builtin/external）：
#   builtin  容器内启动 tailscaled（历史行为）
#   external 使用外部挂载的 tailscaled.sock（Unraid Tailscale 插件 "Use Tailscale"
#            会把宿主机插件 socket 挂载到与内置相同的路径），容器内不再起 daemon
#   auto     socket 存在且可响应 CLI → external；存在但无响应（陈旧文件）→ 清理后
#            builtin；不存在 → builtin。默认 auto，无外部 socket 时与 builtin 一致。
# 生效模式经 TS_EFFECTIVE_MODE 传给服务进程，后端只消费、不重复探测。
#
# 注意：本脚本全程不 set -x；TAILSCALE_AUTH_KEY 只以 "$VAR" 形式内联传给 tailscale up，
# 绝不 echo / printf 到日志。
set -e

PUID="${PUID:-1000}"
PGID="${PGID:-1000}"

log() { printf '[entrypoint] %s\n' "$*"; }

prepare_dirs() {
    for d in /config /database /photos; do
        mkdir -p "$d"
        chown -R "$PUID:$PGID" "$d" 2>/dev/null || true
    done
}

# socket 路径可经环境变量覆盖（Unraid 插件可能挂载到非默认路径），默认与内置/插件一致
TS_SOCKET="${TS_SOCKET:-/var/run/tailscale/tailscaled.sock}"
export TS_SOCKET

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
            # 判定依据是「socket 可响应」而非文件存在：探测含未登录在内的任何 status 响应
            if timeout 5 tailscale --socket="$TS_SOCKET" status >/dev/null 2>&1; then
                TS_EFFECTIVE_MODE=external
                log "tailscale: 检测到外部 tailscaled socket（Unraid 插件？），使用 external 模式"
            else
                log "tailscale: socket 存在但无响应（陈旧文件），清理后使用内置模式"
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

    log "tailscale: 启动 tailscaled（状态目录 ${TS_STATE_DIR}）"
    tailscaled \
        ${TS_TUN_ARGS} \
        --state="${TS_STATE_DIR}/tailscaled.state" \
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

    adjust_socket_perms || true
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
        if tailscale --socket="${TS_SOCKET}" serve --bg \
            "http://127.0.0.1:${TS_SERVE_PORT}"; then
            log "tailscale serve: WebUI 已通过 HTTPS 暴露到 tailnet（代理到 127.0.0.1:${TS_SERVE_PORT}）"
        else
            log "tailscale serve: 警告：配置失败（未登录或 tailnet 未开启 HTTPS/MagicDNS），不影响服务启动；仍可用 tailnet IP 直连"
        fi
    fi
}

start_tailscale() {
    resolve_tailscale_mode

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
}

# 测试接缝：shell 测试 source 本文件后直接调用各函数，不执行主流程
if [ -z "${ENTRYPOINT_SKIP_MAIN:-}" ]; then

if [ "$(id -u)" = "0" ]; then
    groupadd -o -g "$PGID" icloudx 2>/dev/null || true
    useradd -o -u "$PUID" -g "$PGID" -d /config -s /usr/sbin/nologin icloudx 2>/dev/null || true
    prepare_dirs
    if [ "${TAILSCALE_ENABLED:-false}" = "true" ]; then
        start_tailscale
    fi
    exec gosu "$PUID:$PGID" /run.sh
fi

# 非 root 启动：无法启动 tailscaled（需要 root）。external 模式不依赖本地 daemon，
# 只要 socket 权限允许仍可在 WebUI 中操作。
if [ "${TAILSCALE_ENABLED:-false}" = "true" ]; then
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

prepare_dirs
exec /run.sh

fi # ENTRYPOINT_SKIP_MAIN
