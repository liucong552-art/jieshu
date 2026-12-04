#!/usr/bin/env bash
set -euo pipefail

usage() {
    echo '用法：sudo bash portbw-install.sh [--iface eth0]'
}

case "${1:-}" in
    -h|--help) usage; exit 0 ;;
    --iface) [[ $# -eq 2 && -n "$2" ]] || { usage >&2; exit 2; } ;;
    '') [[ $# -eq 0 ]] || { usage >&2; exit 2; } ;;
    *) usage >&2; exit 2 ;;
esac
[[ $EUID -eq 0 ]] || { echo '需要 root' >&2; exit 1; }
for cmd in python3 ip tc systemctl install ln readlink; do
    command -v "$cmd" >/dev/null || { echo "缺少 $cmd" >&2; exit 1; }
done

directory=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
payload=/usr/local/lib/portbw-tbf/portbw.py
entry=/usr/local/sbin/portbw
unit=/etc/systemd/system/portbw-tbf.service
if [[ -e "$entry" || -L "$entry" ]]; then
    [[ -L "$entry" && "$(readlink "$entry")" == "$payload" ]] ||
        { echo "$entry 已被占用" >&2; exit 1; }
fi
if [[ -e "$unit" ]] && ! cmp -s "$directory/portbw-tbf.service" "$unit"; then
    echo "$unit 已被占用" >&2
    exit 1
fi

python3 "$directory/portbw.py" install "$@"
install -d -m 0755 /usr/local/lib/portbw-tbf /usr/local/sbin
install -m 0755 "$directory/portbw.py" "$payload"
[[ -L "$entry" ]] || ln -s "$payload" "$entry"
install -m 0644 "$directory/portbw-tbf.service" "$unit"
systemctl daemon-reload
systemctl enable --now portbw-tbf.service
systemctl is-active --quiet portbw-tbf.service
echo 'portbw 已安装'
