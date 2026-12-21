#!/bin/bash
set -euo pipefail
umask 077

# 颜色定义
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
NC='\033[0m'

echo -e "${GREEN}=== Pixiv Novel Sync 部署脚本 ===${NC}"

# 配置
REPO_URL="https://github.com/dong-jpg/pixiv-novel-sync.git"
INSTALL_DIR="${HOME}/pixiv-novel-sync"
SERVICE_NAME="pixiv-novel-sync"
FLASK_PORT=5011       # Flask 内部端口
NGINX_PORT=80         # Nginx 对外端口（用户访问）
BACKUP_DIR="${INSTALL_DIR}/.backup/$(date +%Y%m%d_%H%M%S).$$"
PIXIV_SERVER_NAME="${PIXIV_SERVER_NAME:-pixiv.dongboapp.com}"

# 检测是否已安装
if [ -d "$INSTALL_DIR" ]; then
    echo -e "${YELLOW}检测到已有安装目录: $INSTALL_DIR${NC}"
    read -p "是否更新并重新部署? (y/n): " -n 1 -r
    echo
    if [[ ! $REPLY =~ ^[Yy]$ ]]; then
        echo "已取消"
        exit 0
    fi
fi

# 1. 安装系统依赖
echo -e "${GREEN}[1/8] 安装系统依赖...${NC}"
sudo apt update -qq
sudo apt install -y -qq python3 python3-pip python3-venv git nginx acl gettext-base curl util-linux > /dev/null 2>&1

# 2. 克隆或更新代码
echo -e "${GREEN}[2/8] 获取最新代码...${NC}"
if [ -d "$INSTALL_DIR/.git" ]; then
    cd "$INSTALL_DIR"
    # 备份配置文件
    mkdir -p .backup
    mkdir "$BACKUP_DIR"
    if [ -f .env ]; then
        cp .env "$BACKUP_DIR/.env"
    fi
    if [ -f config/config.yaml ]; then
        cp config/config.yaml "$BACKUP_DIR/config.yaml"
    fi
    echo "  当前配置备份目录：$BACKUP_DIR"

    # 拉取最新代码
    UPDATE_BRANCH="$(git symbolic-ref --quiet --short HEAD)"
    case "$UPDATE_BRANCH" in
        main|ai-writing) ;;
        *) echo "请先切换到 main 或 ai-writing 分支。" >&2; exit 1 ;;
    esac
    if ! git diff --quiet || ! git diff --cached --quiet; then
        echo "存在未提交的代码修改，请先保存后部署。" >&2
        exit 1
    fi
    git fetch origin "$UPDATE_BRANCH"
    git merge --ff-only "origin/$UPDATE_BRANCH"
else
    # 目录已有数据但没有 .git：说明是手工部署或上次 clone 不完整，拒绝覆盖
    if [ -d "$INSTALL_DIR/data" ] || [ -f "$INSTALL_DIR/.env" ] || [ -f "$INSTALL_DIR/config/config.yaml" ]; then
        echo -e "${RED}错误：$INSTALL_DIR 已存在数据/配置但无 .git，拒绝覆盖。${NC}"
        echo -e "${YELLOW}请先备份或手动初始化 git 仓库。${NC}"
        exit 1
    fi
    # 空目录由 git clone 接受；非空目录让 Git 明确拒绝，不递归删除未知文件。
    DEPLOY_BRANCH="${PIXIV_BRANCH:-main}"
    case "$DEPLOY_BRANCH" in
        main|ai-writing) ;;
        *) echo "PIXIV_BRANCH 仅允许 main 或 ai-writing。" >&2; exit 1 ;;
    esac
    git clone --branch "$DEPLOY_BRANCH" "$REPO_URL" "$INSTALL_DIR"
    cd "$INSTALL_DIR"
fi

# 3. 清理旧的 Python 缓存
echo -e "${GREEN}[3/8] 清理旧缓存...${NC}"
find src/pixiv_novel_sync -type f \( -name '*.pyc' -o -name '*.pyo' \) -delete

# 4. 创建虚拟环境并安装依赖
echo -e "${GREEN}[4/8] 安装 Python 依赖...${NC}"
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip -q
python -m pip install -e '.[browser]' -q
python -m playwright install chromium

# 5. 恢复或创建配置文件
echo -e "${GREEN}[5/8] 配置文件...${NC}"
if [ -f .env ]; then
    echo "  保留现有 .env 配置"
elif [ -f "$BACKUP_DIR/.env" ]; then
    cp -n "$BACKUP_DIR/.env" .env
    echo "  已恢复 .env 配置"
elif [ -f ".env.example" ]; then
    cp -n .env.example .env
    # Fresh Nginx installs override example placeholders, not restored user choices.
    sed -i -e 's/^PIXIV_COOKIE_SECURE=.*/PIXIV_COOKIE_SECURE=1/' \
        -e 's/^DASHBOARD_TRUST_PROXY=.*/DASHBOARD_TRUST_PROXY=1/' .env
    echo -e "  ${YELLOW}请编辑 $INSTALL_DIR/.env 填入你的 Pixiv token${NC}"
