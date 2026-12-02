# TVBian Media Player

**Latest stable version: 1.0.0**

A lightweight, headless web-controlled audio player for Linux. Turn a TV
box or a small computer into a standalone music and internet radio player
connected to a sound system via HDMI or another compatible ALSA device.
Control playback from a phone, tablet or computer on the local network.
Playback runs on the host and continues when the browser is closed.

## Features

- Internet radio stations with individual, persistent default volumes.
- Local audio files (including audio from video files), uploads, search,
  named playlists, shuffle, repeat and next track.
- Musical styles: create, rename, delete, filter and classify files without
  duplicating or moving their stored contents. Playlists can mix styles.
- Live source audio information: codec, bitrate, sample rate, bit depth
  and channels, when reported by VLC. Estimated stream bitrates are marked.
- Software volume control, configurable player name and storage protection.
- Reorder radios and named playlists together using the handles at the
  right of each row. Drag with a mouse or touch; keyboard users can focus
  a handle and press Up/Down or Home/End. The server saves the order when
  the item is dropped. New items are appended; playback is not interrupted.
- Responsive web interface, with no desktop or mobile app required.

## Architecture and compatibility

```text
Phone / PC browser → Apache → Python backend → VLC → ALSA → Sound system
```

Developed and tested on an H96 Max H313 running TVBian / Debian 13.
The application is not tied to this hardware: it uses standard Linux
services, Python's standard library and VLC 3. Other Debian and Ubuntu
systems with systemd, compatible VLC packages and a working ALSA device
should be suitable for porting, but have not been validated.

**The supplied installer currently requires Debian 13.** On other
distributions it must be adapted and tested. The ALSA device must also
be configured for the host's sound hardware.

No GUI, pip, FFmpeg executable, PulseAudio, PipeWire, Bluetooth or RTP
sender is required. VLC's codec libraries are installed through APT.

## Installation

Run as root on a dedicated Debian 13 host. If Git is not yet installed,
run `apt-get update && apt-get install -y git ca-certificates` first.

```sh
git clone https://github.com/moferreira/tvbian_media_player.git /opt/tvbian_media_player
cd /opt/tvbian_media_player
./install.sh
```

The installer installs the following direct APT dependencies (additional
libraries are resolved automatically):

| Package | Purpose |
| --- | --- |
| git | Clone and update |
| python3 | Backend and tests |
| apache2 | Web server and API reverse proxy |
| vlc-bin | Headless VLC |
| vlc-plugin-base | Decoders, ALSA and local control |
| alsa-utils | Audio diagnostics |
| ca-certificates | HTTPS certificates |

The installer runs regression tests, creates a dedicated unprivileged
`tvbian-player` account with audio access, and enables the systemd service.
It uses Apache's default document root and backs up the previous index page.
Avoid installing over an existing web application without adapting the
Apache configuration.

Open `http://<host-ip>/` in your browser. On Android you can add this
address to your home screen.

## Configuration

Edit `/etc/tvbian_media_player.conf`:

```ini
PLAYER_NAME="TVBian Media Player"
ALSA_DEVICE=plughw:CARD=sunxihdmi,DEV=0
DISK_RESERVE_MB=1024
PAGE_BACKGROUND_COLOR="#000000"
PLAYER_BACKGROUND_COLOR="#e3f2fd"
```

- **PLAYER_NAME:** page heading and browser title.
- **ALSA_DEVICE:** local audio output. Use `aplay -l` and `aplay -L`
  to identify the appropriate device. The default is the TVBian HDMI
  card; other hardware generally needs a different device name.
- **DISK_RESERVE_MB:** positive integer in MiB to leave free on the
  media filesystem (1024 MiB = 1 GiB). Uploads are rejected or aborted
  when this reserve would be exceeded. The library displays usable
  storage after subtracting the reserve.
- **PAGE_BACKGROUND_COLOR:** outer page background, black by default.
- **PLAYER_BACKGROUND_COLOR:** main player panel, light blue by default.
  Both colors use quoted six-digit hexadecimal values (`#RRGGBB`).
  Invalid colors fall back to their defaults. Choose a light panel color
  to retain contrast with the existing dark text.

Apply changes:

```sh
systemctl restart tvbian_media_player
```

Lower the external amplifier volume before initial playback. The Yamaha
−25 dB text in the current interface is a reference label, not a measured
or controlled amplifier setting. VLC uses software volume and decoded PCM,
not encoded passthrough. Each radio starts with its saved volume
(default 50%); the main slider adjusts current playback independently.
No automatic playback after reboot.

## Music Library styles

Select All Music, Unclassified or a named musical style. Add Style
creates and selects an empty style; Rename Style changes only its name.
Uploads go to the selected style (All Music uploads are Unclassified).
Select existing files and use Move selected to style to classify them
in bulk. Each file belongs to one style or is Unclassified. Changing
the style filter clears the file selection; search and Select visible
operate within the selected style. Play All plays the entire current
style, ignoring filename search (All Music plays the whole library).
Deleting a style leaves its files Unclassified, without removing files,
playlist entries or interrupting playback. Playlists remain independent.

