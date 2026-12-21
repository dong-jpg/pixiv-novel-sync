#!/bin/bash
set -euo pipefail
umask 077

GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
NC='\033[0m'

INSTALL_DIR="${HOME}/pixiv-novel-sync"
SERVICE_NAME="pixiv-novel-sync"
FLASK_PORT=5011
PUBLIC_URL="https://${PIXIV_SERVER_NAME:-pixiv.dongboapp.com}"
BACKUP_SUFFIX="$(date +%Y%m%d_%H%M%S)"
BACKUP_DIR="${INSTALL_DIR}/.backup/${BACKUP_SUFFIX}.$$"
ENV_BACKUP="${BACKUP_DIR}/.env"
CONFIG_BACKUP="${BACKUP_DIR}/config.yaml"

copy_missing_config() {
    local source="$1" target="$2" staged
    if [ ! -f "$source" ] || [ -f "$target" ]; then
        return 0
    fi
    staged="$(mktemp "${target}.bak.XXXXXXXX")"
    if ! cp "$source" "$staged" || ! mv -nT "$staged" "$target"; then
        rm -f "$staged"
        return 1
    fi
    rm -f "$staged"
    test -f "$target"
}

restore_config() {
    copy_missing_config "$ENV_BACKUP" .env
    mkdir -p config
    copy_missing_config "$CONFIG_BACKUP" config/config.yaml
}

on_error() {
    echo -e "${RED}更新失败，正在补回缺失的配置。备份目录：${BACKUP_DIR}${NC}" >&2
    restore_config
    exit 1
}

echo -e "${GREEN}=== Pixiv Novel Sync 更新脚本 ===${NC}"

cd "$INSTALL_DIR"

# 1. 备份配置
echo -e "${GREEN}[1/6] 备份配置...${NC}"
mkdir -p "$INSTALL_DIR/.backup"
mkdir "$BACKUP_DIR"
copy_missing_config .env "$ENV_BACKUP"
copy_missing_config config/config.yaml "$CONFIG_BACKUP"

echo "  创建数据库在线快照并执行 quick_check..."
"$INSTALL_DIR/.venv/bin/python" -m pixiv_novel_sync.cli --config config/config.yaml --env-file .env backup-db "$BACKUP_DIR/library.db"
echo "  数据库快照已校验：$BACKUP_DIR/library.db"
trap on_error ERR

# 2. 拉取最新代码
echo -e "${GREEN}[2/6] 拉取最新代码...${NC}"
UPDATE_BRANCH="$(git symbolic-ref --quiet --short HEAD)"
case "$UPDATE_BRANCH" in
    main|ai-writing) ;;
    *) echo "请先切换到 main 或 ai-writing 分支。" >&2; exit 1 ;;
esac
if ! git diff --quiet || ! git diff --cached --quiet; then
    echo "存在未提交的代码修改，请先保存后更新。" >&2
    exit 1
fi
git rev-parse HEAD > "$BACKUP_DIR/previous-commit.txt"
git fetch origin "$UPDATE_BRANCH"
git merge --ff-only "origin/$UPDATE_BRANCH"

# 3. 清理旧缓存
echo -e "${GREEN}[3/6] 清理旧缓存...${NC}"
find src/pixiv_novel_sync -type f \( -name '*.pyc' -o -name '*.pyo' \) -delete

# 4. 更新依赖
echo -e "${GREEN}[4/6] 更新 Python 依赖...${NC}"
source .venv/bin/activate
python -m pip install -e '.[browser]' -q
python -m playwright install chromium

# 5. 恢复配置
echo -e "${GREEN}[5/6] 检查并补回缺失的配置...${NC}"
trap - ERR
restore_config
copy_missing_config config/config.yaml.example config/config.yaml

# 更新 Nginx 配置
echo -e "${GREEN}[5.5/6] 更新 Nginx 配置...${NC}"

# 确保缓存目录权限正确
sudo chmod -R 775 /var/cache/nginx/pixiv_img 2>/dev/null || true
sudo chmod g+s /var/cache/nginx/pixiv_img 2>/dev/null || true
sudo setfacl -d -m g::rwx /var/cache/nginx/pixiv_img 2>/dev/null || true

bash scripts/install_nginx.sh
echo "  Nginx 配置已更新"

# 更新 systemd 服务配置，清理旧版手工部署留下的脏行
{
    printf '%s\n' '[Unit]'
    printf '%s\n' 'Description=Pixiv Novel Sync Web UI'
    printf '%s\n' 'After=network.target'
    printf '%s\n' ''
    printf '%s\n' '[Service]'
    printf '%s\n' 'Type=simple'
    printf '%s\n' "User=${USER}"
    printf '%s\n' "WorkingDirectory=${INSTALL_DIR}"
    printf '%s\n' "Environment=PATH=${INSTALL_DIR}/.venv/bin:/usr/local/bin:/usr/bin:/bin"
    printf '%s\n' "ExecStart=${INSTALL_DIR}/.venv/bin/pixiv-novel-sync --config config/config.yaml web-token-ui --host 127.0.0.1 --port ${FLASK_PORT}"
    printf '%s\n' 'Restart=always'
    printf '%s\n' 'RestartSec=5'
    printf '%s\n' ''
    printf '%s\n' '[Install]'
    printf '%s\n' 'WantedBy=multi-user.target'
} | sudo tee /etc/systemd/system/${SERVICE_NAME}.service > /dev/null

# 6. 重启服务
echo -e "${GREEN}[6/6] 重启服务...${NC}"
sudo systemctl daemon-reload
sudo systemctl restart ${SERVICE_NAME}

HEALTHY=false
for attempt in $(seq 1 15); do
    sleep 2
    if sudo systemctl is-active --quiet "$SERVICE_NAME" \
        && curl --fail --silent --max-time 2 "http://127.0.0.1:${FLASK_PORT}/api/health" > /dev/null; then
        HEALTHY=true
        break
    fi
done

if [ "$HEALTHY" = true ]; then
    echo -e "${GREEN}=== 更新成功! ===${NC}"
    echo ""
    echo "访问地址: ${PUBLIC_URL}"
    echo "配置与更新前提交记录保留在: ${BACKUP_DIR}"
    echo ""
    echo "缓存管理:"
    echo "  查看缓存大小: du -sh /var/cache/nginx/pixiv_img"
    echo "  清空缓存: sudo rm -rf /var/cache/nginx/pixiv_img/*"
    echo ""
    echo -e "${YELLOW}提示: 如果页面显示旧版样式，请按 Ctrl+Shift+R 强制刷新浏览器缓存${NC}"
else
    echo -e "${RED}服务启动失败，请检查日志${NC}"
    sudo journalctl -u ${SERVICE_NAME} --no-pager -n 20
    echo "更新前提交与配置备份: ${BACKUP_DIR}；数据库迁移后请按备份方案回退。" >&2
    exit 1
fi
