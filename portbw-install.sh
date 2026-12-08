#!/usr/bin/env bash
set -euo pipefail

program_hash=7c301add42b7ecc259b99ce3db0455538a4a8671bb7c28f9f900e71fca7d319c
unit_hash=ef0bddf1146791b3e541bf7a0d78d55dd1c2f4892323c3331895998a61262c31
payload=/usr/local/lib/portbw-tbf/portbw.py
entry=/usr/local/sbin/portbw
service=portbw-tbf.service
unit=/etc/systemd/system/$service
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
unset PORTBW_STATE_DIR PORTBW_RUN_DIR

fail() {
    echo "$*" >&2
    exit 1
}

usage() {
    echo '用法：bash portbw-install.sh check|install [--iface eth0]，或 verify|clear|uninstall'
}

action=${1:-install}
case "$action" in
    --help|-h) usage; exit 0 ;;
    --iface) action=install ;;
    check|install|verify|clear|uninstall) if (( $# )); then shift; fi ;;
    *) usage >&2; exit 2 ;;
esac
case "$action" in
    check|install)
        if (( $# )) && ! [[ $# -eq 2 && $1 == --iface && -n $2 ]]; then
            usage >&2
            exit 2
        fi
        ;;
    *) (( $# == 0 )) || { usage >&2; exit 2; } ;;
esac
[[ $EUID -eq 0 ]] || fail '需要 root'

check_hashes() {
    local directory
    directory=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
    cd -- "$directory"
    printf '%s  %s\n' "$program_hash" portbw.py "$unit_hash" "$service" |
        sha256sum --check --status || fail '配套源码 SHA256 不匹配，请重新下载三个文件'
}

owns_entry() {
    [[ -L "$entry" && "$(readlink -- "$entry")" == "$payload" && -f "$payload" && ! -L "$payload" ]]
}

check_environment() {
    local cmd legacy
    for cmd in python3 ip tc systemctl install ln readlink sha256sum cmp flock; do
        command -v "$cmd" >/dev/null || fail "缺少 $cmd"
    done
    for legacy in /etc/portbw/config.json /usr/local/lib/portbw/portbw.py \
        /etc/systemd/system/portbw-watch.service /etc/systemd/system/portbw-watch.timer \
        /etc/systemd/system/portbw-restore.service; do
        [[ ! -e "$legacy" && ! -L "$legacy" ]] || fail "检测到旧版文件 $legacy，请在新系统安装"
    done
    if [[ -e "$entry" || -L "$entry" ]]; then
        owns_entry || fail "$entry 已被其他程序占用"
    fi
    if [[ -e "$payload" || -L "$payload" ]]; then
        [[ -f "$payload" && ! -L "$payload" ]] && cmp -s portbw.py "$payload" ||
            fail "$payload 已有不同版本，请在新系统安装"
    fi
    if [[ -e "$unit" || -L "$unit" ]]; then
        [[ ! -L "$unit" ]] && cmp -s "$service" "$unit" || fail "$unit 已被占用"
    fi
    python3 -IB -c 'import fcntl, sys; sys.exit(sys.version_info < (3, 8))' ||
        fail '需要 Linux 上的 Python 3.8 或更新版本'
    systemctl show --property=Version >/dev/null
    if (( $# )); then
        ip link show dev "$2" >/dev/null
    else
        ip -j route show default >/dev/null
    fi
    echo 'CHECK PASS'
}

verify() {
    owns_entry || fail '未找到已安装的 portbw'
    systemctl is-active --quiet "$service"
    "$entry" audit
    echo 'VERIFY PASS'
}

clear_policies() {
    python3 -IB - "$payload" "$action" <<'PY'
import runpy
import sys

portbw = runpy.run_path(sys.argv[1])
remove_state = sys.argv[2] == 'uninstall'
state = portbw['STATE']
try:
    with portbw['locked']():
        if remove_state and not state.exists():
            sys.exit(0)
        config = portbw['settings']()
        for port in list(config['ports']):
            portbw['change_port'](config, port, None)
        if remove_state:
            state.unlink()
except (portbw['Error'], OSError, ValueError) as exc:
    sys.exit(f'portbw: {exc}')
PY
}

case "$action" in
    install|clear|uninstall)
        exec 9>/run/lock/portbw-install.lock
        flock -w 30 9
        ;;
esac

case "$action" in
    check|install)
        check_hashes
        check_environment "$@"
        if [[ $action == install ]]; then
            python3 -IB portbw.py install "$@"
            install -d -m 0755 /usr/local/lib/portbw-tbf /usr/local/sbin
            if ! cmp -s portbw.py "$payload"; then
                install -m 0755 portbw.py "$payload"
            fi
            [[ -L "$entry" ]] || ln -s -- "$payload" "$entry"
            install -m 0644 "$service" "$unit"
            systemctl daemon-reload
            systemctl enable --now "$service"
            verify
            echo 'INSTALL PASS'
        fi
        ;;
    verify) verify ;;
    clear|uninstall)
        owns_entry || fail '未找到已安装的 portbw'
        if [[ $action == clear ]]; then
            clear_policies
        else
            [[ -f "$unit" && ! -L "$unit" ]] &&
                printf '%s  %s\n' "$unit_hash" "$unit" | sha256sum --check --status ||
                fail '未找到配套的 systemd 服务'
            clear_policies
            systemctl disable --now "$service"
            rm -f -- "$entry" "$payload" "$unit"
            systemctl daemon-reload
            echo 'UNINSTALL PASS'
        fi
        ;;
esac
