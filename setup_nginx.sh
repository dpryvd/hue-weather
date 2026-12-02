#!/usr/bin/env bash
# Step 3 of 3 (1: setup_pi.sh   2: setup_control.sh   3: this).
# One-time install of nginx as the Pi's front web server. Run ON THE PI (asks for your sudo password once):
#   ssh -t tcolarusso@pi-cerro.home.arpa 'bash ~/hue-weather/setup_nginx.sh'
#
# After this:
#   http://pi-cerro.home.arpa/              home page   (/var/www/pi-cerro/index.html, owned by you: edit without sudo)
#   http://pi-cerro.home.arpa/hue-weather/  lamp page   (proxied to hue_control on 127.0.0.1:8088)
#   http://pi-cerro.home.arpa/<name>/       any static site you copy into /var/www/pi-cerro/<name>/
# hue_control stops listening on the LAN (:8088) and only answers nginx.
#
# Undo:  sudo rm /etc/systemd/system/hue-control.service.d/bind.conf && sudo systemctl daemon-reload \
#        && sudo systemctl restart hue-control && sudo systemctl disable --now nginx
set -euo pipefail
SRC="$(cd "$(dirname "$0")" && pwd)"
WEB=/var/www/pi-cerro
SITE=/etc/nginx/sites-available/pi-cerro

echo "== installing nginx"
sudo apt-get update -qq
sudo apt-get install -y -qq nginx

echo "== web root $WEB (owned by $USER)"
sudo mkdir -p "$WEB"
sudo chown -R "$USER": "$WEB"
if [ -e "$WEB/index.html" ]; then
  echo "   keeping the existing $WEB/index.html"
else
  cp "$SRC/pi-site/index.html" "$WEB/index.html"
fi

echo "== nginx site $SITE"
sudo tee "$SITE" >/dev/null <<'EOF'
# Pi-Cerro front web server (written by hue-weather/setup_nginx.sh)
server {
    listen 80 default_server;
    listen [::]:80 default_server;
    server_name pi-cerro.home.arpa pi-cerro.local pi-cerro _;
    server_tokens off;

    root /var/www/pi-cerro;
    index index.html index.htm;

    # static sites: /var/www/pi-cerro/<name>/...
    location / {
        try_files $uri $uri/ =404;
    }
    location ~ /\. { deny all; }    # no dotfiles

    # Entry lamp: hue_control on localhost:8088
    location = /hue-weather { return 301 /hue-weather/; }
    location = /hue-weather/ {
        proxy_pass http://127.0.0.1:8088/hue-weather.html;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    }
    location /hue-weather/ {
        proxy_pass http://127.0.0.1:8088/;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_read_timeout 60s;     # Stop can take up to ~15 s while the lamp restores
    }
}
EOF
sudo ln -sf "$SITE" /etc/nginx/sites-enabled/pi-cerro
sudo rm -f /etc/nginx/sites-enabled/default
sudo nginx -t

echo "== hue_control: listen on localhost only (nginx is the way in now)"
sudo mkdir -p /etc/systemd/system/hue-control.service.d
printf '[Service]\nEnvironment=HUE_CONTROL_HOST=127.0.0.1\n' | sudo tee /etc/systemd/system/hue-control.service.d/bind.conf >/dev/null

sudo systemctl daemon-reload
sudo systemctl enable --now nginx
sudo systemctl reload nginx
sudo systemctl restart hue-control
sleep 4

echo "== checks"
for path in / /hue-weather/ /hue-weather/api/ping; do
  printf '  %-24s HTTP %s\n' "$path" "$(curl -s -o /dev/null -w '%{http_code}' "http://localhost$path")"
done
echo "  (api/ping says 401 without the token; that's expected)"
ss -ltn | grep -E ':(80|8088) ' | sed 's/^/  listening: /'
echo "Done. Open http://pi-cerro.home.arpa/ on any device on your Wi-Fi."
