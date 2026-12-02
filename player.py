#!/usr/bin/env python3
"""Headless HDMI media player. No third-party Python modules."""
import hmac
import json
import os
from pathlib import Path
import secrets
import signal
import subprocess
import random
import re
import shutil
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, unquote
import uuid

STATE_DIR = Path(os.environ.get("STATE_DIR", "/var/lib/tvbian_media_player")).resolve()
STATIONS_FILE = STATE_DIR / "radios.json"
MUSIC_DIR = STATE_DIR / "music"
MUSIC_FILE = STATE_DIR / "music.json"
STYLES_FILE = STATE_DIR / "styles.json"
PLAYLISTS_FILE = STATE_DIR / "playlists.json"
MEDIA_ORDER_FILE = STATE_DIR / "media_order.json"
PLAYLIST_FILE = STATE_DIR / "current.m3u8"
RC_SOCKET = STATE_DIR / "vlc.sock"
MAX_UPLOAD = 1024 ** 3
MIB = 1024 ** 2


def parse_disk_reserve(value):
    try:
        mib = int(value)
    except (TypeError, ValueError):
        raise ValueError("DISK_RESERVE_MB must be a positive integer (MiB).") from None
    if mib < 1:
        raise ValueError("DISK_RESERVE_MB must be a positive integer (MiB).")
    return mib * MIB


DISK_RESERVE = parse_disk_reserve(os.environ.get("DISK_RESERVE_MB", "1024"))
MEDIA_EXTENSIONS = frozenset(".mp3 .flac .aac .m4a .wav .ogg .oga .opus .wma .aiff .aif .alac .mp2 .ac3 .m4b .mp4 .m4v .mkv .webm .avi .mov .mpeg .mpg .ts .m2ts .wmv .3gp .flv .ogv".split())
API_PORT = 8765
VLC = "/usr/bin/cvlc"
ALSA_DEVICE = os.environ.get("ALSA_DEVICE", "plughw:CARD=sunxihdmi,DEV=0")
PLAYER_NAME = os.environ.get("PLAYER_NAME", "").strip() or "TVBian Media Player"


def configured_color(name, default):
    value = os.environ.get(name, default).strip()
    if re.fullmatch(r"#[0-9a-fA-F]{6}", value):
        return value
    print(f"Invalid {name}; using {default}. Expected #RRGGBB.", flush=True)
    return default


PAGE_BACKGROUND_COLOR = configured_color("PAGE_BACKGROUND_COLOR", "#000000")
PLAYER_BACKGROUND_COLOR = configured_color("PLAYER_BACKGROUND_COLOR", "#e3f2fd")
SETTINGS_FILE = STATE_DIR / "settings.json"
DEFAULT_RADIO_VOLUME = 50
TOKEN = secrets.token_urlsafe(32)


def parse_audio_info(reply):
    """Read source fields from VLC 3 oldrc info, not decoded PCM bitrate."""
    categories = []
    fields = None
    for line in reply.splitlines():
        if line.startswith("+----["):
            fields = {}
            categories.append(fields)
        elif fields is not None and line.startswith("| ") and ": " in line:
            key, value = line[2:].split(": ", 1)
            fields[key.strip()] = value.strip()
    audio = [fields for fields in categories if fields.get("Type") == "Audio"]
    if len(audio) != 1:
        return {"multiple_audio": True} if len(audio) > 1 else {}
    fields = audio[0]
    result = {}
    if fields.get("Codec"):
        result["codec"] = fields["Codec"]
    for field, key, pattern in (
            ("Bitrate", "bitrate_kbps", r"(\d+)\s*kb/s"),
            ("Sample rate", "sample_rate_hz", r"(\d+)\s*Hz"),
            ("Bits per sample", "bits_per_sample", r"(\d+)")):
        match = re.fullmatch(pattern, fields.get(field, ""))
        if match and int(match.group(1)) > 0:
            result[key] = int(match.group(1))
    if "bitrate_kbps" in result:
        result["bitrate_kind"] = "source"
    if fields.get("Channels"):
        result["channels"] = fields["Channels"]
    return result


