#!/bin/sh
set -eu

engine=${CONTAINER_ENGINE:-}

is_running() {
    command -v "$1" >/dev/null 2>&1 && "$1" ps --format '{{.Names}}' 2>/dev/null | grep -qx workload-backup
}

if [ -z "$engine" ]; then
    for candidate in podman docker; do
        if is_running "$candidate"; then
            engine=$candidate
            break
        fi
    done
fi

if [ -z "$engine" ] || ! command -v "$engine" >/dev/null 2>&1; then
    printf 'Could not find the running backup container. Set CONTAINER_ENGINE to podman or docker.\n' >&2
    exit 1
fi

exec "$engine" exec workload-backup python3 backup.py --once
