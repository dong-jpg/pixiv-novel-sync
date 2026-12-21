#!/usr/bin/env bash
set -euo pipefail
umask 077

site=/etc/nginx/sites-available/pixiv-novel-sync
active=/etc/nginx/sites-enabled/pixiv-novel-sync
export PIXIV_SERVER_NAME="${PIXIV_SERVER_NAME:-pixiv.dongboapp.com}"
export PIXIV_SSL_CERTIFICATE="${PIXIV_SSL_CERTIFICATE:-/etc/ssl/certs/${PIXIV_SERVER_NAME}.pem}"
export PIXIV_SSL_CERTIFICATE_KEY="${PIXIV_SSL_CERTIFICATE_KEY:-/etc/ssl/private/${PIXIV_SERVER_NAME}.key}"

mkdir -p .backup
exec 9>>.backup/nginx.lock
if ! flock -n 9; then
    echo '另一项 Nginx 配置更新正在执行。' >&2
    exit 1
fi
for pem in "$PIXIV_SSL_CERTIFICATE" "$PIXIV_SSL_CERTIFICATE_KEY"; do
    if ! sudo test -f "$pem" || ! sudo test -s "$pem"; then
        echo 'Nginx 证书或密钥文件缺失或为空，请先核对证书配置。' >&2
        exit 1
    fi
done
if sudo test -L "$site" || { sudo test -e "$site" && ! sudo test -f "$site"; }; then
    echo 'Nginx 站点配置不是常规文件，已保留现状。' >&2
    exit 1
fi
if sudo test -L "$active"; then
    if [ "$(sudo readlink -f "$active")" != "$site" ]; then
        echo 'Nginx 已启用其他同名配置，请人工核对。' >&2
        exit 1
    fi
elif sudo test -e "$active"; then
    echo 'Nginx 已启用的站点不是符号链接，已保留现状。' >&2
    exit 1
fi

previous=''
installed=false
linked=false
reloading=false

rollback() {
    local status=$?
    trap - EXIT
    if [ "$linked" = true ]; then
        sudo rm -f -- "$active"
    fi
    if [ "$installed" = true ]; then
        if [ -n "$previous" ]; then
            sudo cp -p -- "$previous" "$staged"
            sudo mv -fT -- "$staged" "$site"
        else
            sudo rm -f -- "$site"
        fi
        echo 'Nginx 更新失败，已恢复原站点配置。' >&2
    fi
    sudo rm -f -- "$staged"
    if [ "$reloading" = true ]; then
        sudo nginx -t
        sudo systemctl reload-or-restart nginx
    fi
    exit "$status"
}

staged="$(sudo mktemp "${site}.new.XXXXXXXX")"
trap rollback EXIT
envsubst '${PIXIV_SERVER_NAME} ${PIXIV_SSL_CERTIFICATE} ${PIXIV_SSL_CERTIFICATE_KEY}' \
  < config/nginx/pixiv-novel-sync.conf | sudo tee "$staged" > /dev/null
sudo test -s "$staged"
if sudo test -f "$site"; then
    previous="$(sudo mktemp "${site}.previous.$(date +%Y%m%d_%H%M%S).XXXXXXXX")"
    sudo cp -p -- "$site" "$previous"
    echo "  Nginx 旧配置保留在 $previous"
fi
sudo mv -fT -- "$staged" "$site"
installed=true
if ! sudo test -L "$active"; then
    sudo ln -sT -- "$site" "$active"
    linked=true
fi
sudo nginx -t
reloading=true
sudo systemctl reload-or-restart nginx
trap - EXIT
