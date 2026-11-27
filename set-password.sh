#!/usr/bin/env bash
# 修改 gold.vib-co.de 的 Basic 认证密码（交互输入，不回显、不进 shell 历史）
set -euo pipefail

[ "$(id -u)" -eq 0 ] || { echo "需要 root 运行" >&2; exit 1; }

read -rsp "新密码（不回显）: " P; echo
read -rsp "再输一次: " P2; echo
if [ "$P" != "$P2" ]; then echo "两次输入不一致，未修改" >&2; exit 1; fi
if [ "${#P}" -lt 8 ]; then echo "太短了，至少 8 位" >&2; exit 1; fi

umask 077
printf 'fanhang:%s\n' "$(openssl passwd -apr1 "$P")" > /etc/nginx/.htpasswd-gold
chown root:www-data /etc/nginx/.htpasswd-gold
chmod 640 /etc/nginx/.htpasswd-gold

printf '%s\n' "$P" > /root/gold-watch/.webpass
chmod 600 /root/gold-watch/.webpass
unset P P2

nginx -t >/dev/null 2>&1 && systemctl reload nginx
echo "已更新：旧密码立即失效，新密码可用"
