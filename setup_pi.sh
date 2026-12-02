#!/usr/bin/env bash
# Step 1 of 3. Run ON THE PI from the copied Hue-weather folder:  bash setup_pi.sh
# (1: this   2: setup_control.sh   3: setup_nginx.sh)
# Installs hue_weather.py + config.json to /opt/hue-weather and runs the daily `daemon` as the
# hue-weather service (starts on boot). config.json needs bridge_ip/app_key (from `pair`) and a
# location. With no config.json yet, it starts from config.example.json. It asks for your zip
# code (Enter keeps the current one); you can change it later on the dashboard's Location card.
# NOTE: this OVERWRITES /opt/hue-weather/config.json with the copy next to this script.
set -euo pipefail
SRC="$(cd "$(dirname "$0")" && pwd)"

if [ ! -e "$SRC/config.json" ]; then
  cp "$SRC/config.example.json" "$SRC/config.json"
  echo "== no config.json yet: started one from config.example.json"
fi

CUR=$(python3 -c 'import json,sys; print((json.load(open(sys.argv[1])).get("location") or {}).get("zip") or "")' "$SRC/config.json")
if [ -t 0 ]; then
  echo "== forecast location"
  while true; do
    read -rp "Zip code for the forecast [${CUR:-none set}]: " NEWZIP
    NEWZIP="${NEWZIP// /}"
    if [ -z "$NEWZIP" ]; then
      [ -n "$CUR" ] && break
      echo "   A zip code is needed."
      continue
    fi
    if python3 "$SRC/hue_weather.py" -c "$SRC/config.json" set-zip "$NEWZIP"; then break; fi
    echo "   Try again."
  done
elif [ -z "$CUR" ]; then
  echo "No zip code in config.json. Run:  python3 $SRC/hue_weather.py -c $SRC/config.json set-zip 12345"
  exit 1
fi

sudo mkdir -p /opt/hue-weather
sudo cp "$SRC/hue_weather.py" "$SRC/config.json" /opt/hue-weather/
sudo chown -R "$USER": /opt/hue-weather

echo "== checking the bridge from the Pi =="
python3 /opt/hue-weather/hue_weather.py lights | head -8

sudo tee /etc/systemd/system/hue-weather.service >/dev/null <<EOF
[Unit]
Description=Hue entryway weather light
Wants=network-online.target
After=network-online.target

[Service]
User=$USER
WorkingDirectory=/opt/hue-weather
ExecStart=/usr/bin/python3 /opt/hue-weather/hue_weather.py daemon
Restart=always
RestartSec=30

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now hue-weather
echo "== service status =="
systemctl --no-pager status hue-weather | head -6
echo "Follow the log with:  journalctl -u hue-weather -f"
