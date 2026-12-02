# TVBian Media Player

Headless Debian 13 media player for H96 Max H313 / TVBian. All playback
runs on the box: Apache serves the web UI, Python manages one VLC process,
and VLC sends decoded PCM to the local ALSA HDMI device. No desktop,
Bluetooth, RTP, FFmpeg CLI, pip packages, PulseAudio or PipeWire needed.

Adapted from moferreira/web_radio at bdd2b6f. The original radios.json,
music.json, playlists.json and music file format are retained. The projects
are independent. No automatic import of existing media is performed.

## Dependencies

Direct APT packages (transitive libraries are installed automatically):

| Package | Purpose |
| --- | --- |
| git | Clone and update |
| python3 | Standard-library backend and regression tests |
| apache2 | Web UI and reverse proxy |
| vlc-bin | cvlc headless player |
| vlc-plugin-base | ALSA output, decoders, playlist and oldrc control |
| alsa-utils | aplay, speaker-test and diagnostics |
| ca-certificates | HTTPS internet radio and Git |

Debian 13 with systemd, Bash, coreutils, passwd/useradd and the normal
base system is assumed. The installer uses --no-install-recommends;
the VLC package pulls in its FFmpeg codec libraries automatically.
To see the APT transaction before installing:

```sh
apt-get update
apt-get -s install --no-install-recommends git python3 apache2 vlc-bin vlc-plugin-base alsa-utils ca-certificates
```

## Install (root)

```sh
cd /root
git clone https://github.com/moferreira/tvbian_media_player.git /opt/tvbian_media_player
cd /opt/tvbian_media_player
./install.sh
```

The installer installs the packages, creates the unprivileged
tvbian-player account (audio group), runs regression tests, sets up
Apache and enables tvbian_media_player.service. It assumes a dedicated
box and uses /var/www/html/index.html (backs up the previous page).
Open http://BOX-IP/ in a browser. Playback continues when the browser
closes; Refresh obtains current state. No background browser polling.

## HDMI setup and tests

Default /etc/tvbian_media_player.conf:

```ini
PLAYER_NAME="TVBian Media Player"
ALSA_DEVICE=plughw:CARD=sunxihdmi,DEV=0
DISK_RESERVE_MB=1024
```

Set PLAYER_NAME to customize the page heading and browser title. Restart
with `systemctl restart tvbian_media_player` and refresh the browser.
Updates append missing PLAYER_NAME and DISK_RESERVE_MB settings without
replacing any existing configuration values. DISK_RESERVE_MB is a
positive integer in MiB (1024 MiB = 1 GiB); restart the service after
changing it.

The named card avoids unstable numeric indexes. plughw allows ALSA to
adapt PCM format and sample rate. VLC uses ALSA software volume (0-100%,
saved in settings.json; initial 100% before the first Play), and disables
encoded passthrough. Each radio has its own default volume, initially 50%.
Existing stations receive this field automatically on first startup.
Lower the external amplifier volume before initial tests.

```sh
aplay -l
aplay -L
systemctl stop tvbian_media_player
runuser -u tvbian-player -- speaker-test -D plughw:CARD=sunxihdmi,DEV=0 -c 2 -r 48000 -t sine -l 1
systemctl start tvbian_media_player
journalctl -u tvbian_media_player -f
```

If the card name differs, edit ALSA_DEVICE and restart the service.
The HDMI audio path and supported formats depend on the TVBian kernel
and connected sound equipment; the above test is needed on real hardware.

## Features

Internet radio management, file upload (audio or audio from video),
search and multi-selection, named editable playlists, Play, Stop, Next,
Shuffle, Repeat and software volume. Each radio row has a numeric
default-volume field (0-100%, saved immediately in radios.json).
Play applies that radio's preset and updates the top slider; pressing
Play again on the currently playing radio restores its preset without
restarting VLC. Editing a preset never changes the live audio; the top
slider changes only the current volume, not any radio preset. Playlists
continue using the current global volume. Play selects only the active
radio, named playlist or chosen music files; Stop clears selections.
The audio line below the volume slider shows VLC's reported source codec,
bitrate, sample rate, bit depth and channels when available. It is refreshed
every five seconds while playback is active and the web page is visible.
No secondary stream or external decoder is opened. If radio source bitrate
is missing, demux/input stream throughput is labeled as an estimate; it
can include container overhead and is not the decoded PCM bitrate. For
multiple audio tracks the selected track is not inferred. Missing fields
are omitted. Original files are stored,
not transcoded. A private UNIX socket controls the local VLC process.
Volume changes during playback require VLC to acknowledge the command;
if still starting, try again. No automatic playback after reboot.

## Update

```sh
cd /opt/tvbian_media_player
git pull
./deploy.sh
```

Persistent data is in /var/lib/tvbian_media_player and configuration in
/etc/tvbian_media_player.conf. Neither is overwritten on updates.
To import old data, stop the service, copy only radios.json, music.json,
playlists.json and music/ from the previous server, fix ownership to
tvbian-player:tvbian-player, then restart. Do not copy receiver or
firmware files. Back up existing data first.

Local trusted network only. No account login or TLS. API listens on
127.0.0.1:8765 and Apache proxies /api/. Do not expose port 80 to the
Internet. Upload limit 1 GiB per file. The Music Library displays usable
space on the filesystem where music is stored, after subtracting the
configured reserve (default 1024 MiB). Space is refreshed after uploads,
deletions and page refreshes. The server checks space before and during
each upload and after flushing; insufficient space aborts the upload and
removes its temporary file. This protects against filling storage through
the Media Player, but does not prevent other system services from using
disk space.

```sh
python3 -B -m unittest -v test_player.py
```

Tests do not require a physical sound device or VLC process; they mock
playback and use temporary storage. The actual HDMI output must be
verified on the box.
