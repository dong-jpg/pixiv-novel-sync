#!/usr/bin/env bash
set -euo pipefail

# 历史/高级入口：本脚本只安装旧的 systemd timer 同步任务。
# Web 部署请使用仓库根目录 deploy.sh；不要将本脚本作为 Web 部署入口。

APP_DIR=/opt/pixiv-novel-sync/app
PYTHON_BIN=python3
SERVICE_DIR=/etc/systemd/system

SOURCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

if systemctl is-active --quiet pixiv-novel-sync.timer || systemctl is-enabled --quiet pixiv-novel-sync.timer; then
  echo '请先确认旧 timer 的任务已结束，停止并禁用 pixiv-novel-sync.timer，再安装独立 timer。' >&2
  exit 1
fi

sudo useradd --system --home /opt/pixiv-novel-sync --shell /usr/sbin/nologin pixivsync 2>/dev/null || true
sudo mkdir -p "$APP_DIR"
sudo chown -R "$USER":"$USER" /opt/pixiv-novel-sync

# 单元文件的 WorkingDirectory 是 APP_DIR。在别的目录里建 venv 的话，定时任务找不到解释器。
if [ "$SOURCE_DIR" != "$APP_DIR" ]; then
  tar -C "$SOURCE_DIR" --exclude __pycache__ --exclude '*.pyc' \
    -cf - pyproject.toml README.md LICENSE .env.example config/config.yaml.example \
    src/pixiv_novel_sync deploy/systemd | tar -C "$APP_DIR" -xf -
fi

cd "$APP_DIR"
$PYTHON_BIN -m venv .venv
. .venv/bin/activate
pip install --upgrade pip
pip install .

mkdir -p data/state data/library/public data/library/private
cp -n .env.example .env || true
cp -n config/config.yaml.example config/config.yaml || true

# 服务以 pixivsync 运行，库和虚拟环境必须归它，否则写不了 data/。
sudo chown -R pixivsync:pixivsync /opt/pixiv-novel-sync

sudo cp deploy/systemd/pixiv-novel-bookmarks.service "$SERVICE_DIR/"
sudo cp deploy/systemd/pixiv-novel-bookmarks.timer "$SERVICE_DIR/"
sudo systemctl daemon-reload
sudo systemctl enable --now pixiv-novel-bookmarks.timer