else
    : > .env
    echo -e "  ${YELLOW}.env.example 不存在，已创建空 .env，请手动填写${NC}"
fi

# 新装时设置安全默认值（已有值的不覆盖）
if ! grep -q "^PIXIV_COOKIE_SECURE=" .env 2>/dev/null; then
    printf '\n%s\n' "PIXIV_COOKIE_SECURE=1" >> .env
    echo "  已设置 PIXIV_COOKIE_SECURE=1"
fi
if ! grep -q "^DASHBOARD_TRUST_PROXY=" .env 2>/dev/null; then
    printf '\n%s\n' "DASHBOARD_TRUST_PROXY=1" >> .env
    echo "  已设置 DASHBOARD_TRUST_PROXY=1（Nginx 已配置 Cloudflare 真实 IP）"
fi

chmod 0600 .env

if [ -f config/config.yaml ]; then
    echo "  保留现有 config.yaml 配置"
elif [ -f "$BACKUP_DIR/config.yaml" ]; then
    cp -n "$BACKUP_DIR/config.yaml" config/config.yaml
    echo "  已恢复 config.yaml 配置"
elif [ -f "config/config.yaml.example" ]; then
    cp -n config/config.yaml.example config/config.yaml
fi

# 创建数据目录
mkdir -p data/state data/library/public data/library/private

# 6. 配置 Nginx
echo -e "${GREEN}[6/8] 配置 Nginx 缓存...${NC}"

# 创建缓存目录
sudo mkdir -p /var/cache/nginx/pixiv_img
sudo chown -R www-data:www-data /var/cache/nginx/pixiv_img
sudo chmod -R 775 /var/cache/nginx/pixiv_img
# 设置 setgid 位，新创建的目录继承组权限
sudo chmod g+s /var/cache/nginx/pixiv_img
# 将当前用户加入 www-data 组
sudo usermod -a -G www-data $(whoami)
# 设置 ACL，让 www-data 和当前用户都有读写权限
sudo setfacl -d -m g::rwx /var/cache/nginx/pixiv_img
sudo setfacl -m g::rwx /var/cache/nginx/pixiv_img

bash scripts/install_nginx.sh
echo "  Nginx 配置完成，监听端口: ${NGINX_PORT}"

# 7. 创建 systemd 服务
echo -e "${GREEN}[7/8] 配置系统服务...${NC}"
sudo tee /etc/systemd/system/${SERVICE_NAME}.service > /dev/null <<EOF
[Unit]
Description=Pixiv Novel Sync Web UI
After=network.target

[Service]
Type=simple
User=$(whoami)
WorkingDirectory=${INSTALL_DIR}
Environment=PATH=${INSTALL_DIR}/.venv/bin:/usr/local/bin:/usr/bin:/bin
ExecStart=${INSTALL_DIR}/.venv/bin/pixiv-novel-sync --config config/config.yaml web-token-ui --host 127.0.0.1 --port ${FLASK_PORT}
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable ${SERVICE_NAME} > /dev/null 2>&1
sudo systemctl restart ${SERVICE_NAME}

# 8. 等待服务启动
echo -e "${GREEN}[8/8] 启动服务...${NC}"
sleep 2

# 检查服务状态
if sudo systemctl is-active --quiet ${SERVICE_NAME} && sudo systemctl is-active --quiet nginx; then
    echo -e "${GREEN}=== 部署成功! ===${NC}"
    echo ""
    echo "访问地址: https://${PIXIV_SERVER_NAME}"
    echo ""
    echo "架构说明:"
    echo "  Nginx (端口 ${NGINX_PORT}) → Flask (端口 ${FLASK_PORT})"
    echo "  图片请求会被 Nginx 缓存到 /var/cache/nginx/pixiv_img"
    echo ""
    echo "常用命令:"
    echo "  查看状态: sudo systemctl status ${SERVICE_NAME}"
    echo "  查看日志: sudo journalctl -u ${SERVICE_NAME} -f"
    echo "  重启服务: sudo systemctl restart ${SERVICE_NAME}"
    echo "  编辑配置: nano ${INSTALL_DIR}/.env"
    echo "  查看缓存: du -sh /var/cache/nginx/pixiv_img"
    echo "  清空缓存: sudo rm -rf /var/cache/nginx/pixiv_img/*"
    echo ""
    echo -e "${YELLOW}提示: 如果页面显示旧版样式，请按 Ctrl+Shift+R (或 Cmd+Shift+R) 强制刷新浏览器缓存${NC}"
else
    echo -e "${RED}服务启动失败，请检查日志:${NC}"
    sudo journalctl -u ${SERVICE_NAME} --no-pager -n 20
    sudo nginx -t 2>&1 || true
    exit 1
fi