## Operation and maintenance

The original uploaded files are stored without transcoding. The maximum
upload size is 1 GiB per file. Upload protection does not limit unrelated
system services that may also consume disk space.

```sh
# Service status and logs
systemctl status tvbian_media_player
journalctl -u tvbian_media_player -f

# Identify sound devices and test the TVBian HDMI output
aplay -l
aplay -L
systemctl stop tvbian_media_player
runuser -u tvbian-player -- speaker-test -D plughw:CARD=sunxihdmi,DEV=0 -c 2 -r 48000 -t sine -l 1
systemctl start tvbian_media_player
```

Adjust the test device to match your configured ALSA_DEVICE. To update:

```sh
cd /opt/tvbian_media_player
git pull
./deploy.sh
```

Persistent data is stored in `/var/lib/tvbian_media_player/`:
`radios.json`, `music.json`, `playlists.json`, `settings.json`,
`media_order.json`, `styles.json` and the `music/` directory. Back up these files and the configuration before
maintenance. Updates preserve them. Data from the earlier
[web_radio](https://github.com/moferreira/web_radio) project can be
imported by stopping the service, copying the radios, music and playlists
JSON files and music directory, setting ownership to
`tvbian-player:tvbian-player`, and restarting. Do not copy receiver or
firmware data.

## Troubleshooting: HDMI audio lost after switching off the receiver

On an H96 Max H313 running TVBian (kernel `6.18.66-tvb-sunxi64`), a
Yamaha RX-V385 receiver could lose audio after a power cycle even though
VLC was still receiving the stream. Restarting the player did not help,
and a direct ALSA speaker test ran without producing sound. The HDMI
connector reported `connected` but its EDID was empty (0 bytes), and the
kernel logged `HDMI: Unknown ELD version 0`. Reconnecting the HDMI cable
restored the 256-byte EDID and audio.

A local EDID override resolved this issue on the tested hardware. This
is an **optional, hardware-specific workaround**, not a requirement for
normal installation. Run the following commands as root.

1. With the receiver connected, powered on and working, save its EDID:

   ```sh
   cat /sys/class/drm/card0-HDMI-A-1/edid > /root/yamaha.edid
   wc -c /root/yamaha.edid
   ```

   The tested Yamaha returned 256 bytes. Do not use an empty or invalid
   EDID. Check the actual connector under `/sys/class/drm/` if the device
   numbering differs.

2. Check that the kernel exposes the matching debugfs override, then
   apply the saved EDID temporarily:

   ```sh
   ls -l /sys/kernel/debug/dri/0/HDMI-A-1/edid_override
   cat /root/yamaha.edid > /sys/kernel/debug/dri/0/HDMI-A-1/edid_override
   ```

   Switch the receiver off and on again and verify audio playback.
   This override is volatile and is lost on reboot.

3. If the test succeeds, make it persistent across service starts using
   a local systemd drop-in:

   ```sh
   systemctl edit tvbian_media_player
   ```

   Add the following above the discard marker in the editor:

   ```ini
   [Service]
   ExecStartPre=+/bin/sh -c 'cat /root/yamaha.edid > /sys/kernel/debug/dri/0/HDMI-A-1/edid_override'
   ```

   The `+` prefix runs only the pre-start command with root privileges;
   the media player still runs as the unprivileged `tvbian-player` user.
   The drop-in is preserved by `deploy.sh`. Keep the saved EDID on the
   local host; it is specific to the connected HDMI equipment.

   ```sh
   systemctl daemon-reload
   systemctl restart tvbian_media_player
   systemctl status tvbian_media_player
   ```

   Verify audio after a receiver power cycle and again after rebooting
   the TV box. If the EDID file or debugfs path is unavailable during
   startup, the pre-start command will fail and the player will not
   start. Check the journal and adjust or remove the local drop-in.

To undo this workaround, remove only the added `ExecStartPre` setting
from the local drop-in (or delete that drop-in if it contains nothing
else), reload systemd and reboot to clear the volatile EDID override.
If the receiver or HDMI setup changes, capture a fresh EDID.

**Warning:** do not unbind/rebind the `sun8i-dw-hdmi` platform driver as
a recovery method on the tested TVBian kernel. Unbinding caused a kernel
hang that required removing power from the TV box.

## Security and tests

For a trusted local network only: no user authentication or HTTPS is
configured. Do not expose the HTTP port to the Internet. The backend
binds to loopback (127.0.0.1:8765), with Apache forwarding its API.

```sh
python3 -B -m unittest -v test_player.py
```

The regression suite uses temporary data and mocked playback, and runs
during deployment. Real audio output must be tested on the target host.
See [CHANGELOG.md](CHANGELOG.md) for version history.

Originally adapted from [web_radio](https://github.com/moferreira/web_radio)
at commit `bdd2b6f`; the two projects are independent.