def parse_stream_bitrate(reply):
    """A stream throughput estimate, not necessarily the audio ES bitrate."""
    for name in ("demux", "input"):
        match = re.search(r"^\|\s*" + name + r" bitrate\s*:\s*(\d+)\s*kb/s",
                          reply, re.MULTILINE)
        if match and int(match.group(1)) > 0:
            return {"bitrate_kbps": int(match.group(1)), "bitrate_kind": name}
    return {}


def validate_station(name, url):
    if not isinstance(name, str) or not isinstance(url, str):
        raise ValueError("Name and URL must be strings.")
    name, url = name.strip(), url.strip()
    if not name or len(name) > 120:
        raise ValueError("Enter a radio name (1-120 characters).")
    if len(url) > 2048 or any(ord(c) <= 32 or ord(c) == 127 for c in url):
        raise ValueError("Enter a valid stream URL.")
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
        raise ValueError("Use an HTTP or HTTPS stream URL without embedded credentials.")
    # Accessing port also rejects malformed port numbers.
    if parts.port is not None and not 1 <= parts.port <= 65535:
        raise ValueError("Invalid URL port.")
    return name, url


def validate_music_name(name):
    if (not isinstance(name, str) or not name.strip() or len(name.encode("utf-8")) > 240
            or name in (".", "..") or "/" in name or "\\" in name
            or any(ord(c) < 32 or ord(c) == 127 for c in name)):
        raise ValueError("Invalid media filename.")
    suffix = Path(name).suffix.lower()
    if suffix not in MEDIA_EXTENSIONS:
        raise ValueError("Unsupported media filename extension.")
    return name, suffix


def atomic_json(path, data):
    temp = path.with_suffix(".tmp")
    try:
        with temp.open("w", encoding="utf-8") as file:
            json.dump(data, file, ensure_ascii=False, indent=2)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


