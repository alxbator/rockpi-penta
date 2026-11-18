#!/usr/bin/env bash
# Install the service from this working copy on the board, without the .deb.
#
#   ./deploy.sh [user@host]        (default: alex@192.168.0.112)
#
# Run it on the Mac. It runs the tests, copies every .py of the service to the
# board, backs up the installed files and /etc/rockpi-penta.conf to
# /var/backups/rockpi-penta-<time>/, installs the files into
# /usr/bin/rockpi-penta/, checks their sha256, restarts the service and shows
# its log. /etc/rockpi-penta.conf and /etc/rockpi-penta.env are not touched:
# the .deb would overwrite both (no conffiles, PWMCHIP=1 kills the fan).
#
# sudo on the board asks for the password once.
set -euo pipefail

SERVICE=rockpi-penta
DEST=/usr/bin/rockpi-penta

remote() {
    # Runs on the board as root: deploy.sh --remote <dir with the files>.
    src=$1  # global: the EXIT trap runs after this function has returned
    trap 'rm -rf "$src"' EXIT

    echo "== Проверка переданных файлов"
    (cd "$src" && sha256sum --quiet -c SHA256SUMS)

    local backup
    backup=/var/backups/$SERVICE-$(date +%Y%m%d-%H%M%S)
    mkdir -p "$backup"
    cp -a "$DEST"/*.py /etc/rockpi-penta.conf "$backup"/
    echo "== Резервная копия: $backup"

    install -m 644 "$src"/*.py "$DEST"/
    (cd "$DEST" && sha256sum --quiet -c "$src"/SHA256SUMS)
    echo "== Установлено в $DEST, суммы совпали:"
    (cd "$DEST" && sha256sum *.py | cut -c1-12,65-)

    local since
    since=$(date '+%Y-%m-%d %H:%M:%S')
    systemctl restart "$SERVICE"
    sleep 10
    echo "== Журнал службы после перезапуска"
    journalctl -u "$SERVICE" --since "$since" --no-pager

    local rollback="sudo cp -a $backup/*.py $DEST/ && sudo systemctl restart $SERVICE"
    if ! systemctl is-active --quiet "$SERVICE"; then
        echo "!! Служба не работает. Откат: $rollback"
        exit 1
    fi
    if journalctl -u "$SERVICE" --since "$since" --no-pager | grep -q Traceback; then
        echo "!! В журнале есть ошибка Python. Если служба ведёт себя неправильно, откат: $rollback"
        exit 1
    fi
    echo "== Готово. Откат, если понадобится: $rollback"
}

if [ "${1:-}" = --remote ]; then
    remote "$2"
    exit
fi

HOST=${1:-alex@192.168.0.112}
self=$(cd "$(dirname "$0")" && pwd)/$(basename "$0")
repo=$(dirname "$self")
pkg=$repo/rockpi-penta/usr/bin/rockpi-penta

cd "$repo"
echo "== Версия: $(git log -1 --format='%h %s')"
if [ -n "$(git status --porcelain -- rockpi-penta)" ]; then
    echo "   плюс незакоммиченные изменения"
fi

echo "== Тесты"
python3 -m unittest -q

stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
cp "$pkg"/*.py "$stage"/
cp "$self" "$stage"/deploy.sh
(cd "$stage" && shasum -a 256 *.py > SHA256SUMS)

echo "== Копирование на $HOST"
dir=$(ssh "$HOST" mktemp -d /tmp/$SERVICE-deploy.XXXXXX)
scp -q "$stage"/* "$HOST:$dir/"
ssh -t "$HOST" sudo bash "$dir/deploy.sh" --remote "$dir"
