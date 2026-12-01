#!/bin/sh
set -eu

if [ "$(id -u)" -ne 0 ]; then
    printf '%s\n' 'Run with sudo: sudo sh install/prerequisites.sh' >&2
    exit 1
fi

apt-get update
apt-get install -y python3 cron ca-certificates

if [ -d /run/systemd/system ]; then
    systemctl enable --now cron
else
    service cron start
fi

printf '%s\n' 'Dependencies ready. Launch the menu with: sh bin/backup-manager.sh'
