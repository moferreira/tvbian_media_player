#!/bin/bash
# Deploy or update tvbian_media_player on a headless Debian 13 server.
set -euo pipefail
trap 'printf "ERROR: Deployment failed at line %s.\n" "$LINENO" >&2' ERR

if [[ $EUID -ne 0 ]]; then
    echo "ERROR: Run this script as root." >&2
    exit 1
fi
cd /opt/tvbian_media_player
if ! getent passwd tvbian-player >/dev/null || [[ ! -x /usr/bin/cvlc ]]; then
    echo "ERROR: Run ./install.sh first." >&2
    exit 1
fi

# Check Python syntax without leaving bytecode in the checkout.
python3 -c 'from pathlib import Path; compile(Path("player.py").read_text(), "player.py", "exec")'
python3 -B -m unittest -q test_player.py

# Preserve local configuration and existing station data during upgrades.
if [[ ! -e /etc/tvbian_media_player.conf ]]; then
    install -o root -g root -m 0644 tvbian_media_player.conf /etc/tvbian_media_player.conf
else
    # Append missing options without overwriting existing configuration.
    if ! grep -Eq '^[[:space:]]*PLAYER_NAME[[:space:]]*=' /etc/tvbian_media_player.conf; then
        printf '\n# Display name (page heading and browser title).\nPLAYER_NAME="TVBian Media Player"\n' >> /etc/tvbian_media_player.conf
    fi
    if ! grep -Eq '^[[:space:]]*DISK_RESERVE_MB[[:space:]]*=' /etc/tvbian_media_player.conf; then
        printf '\n# Minimum free space on the media filesystem (MiB).\nDISK_RESERVE_MB=1024\n' >> /etc/tvbian_media_player.conf
    fi
    if ! grep -Eq '^[[:space:]]*PAGE_BACKGROUND_COLOR[[:space:]]*=' /etc/tvbian_media_player.conf; then
        printf '\n# Outer page background color (#RRGGBB).\nPAGE_BACKGROUND_COLOR="#000000"\n' >> /etc/tvbian_media_player.conf
    fi
    if ! grep -Eq '^[[:space:]]*PLAYER_BACKGROUND_COLOR[[:space:]]*=' /etc/tvbian_media_player.conf; then
        printf '\n# Main player panel background color (#RRGGBB).\nPLAYER_BACKGROUND_COLOR="#e3f2fd"\n' >> /etc/tvbian_media_player.conf
    fi
fi
install -d -o tvbian-player -g tvbian-player -m 0750 /var/lib/tvbian_media_player
install -d -o tvbian-player -g tvbian-player -m 0700 /var/lib/tvbian_media_player/music
install -d -m 0755 /var/www/html

# Keep one backup of the original Apache default page, outside the web root.
if [[ -f /var/www/html/index.html && ! -e /var/backups/tvbian_media_player-original-index.html ]]; then
    install -D -m 0644 /var/www/html/index.html /var/backups/tvbian_media_player-original-index.html
fi

install -o root -g root -m 0644 tvbian_media_player.service /etc/systemd/system/tvbian_media_player.service
install -o root -g root -m 0644 tvbian_media_player.apache.conf /etc/apache2/conf-available/tvbian_media_player.conf
a2enmod proxy proxy_http env
a2enconf tvbian_media_player
apache2ctl configtest

systemctl daemon-reload
systemctl enable tvbian_media_player.service
systemctl restart tvbian_media_player.service

# Wait for the backend to actually respond before replacing the default page.
python3 - <<'PY'
import json
import time
import urllib.request
for _ in range(30):
    try:
        with urllib.request.urlopen("http://127.0.0.1:8765/api/state", timeout=1) as response:
            state = json.load(response)
            print("ALSA output:", state["audio_device"])
            break
    except (OSError, ValueError, KeyError):
        time.sleep(0.5)
else:
    raise SystemExit("ERROR: Backend not ready. Check journalctl -u tvbian_media_player.")
PY

install -o root -g root -m 0644 index.html /var/www/html/index.html
systemctl enable --now apache2
systemctl reload apache2
echo "TVBian Media Player installed. Open http://<box-ip>/"
