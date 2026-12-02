#!/bin/bash
# Install and deploy TVBian Media Player on a headless Debian 13 box.
set -euo pipefail
trap 'printf "ERROR: Installation failed at line %s.\n" "$LINENO" >&2' ERR
if [[ $EUID -ne 0 ]]; then
    echo "ERROR: Run as root." >&2
    exit 1
fi
cd "$(dirname "$(readlink -f "$0")")"
if [[ "$PWD" != /opt/tvbian_media_player ]]; then
    echo "ERROR: Clone the repository to /opt/tvbian_media_player." >&2
    exit 1
fi
source /etc/os-release
if [[ "${ID:-}" != debian || "${VERSION_ID:-}" != 13 ]]; then
    echo "ERROR: Debian 13 is required." >&2
    exit 1
fi
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y --no-install-recommends \
    git python3 apache2 vlc-bin vlc-plugin-base alsa-utils ca-certificates

if ! getent passwd tvbian-player >/dev/null; then
    useradd --system --user-group --home-dir /var/lib/tvbian_media_player \
        --shell /usr/sbin/nologin tvbian-player
fi
usermod -aG audio tvbian-player
install -d -o tvbian-player -g tvbian-player -m 0750 /var/lib/tvbian_media_player
runuser -u tvbian-player -- /usr/bin/cvlc --version >/dev/null
echo "ALSA playback devices:"
aplay -l || echo "WARNING: No ALSA playback devices detected."
./deploy.sh