class Radio:
    def __init__(self):
        self.stations = []
        self.process = None
        self.playback_id = None
        self.audio_cache = None
        self.audio_cache_at = 0.0
        self.current = None
        self.current_playlist = None
        self.queue = []
        self.repeat = False
        self.shuffle = False
        self.lock = threading.RLock()
        self.upload_lock = threading.Lock()
        self.volume = 100
        if SETTINGS_FILE.exists():
            settings = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
            self.volume = self.validate_volume(settings["volume"])
        MUSIC_DIR.mkdir(mode=0o700, exist_ok=True)
        for temp in MUSIC_DIR.glob(".upload-*.tmp"):
            temp.unlink(missing_ok=True)
        self.styles = []
        if STYLES_FILE.exists():
            records = json.loads(STYLES_FILE.read_text(encoding="utf-8"))
            if not isinstance(records, list):
                raise ValueError("Invalid styles.json")
            seen_ids, seen_names = set(), set()
            for item in records:
                if not isinstance(item, dict):
                    raise ValueError("Invalid musical style")
                ident, name = item["id"], self.style_name(item["name"])
                if (not isinstance(ident, str) or not re.fullmatch(r"[0-9a-f]{32}", ident)
                        or ident in seen_ids or name.casefold() in seen_names):
                    raise ValueError("Invalid or duplicate musical style")
                seen_ids.add(ident)
                seen_names.add(name.casefold())
                self.styles.append({"id": ident, "name": name})
        valid_styles = {style["id"] for style in self.styles}
        self.music = []
        if MUSIC_FILE.exists():
            records = json.loads(MUSIC_FILE.read_text(encoding="utf-8"))
            if not isinstance(records, list):
                raise ValueError("Invalid music.json")
            seen = set()
            for item in records:
                if not isinstance(item, dict):
                    raise ValueError("Invalid media record")
                name, suffix = validate_music_name(item["name"])
                ident = item["id"]
                if (not isinstance(ident, str) or len(ident) != 32
                        or any(c not in "0123456789abcdef" for c in ident)
                        or ident in seen or item["file"] != ident + suffix):
                    raise ValueError("Invalid media ID or stored filename")
                seen.add(ident)
                path = MUSIC_DIR / item["file"]
                if path.is_file() and not path.is_symlink():
                    # Old catalogs lack style_id. Deleted/unknown style
                    # references also become unclassified on reload.
                    style_id = item.get("style_id")
                    self.music.append({**item, "style_id": style_id
                                       if isinstance(style_id, str) and style_id in valid_styles
                                       else None})
                else:
                    print(f"Missing media: {name}", flush=True)
        if STATIONS_FILE.exists():
            self.stations = json.loads(STATIONS_FILE.read_text(encoding="utf-8"))
            if not isinstance(self.stations, list):
                raise ValueError("Invalid radios.json")
            seen = set()
            migrated = False
            for item in self.stations:
                if not isinstance(item, dict):
                    raise ValueError("Invalid station")
                validate_station(item["name"], item["url"])
                if not isinstance(item["id"], str) or item["id"] in seen:
                    raise ValueError("Invalid or duplicate station ID")
                seen.add(item["id"])
                if "default_volume" not in item:
                    item["default_volume"] = DEFAULT_RADIO_VOLUME
                    migrated = True
                self.validate_volume(item["default_volume"])
            if migrated:
                self.save(self.stations)
        else:
            self.save([{"id": uuid.uuid4().hex, "name": "Radio Comercial",
                        "url": "https://stream-icy.bauermedia.pt/comercial.aac",
                        "default_volume": DEFAULT_RADIO_VOLUME}])

        self.playlists = []
        if PLAYLISTS_FILE.exists():
            records = json.loads(PLAYLISTS_FILE.read_text(encoding="utf-8"))
            if not isinstance(records, list):
                raise ValueError("Invalid playlists.json")
            seen_ids, seen_names = set(), set()
            valid_tracks = {item["id"] for item in self.music}
            for item in records:
                if not isinstance(item, dict):
                    raise ValueError("Invalid playlist")
                ident, name, ids = item["id"], item["name"], item["ids"]
                name = self.playlist_name(name)
                if (not isinstance(ident, str) or len(ident) != 32
                        or any(c not in "0123456789abcdef" for c in ident)
                        or ident in seen_ids or name.casefold() in seen_names
                        or not isinstance(ids, list)
                        or not all(isinstance(i, str) for i in ids)
                        or len(set(ids)) != len(ids)):
                    raise ValueError("Invalid or duplicate playlist")
                seen_ids.add(ident)
                seen_names.add(name.casefold())
                kept = [i for i in ids if i in valid_tracks]
                if len(kept) != len(ids):
                    print(f"Playlist {name}: unavailable media references omitted", flush=True)
                self.playlists.append({"id": ident, "name": name, "ids": kept})

        # A separate list of typed keys allows radios and playlists to
        # be interleaved without changing the existing catalog formats.
        self.media_order = []
        if MEDIA_ORDER_FILE.exists():
            try:
                order = json.loads(MEDIA_ORDER_FILE.read_text(encoding="utf-8"))
                if not isinstance(order, list):
                    raise ValueError("Expected a list")
                self.media_order = order
            except (ValueError, UnicodeError):
                print("Invalid media_order.json; restoring catalog order.", flush=True)
        self.sync_media_order()

    def ordered_media_keys(self):
        keys = (["radio:" + item["id"] for item in self.stations] +
                ["playlist:" + item["id"] for item in self.playlists])
        valid = set(keys)
        ordered = []
        seen = set()
        for key in self.media_order + keys:
            if isinstance(key, str) and key in valid and key not in seen:
                ordered.append(key)
                seen.add(key)
        return ordered

    def sync_media_order(self):
        order = self.ordered_media_keys()
        if order != self.media_order or not MEDIA_ORDER_FILE.exists():
            atomic_json(MEDIA_ORDER_FILE, order)
            self.media_order = order

    def reorder_media(self, order, original):
        current = self.ordered_media_keys()
        if original != current:
            raise ValueError("Media order changed. Refresh and retry.")
        if (not isinstance(order, list)
                or not all(isinstance(key, str) for key in order)
                or len(order) != len(current) or set(order) != set(current)):
            raise ValueError("Invalid media order. Refresh and retry.")
        if order != current:
            atomic_json(MEDIA_ORDER_FILE, order)
            self.media_order = list(order)

    @staticmethod
    def playlist_name(name):
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 120:
            raise ValueError("Enter a playlist name (1-120 characters).")
        name = name.strip()
        if any(ord(c) < 32 or ord(c) == 127 for c in name):
            raise ValueError("Invalid playlist name.")
        return name

    def playlist_ids(self, ids, allow_empty=False):
        if (not isinstance(ids, list) or (not ids and not allow_empty)
                or not all(isinstance(i, str) for i in ids)
                or len(set(ids)) != len(ids)):
            raise ValueError("Select distinct music files.")
        valid = {item["id"] for item in self.music}
        if any(i not in valid for i in ids):
            raise ValueError("A music file no longer exists. Refresh and retry.")
        return list(ids)

    def find_playlist(self, ident):
        for item in self.playlists:
            if item["id"] == ident:
                return item
        raise ValueError("Select an existing playlist.")

    def save_playlists(self, records):
        atomic_json(PLAYLISTS_FILE, records)
        self.playlists = records
        if hasattr(self, "media_order"):
            self.sync_media_order()

    def check_playlist_name(self, name, ident=None):
        name = self.playlist_name(name)
        if any(p["id"] != ident and p["name"].casefold() == name.casefold()
               for p in self.playlists):
            raise ValueError("A playlist with that name already exists.")
        return name

    def create_playlist(self, name, ids):
        name = self.check_playlist_name(name)
        ids = self.playlist_ids(ids)
        self.save_playlists(self.playlists + [
            {"id": uuid.uuid4().hex, "name": name, "ids": ids}
        ])

    def edit_playlist(self, ident, name, ids, original):
        item = self.find_playlist(ident)
        # Prevent a stale browser from overwriting a more recent edit.
        if original != item:
            raise ValueError("Playlist changed. Refresh and open it again.")
        name = self.check_playlist_name(name, ident)
        ids = self.playlist_ids(ids, allow_empty=True)
        self.save_playlists([
            {"id": ident, "name": name, "ids": ids} if p["id"] == ident else p
            for p in self.playlists
        ])

    def append_playlist(self, ident, ids):
        item = self.find_playlist(ident)
        ids = self.playlist_ids(ids)
        merged = list(dict.fromkeys(item["ids"] + ids))
        self.save_playlists([
            {**p, "ids": merged} if p["id"] == ident else p
            for p in self.playlists
        ])

    def delete_playlist(self, ident):
        self.find_playlist(ident)
        self.save_playlists([p for p in self.playlists if p["id"] != ident])
        if self.current_playlist == ident:
            self.stop()

    def play_playlist(self, ident, shuffle=False, repeat=False):
        item = self.find_playlist(ident)
        self.play_music(item["ids"], shuffle, repeat)
        self.current_playlist = ident

    def save(self, stations):
        atomic_json(STATIONS_FILE, stations)
        self.stations = stations
        if hasattr(self, "media_order"):
            self.sync_media_order()

    @staticmethod
    def style_name(name):
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 120:
            raise ValueError("Enter a style name (1-120 characters).")
        name = name.strip()
        if any(ord(c) < 32 or ord(c) == 127 for c in name):
            raise ValueError("Invalid style name.")
        if name.casefold() in ("all music", "unclassified"):
            raise ValueError("That name is reserved.")
        return name

    def find_style(self, ident):
        for style in self.styles:
            if style["id"] == ident:
                return style
        raise ValueError("Musical style no longer exists. Refresh and retry.")

    def validate_style_id(self, ident):
        if ident is not None:
            self.find_style(ident)
        return ident

    def check_style_name(self, name, ident=None):
        name = self.style_name(name)
        if any(style["id"] != ident and style["name"].casefold() == name.casefold()
               for style in self.styles):
            raise ValueError("A style with that name already exists.")
        return name

    def save_styles(self, records):
        atomic_json(STYLES_FILE, records)
        self.styles = records

    def create_style(self, name):
        name = self.check_style_name(name)
        self.save_styles(self.styles + [{"id": uuid.uuid4().hex, "name": name}])

    def rename_style(self, ident, name):
        self.find_style(ident)
        name = self.check_style_name(name, ident)
        self.save_styles([{**style, "name": name} if style["id"] == ident
                          else style for style in self.styles])

    def delete_style(self, ident):
        self.find_style(ident)
        # Commit category removal first. On restart unknown style IDs
        # are treated as unclassified, even if metadata cleanup failed.
        self.save_styles([style for style in self.styles if style["id"] != ident])
        updated = [{**track, "style_id": None} if track.get("style_id") == ident
                   else track for track in self.music]
        if updated != self.music:
            self.music = updated
            try:
                self.save_music(updated)
            except OSError as exc:
                print(f"Style metadata cleanup deferred: {exc}", flush=True)

    def move_music(self, ids, style_id):
        self.validate_style_id(style_id)
        if (not isinstance(ids, list) or not ids
                or not all(isinstance(ident, str) for ident in ids)
                or len(set(ids)) != len(ids)):
            raise ValueError("Select distinct music files.")
        selected_ids = set(ids)
        if not selected_ids.issubset({track["id"] for track in self.music}):
            raise ValueError("A music file no longer exists. Refresh and retry.")
        self.save_music([{**track, "style_id": style_id} if track["id"] in selected_ids
                         else track for track in self.music])

    def save_music(self, records):
        atomic_json(MUSIC_FILE, records)
        self.music = records

    def find_music(self, ident):
        for item in self.music:
            if item["id"] == ident:
                return item
        raise ValueError("Select an existing music file.")

    @staticmethod
    def storage_info():
        # Check the filesystem containing the actual music library, not
        # the root device. disk_usage.free excludes reserved FS blocks.
        free = shutil.disk_usage(MUSIC_DIR).free
        return {"free_bytes": free, "reserve_bytes": DISK_RESERVE,
                "available_bytes": max(0, free - DISK_RESERVE)}

    @staticmethod
    def require_upload_space(remaining):
        if shutil.disk_usage(MUSIC_DIR).free < remaining + DISK_RESERVE:
            raise ValueError(f"Not enough disk space ({DISK_RESERVE // MIB} MiB reserve).")

    def upload(self, name, length, source, style_id=None):
        name, suffix = validate_music_name(name)
        with self.lock:
            self.validate_style_id(style_id)
        if not 0 < length <= MAX_UPLOAD:
            raise ValueError("File must be between 1 byte and 1 GiB.")
        if not self.upload_lock.acquire(blocking=False):
            raise ValueError("Another upload is in progress. Try again.")
        ident = uuid.uuid4().hex
        stored = ident + suffix
        temp = MUSIC_DIR / (".upload-" + ident + ".tmp")
        target = MUSIC_DIR / stored
        try:
            self.require_upload_space(length)
            with temp.open("xb") as file:
                remaining = length
                while remaining:
                    chunk = source.read(min(remaining, 1024 * 1024))
                    if not chunk:
                        raise ValueError("Incomplete upload.")
                    # Recheck after each read: another service may have
                    # used storage since the upload began.
                    self.require_upload_space(remaining)
                    file.write(chunk)
                    remaining -= len(chunk)
                file.flush()
                os.fsync(file.fileno())
            with self.lock:
                # Detect allocation overhead or reduced free space after
                # flushing; the existing finally block removes partial data.
                self.require_upload_space(0)
                # A style may have been deleted from another browser
                # while the file was being transferred.
                self.validate_style_id(style_id)
                os.replace(temp, target)
                try:
                    self.save_music(self.music + [{"id": ident, "name": name,
                                                   "file": stored, "size": length,
                                                   "style_id": style_id}])
                except Exception:
                    target.unlink(missing_ok=True)
                    raise
                return self.state()
        finally:
            try:
                temp.unlink(missing_ok=True)
            finally:
                self.upload_lock.release()

    def find(self, station_id):
        for station in self.stations:
            if station["id"] == station_id:
                return station
        raise ValueError("Select an existing radio.")

    def reap(self):
        if self.process is not None and self.process.poll() is not None:
            print(f"VLC exited: {self.process.returncode}", flush=True)
            self.process = None
            self.playback_id = None
            self.audio_cache = None
            self.current = None
            self.current_playlist = None
            self.queue = []
            self.repeat = self.shuffle = False
            RC_SOCKET.unlink(missing_ok=True)
            PLAYLIST_FILE.unlink(missing_ok=True)

    def stop(self):
        if self.process is not None:
            if self.process.poll() is None:
                self.process.terminate()
                try:
                    self.process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait()
            self.process = None
        self.playback_id = None
        self.audio_cache = None
        self.current = None
        self.current_playlist = None
        self.queue = []
        self.repeat = self.shuffle = False
        RC_SOCKET.unlink(missing_ok=True)
        PLAYLIST_FILE.unlink(missing_ok=True)

    @staticmethod
    def validate_volume(value):
        if type(value) is not int or not 0 <= value <= 100:
            raise ValueError("Volume must be an integer from 0 to 100.")
        return value

    def vlc_args(self):
        # VLC 3 ALSA output uses cubic software gain, independent of a
        # hardware mixer. Never select an analog or desktop audio fallback.
        # The private RC socket is used only for explicit commands.
        gain = (self.volume / 100) ** 3
        return [VLC, "--no-video", "--no-one-instance", "--play-and-exit",
                "--aout=alsa", "--alsa-audio-device=" + ALSA_DEVICE,
                "--alsa-gain=" + format(gain, ".9f"), "--no-volume-save",
                "--no-spdif", "--stats", "--extraintf=oldrc", "--rc-fake-tty",
                f"--rc-unix={RC_SOCKET}"]

    def play(self, station_id):
        station = self.find(station_id)
        self.reap()
        initial = station["default_volume"]
        if self.current == station_id and self.process is not None:
            # Explicit Play restores the preset without interrupting the radio.
            if self.volume != initial:
                self.set_volume(initial)
            return
        self.stop()
        # Apply the preset before opening ALSA so playback starts at the
        # requested volume, rather than briefly at the previous level.
        self.set_volume(initial)
        self.process = subprocess.Popen(
            self.vlc_args() + [station["url"]],
            stdin=subprocess.DEVNULL, cwd=STATE_DIR,
        )
        self.playback_id = uuid.uuid4().hex
        self.current = station_id
        print(f"VLC started for station {station_id}, pid={self.process.pid}", flush=True)

    def play_music(self, ids, shuffle=False, repeat=False):
        if not isinstance(ids, list) or not ids or not all(isinstance(i, str) for i in ids):
            raise ValueError("Select music files.")
        if len(set(ids)) != len(ids):
            raise ValueError("Duplicate playlist entries.")
        if not isinstance(shuffle, bool) or not isinstance(repeat, bool):
            raise ValueError("Invalid playlist options.")
        tracks = [self.find_music(ident) for ident in ids]
        for item in tracks:
            path = MUSIC_DIR / item["file"]
            if not path.is_file() or path.is_symlink():
                raise ValueError("A music file is missing.")
        if shuffle:
            random.shuffle(tracks)
        self.stop()
        # Keep one VLC process for the whole local playlist.
        # Only server-generated absolute file URIs are written to the M3U.
        PLAYLIST_FILE.write_text(
            "#EXTM3U\n" + "".join((MUSIC_DIR / item["file"]).as_uri() + "\n"
                                  for item in tracks), encoding="utf-8")
        try:
            self.process = subprocess.Popen(
                self.vlc_args() + ["--no-random", "--no-repeat",
                 "--loop" if repeat else "--no-loop", str(PLAYLIST_FILE)],
                stdin=subprocess.DEVNULL, cwd=STATE_DIR,
            )
        except OSError:
            PLAYLIST_FILE.unlink(missing_ok=True)
            raise
        self.playback_id = uuid.uuid4().hex
        self.queue = [item["id"] for item in tracks]
        self.shuffle, self.repeat = shuffle, repeat
        print(f"VLC playlist started: {len(tracks)} tracks, pid={self.process.pid}", flush=True)

    def rc_command(self, command):
        # Only internal fixed commands and validated integer arguments.
        keyword = command.split(" ", 1)[0].encode("ascii")
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
                conn.settimeout(2)
                conn.connect(str(RC_SOCKET))
                conn.sendall(command.encode("ascii") + b"\n")
                reply = b""
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline and len(reply) < 8192:
                    conn.settimeout(max(0.01, deadline - time.monotonic()))
                    chunk = conn.recv(1024)
                    if not chunk:
                        break
                    reply += chunk
                    if keyword + b": returned 0 " in reply:
                        return True
                    if keyword + b": returned" in reply or b"Unknown command" in reply:
                        break
        except OSError as exc:
            raise ValueError("VLC control not ready or no longer running. Refresh and retry.") from exc
        return False

    def rc_query(self, command, marker):
        # Read-only queries, limited in time and size. Failures must not
        # interfere with playback or the existing volume/Next controls.
        deadline = time.monotonic() + 0.6
        reply = b""
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
                conn.settimeout(0.6)
                conn.connect(str(RC_SOCKET))
                conn.sendall(command.encode("ascii") + b"\n")
                while len(reply) < 32768:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    conn.settimeout(remaining)
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    reply += chunk
                    if marker in reply:
                        return reply.decode("utf-8", errors="replace")
                    if b"no input\r\n" in reply or b"Unknown command" in reply:
                        break
        except OSError:
            pass
        return ""

    def audio_info(self):
        self.reap()
        if self.process is None:
            return {"playback_id": None, "audio": {}}
        # Share a short-lived result between browsers, avoiding repeated
        # requests to VLC. No background metadata task is started.
        if self.audio_cache is not None and time.monotonic() - self.audio_cache_at < 4:
            return {"playback_id": self.playback_id, "audio": self.audio_cache}
        audio = parse_audio_info(self.rc_query("info", b"end of stream info ]"))
        # Radio demux/input throughput can be useful when the source has
        # no bitrate metadata. For local files it is not a reliable estimate.
        if audio.get("codec") and "bitrate_kbps" not in audio and self.current:
            audio.update(parse_stream_bitrate(
                self.rc_query("stats", b"end of statistical info ]")))
        self.audio_cache = audio
        self.audio_cache_at = time.monotonic()
        self.reap()
        return {"playback_id": self.playback_id,
                "audio": audio if self.process is not None else {}}

    def next_track(self):
        self.reap()
        if not self.queue or self.process is None:
            raise ValueError("No music playlist is running.")
        self.audio_cache = None
        if self.rc_command("next"):
            return
        self.reap()
        if self.process is not None:
            raise ValueError("VLC did not confirm the Next command.")

    def set_volume(self, value):
        value = self.validate_volume(value)
        self.reap()
        if self.process is not None:
            if not self.rc_command(f"volume {round(value * 256 / 100)}"):
                raise ValueError("VLC did not confirm volume. Try again.")
        atomic_json(SETTINGS_FILE, {"volume": value})
        self.volume = value

    def set_radio_volume(self, station_id, value):
        value = self.validate_volume(value)
        self.find(station_id)
        # Editing the preset does not change current audio or global volume.
        self.save([{**item, "default_volume": value}
                   if item["id"] == station_id else item for item in self.stations])

    def delete_music(self, ids):
        if not isinstance(ids, list) or not ids or not all(isinstance(i, str) for i in ids):
            raise ValueError("Select music files.")
        ids = set(ids)
        tracks = [self.find_music(ident) for ident in ids]
        if ids.intersection(self.queue):
            self.stop()
        # Remove playlist references before removing catalog entries or files.
        updated = [{**p, "ids": [i for i in p["ids"] if i not in ids]}
                   for p in self.playlists]
        if updated != self.playlists:
            self.save_playlists(updated)
        self.save_music([item for item in self.music if item["id"] not in ids])
        for item in tracks:
            (MUSIC_DIR / item["file"]).unlink(missing_ok=True)

    def state(self):
        self.reap()
        return {"stations": self.stations, "playing": self.current,
                "audio_device": ALSA_DEVICE, "volume": self.volume,
                "player_name": PLAYER_NAME,
                "page_background_color": PAGE_BACKGROUND_COLOR,
                "player_background_color": PLAYER_BACKGROUND_COLOR,
                "playback_id": self.playback_id,
                "playlists": self.playlists, "playing_playlist": self.current_playlist,
                "media_order": self.ordered_media_keys(),
                "styles": self.styles,
                "music": [{k: item[k] for k in ("id", "name", "size", "style_id")}
                          for item in self.music],
                "queue": self.queue, "repeat": self.repeat, "shuffle": self.shuffle,
                "max_upload": MAX_UPLOAD,
                "storage": self.storage_info(),
                "token": TOKEN}

    def action(self, data):
        action = data.get("action")
        station_id = data.get("id")
        if action in ("add", "edit"):
            name, url = validate_station(data.get("name"), data.get("url"))
            if action == "add":
                self.save(self.stations + [{"id": uuid.uuid4().hex, "name": name, "url": url,
                                            "default_volume": DEFAULT_RADIO_VOLUME}])
            else:
                self.find(station_id)
                self.save([{**item, "name": name, "url": url}
                           if item["id"] == station_id else item for item in self.stations])
                # An edited active station must be explicitly played again.
                if self.current == station_id:
                    self.stop()
        elif action == "delete":
            self.find(station_id)
            self.save([item for item in self.stations if item["id"] != station_id])
            if self.current == station_id:
                self.stop()
        elif action == "play":
            self.play(station_id)
        elif action == "create_playlist":
            self.create_playlist(data.get("name"), data.get("ids"))
        elif action == "edit_playlist":
            self.edit_playlist(station_id, data.get("name"), data.get("ids"), data.get("original"))
        elif action == "append_playlist":
            self.append_playlist(station_id, data.get("ids"))
        elif action == "delete_playlist":
            self.delete_playlist(station_id)
        elif action == "play_playlist":
            self.play_playlist(station_id, data.get("shuffle", False), data.get("repeat", False))
        elif action == "play_music":
            self.play_music(data.get("ids"), data.get("shuffle", False), data.get("repeat", False))
        elif action == "create_style":
            self.create_style(data.get("name"))
        elif action == "rename_style":
            self.rename_style(station_id, data.get("name"))
        elif action == "delete_style":
            self.delete_style(station_id)
        elif action == "move_music":
            if "style_id" not in data:
                raise ValueError("Select a destination style.")
            self.move_music(data.get("ids"), data["style_id"])
        elif action == "delete_music":
            self.delete_music(data.get("ids"))
        elif action == "next":
            self.next_track()
        elif action == "stop":
            self.stop()
        elif action == "volume":
            self.set_volume(data.get("value"))
        elif action == "radio_volume":
            self.set_radio_volume(station_id, data.get("value"))
        elif action == "reorder_media":
            self.reorder_media(data.get("order"), data.get("original"))
        else:
            raise ValueError("Unknown action.")
        return self.state()


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(8)
        super().setup()

    def reply(self, status, data):
        payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        if self.path == "/api/audio-info":
            with self.server.radio.lock:
                result = self.server.radio.audio_info()
            return self.reply(200, result)
        if self.path != "/api/state":
            return self.reply(404, {"error": "Not found."})
        with self.server.radio.lock:
            result = self.server.radio.state()
        self.reply(200, result)

    def do_POST(self):
        if self.path not in ("/api/action", "/api/upload"):
            return self.reply(404, {"error": "Not found."})
        token = self.headers.get("X-Radio-Token", "")
        if not hmac.compare_digest(token.encode("utf-8"), TOKEN.encode("ascii")):
            return self.reply(403, {"error": "Session expired. Refresh the page."})
        if self.path == "/api/upload":
            return self.do_upload()
        if self.headers.get_content_type() != "application/json":
            return self.reply(415, {"error": "Expected JSON."})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 1024 * 1024:
                return self.reply(400, {"error": "Invalid request size."})
            body = self.rfile.read(length)
            if len(body) != length:
                raise ValueError("Incomplete request.")
            data = json.loads(body)
            if not isinstance(data, dict):
                raise ValueError("Invalid request.")
            with self.server.radio.lock:
                result = self.server.radio.action(data)
        except (ValueError, UnicodeError) as exc:
            return self.reply(400, {"error": str(exc)})
        except OSError as exc:
            print(f"Operation failed: {exc}", flush=True)
            return self.reply(500, {"error": "Operation failed. Check the service log."})
        self.reply(200, result)

    def do_upload(self):
        if self.headers.get_content_type() != "application/octet-stream":
            return self.reply(415, {"error": "Expected a binary media file."})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= MAX_UPLOAD:
                return self.reply(413, {"error": "Maximum file size is 1 GiB."})
            name = unquote(self.headers.get("X-Filename", ""), errors="strict")
            self.request.settimeout(60)
            style_id = self.headers.get("X-Style-ID") or None
            result = self.server.radio.upload(name, length, self.rfile, style_id)
        except (ValueError, UnicodeError) as exc:
            return self.reply(400, {"error": str(exc)})
        except OSError as exc:
            print(f"Upload failed: {exc}", flush=True)
            return self.reply(500, {"error": "Upload failed. Check disk space and service log."})
        self.reply(200, result)


def main():
    radio = Radio()
    server = ThreadingHTTPServer(("127.0.0.1", API_PORT), Handler)
    server.radio = radio
    server.timeout = 1

    def shutdown(signum, frame):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    print(f"tvbian_media_player ready, ALSA device {ALSA_DEVICE}", flush=True)
    try:
        while True:
            with radio.lock:
                radio.reap()
            server.handle_request()
    finally:
        with radio.lock:
            radio.stop()
        server.server_close()


if __name__ == "__main__":
    main()
