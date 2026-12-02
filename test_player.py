"""Regression tests for the player and local music library (no network or VLC needed)."""
import io
import json
import threading
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, MagicMock

import player


class RadioTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.paths = patch.multiple(player, STATE_DIR=root,
                                    STATIONS_FILE=root / "radios.json",
                                    SETTINGS_FILE=root / "settings.json",
                                    MUSIC_DIR=root / "music",
                                    MUSIC_FILE=root / "music.json",
                                    STYLES_FILE=root / "styles.json",
                                    PLAYLISTS_FILE=root / "playlists.json",
                                    MEDIA_ORDER_FILE=root / "media_order.json",
                                    PLAYLIST_FILE=root / "current.m3u8",
                                    RC_SOCKET=root / "vlc.sock")
        self.paths.start()
        self.addCleanup(self.paths.stop)
        self.app = player.Radio()
        self.addCleanup(self.app.stop)
        disk = patch("player.shutil.disk_usage", return_value=MagicMock(free=10 * 1024**3))
        self.disk_usage = disk.start()
        self.addCleanup(disk.stop)

    def upload(self, name="Test song.mp3", payload=b"fake media"):
        self.app.upload(name, len(payload), io.BytesIO(payload))
        return self.app.music[-1]

    def test_configured_player_name(self):
        with patch.object(player, "PLAYER_NAME", "Living Room"):
            self.assertEqual(self.app.state()["player_name"], "Living Room")

    def test_configured_theme_colors(self):
        with patch.dict("os.environ", {"TEST_COLOR": "#ABC123"}):
            self.assertEqual(player.configured_color("TEST_COLOR", "#000000"), "#ABC123")
        for invalid in ("", "red", "#fff", "#123456; color: red"):
            with patch.dict("os.environ", {"TEST_COLOR": invalid}):
                self.assertEqual(player.configured_color("TEST_COLOR", "#000000"), "#000000")
        with patch.object(player, "PAGE_BACKGROUND_COLOR", "#112233"), \
                patch.object(player, "PLAYER_BACKGROUND_COLOR", "#ddeeff"):
            state = self.app.state()
            self.assertEqual(state["page_background_color"], "#112233")
            self.assertEqual(state["player_background_color"], "#ddeeff")

    def test_media_order_persists_interleaved_items_and_appends_new_items(self):
        radio1 = "radio:" + self.app.stations[0]["id"]
        track = self.upload()
        self.app.create_playlist("Favorites", [track["id"]])
        playlist = "playlist:" + self.app.playlists[0]["id"]
        self.app.action({"action": "add", "name": "Second", "url": "https://example.com/stream"})
        radio2 = "radio:" + self.app.stations[-1]["id"]
        original = [radio1, playlist, radio2]
        self.assertEqual(self.app.state()["media_order"], original)
        desired = [radio2, playlist, radio1]
        result = self.app.action({"action": "reorder_media", "original": original, "order": desired})
        self.assertEqual(result["media_order"], desired)
        self.assertEqual(player.Radio().state()["media_order"], desired)
        self.assertEqual(json.loads(player.MEDIA_ORDER_FILE.read_text()), desired)
        self.app.action({"action": "add", "name": "Third", "url": "https://example.com/other"})
        radio3 = "radio:" + self.app.stations[-1]["id"]
        self.assertEqual(self.app.state()["media_order"], desired + [radio3])
        self.app.delete_playlist(self.app.playlists[0]["id"])
        self.app.action({"action": "delete", "id": radio1.split(":", 1)[1]})
        self.assertEqual(player.Radio().state()["media_order"], [radio2, radio3])

    def test_media_order_rejects_stale_and_invalid_requests(self):
        self.app.action({"action": "add", "name": "Second", "url": "https://example.com/stream"})
        original = self.app.state()["media_order"]
        desired = original[::-1]
        self.app.reorder_media(desired, original)
        with self.assertRaisesRegex(ValueError, "changed"):
            self.app.reorder_media(original, original)
        for invalid in (None, [], desired + [desired[0]], [desired[0], desired[0]],
                        [desired[0], "playlist:missing"], [desired[0], {}]):
            with self.assertRaisesRegex(ValueError, "Invalid media order"):
                self.app.reorder_media(invalid, desired)
        self.assertEqual(player.Radio().state()["media_order"], desired)

    def test_media_order_recovers_missing_duplicate_and_unknown_keys(self):
        self.app.action({"action": "add", "name": "Second", "url": "https://example.com/stream"})
        first, second = self.app.state()["media_order"]
        player.atomic_json(player.MEDIA_ORDER_FILE, [second, second, "radio:missing", {}, 123])
        self.assertEqual(player.Radio().state()["media_order"], [second, first])
        player.MEDIA_ORDER_FILE.write_text("{bad json", encoding="utf-8")
        self.assertEqual(player.Radio().state()["media_order"], [first, second])
        player.MEDIA_ORDER_FILE.unlink()
        self.assertEqual(player.Radio().state()["media_order"], [first, second])

    @patch("player.subprocess.Popen")
    def test_reordering_does_not_interrupt_playback(self, popen):
        process = MagicMock()
        process.poll.return_value = None
        popen.return_value = process
        self.app.play(self.app.stations[0]["id"])
        self.app.action({"action": "add", "name": "Second", "url": "https://example.com/stream"})
        original = self.app.state()["media_order"]
        playback_id = self.app.playback_id
        self.app.reorder_media(original[::-1], original)
        self.assertEqual(self.app.playback_id, playback_id)
        self.assertIs(self.app.process, process)
        process.terminate.assert_not_called()
        self.assertEqual(popen.call_count, 1)

    def test_existing_radio_format_and_persistence(self):
        old = self.app.stations[0]
        self.app.action({"action":"add", "name":"Test", "url":"https://example.com/player"})
        self.assertEqual(player.Radio().stations[0], old)
        self.assertEqual(len(player.Radio().stations), 2)
        with self.assertRaises(ValueError):
            self.app.action({"action":"add", "name":"Bad", "url":"file:///etc/passwd"})

    def test_style_lifecycle_upload_move_and_playlist_preservation(self):
        old = self.upload("old.mp3")
        self.assertIsNone(old["style_id"])
        self.app.action({"action": "create_style", "name": " Jazz "})
        jazz = self.app.styles[0]["id"]
        self.app.create_style("Bossa Nova")
        bossa = self.app.styles[1]["id"]
        self.app.upload("jazz.mp3", 3, io.BytesIO(b"abc"), jazz)
        track = self.app.music[-1]
        self.app.create_playlist("Dinner", [old["id"], track["id"]])
        original_playlist = self.app.playlists[0].copy()
        self.app.action({"action": "move_music", "ids": [old["id"]], "style_id": bossa})
        self.app.rename_style(bossa, "Brazilian")
        loaded = player.Radio()
        self.assertEqual([t["style_id"] for t in loaded.music], [bossa, jazz])
        self.assertEqual(loaded.styles[1]["name"], "Brazilian")
        self.assertEqual(loaded.playlists[0], original_playlist)
        self.app.action({"action": "delete_style", "id": jazz})
        loaded = player.Radio()
        self.assertEqual([t["style_id"] for t in loaded.music], [bossa, None])
        self.assertEqual(loaded.playlists[0], original_playlist)
        self.assertEqual((player.MUSIC_DIR / track["file"]).read_bytes(), b"abc")
        self.assertEqual(len(list(player.MUSIC_DIR.iterdir())), 2)
        self.app.move_music([old["id"]], None)
        self.assertIsNone(player.Radio().music[0]["style_id"])

    def test_legacy_and_deleted_style_references_are_unclassified(self):
        track = self.upload()
        legacy = {key: value for key, value in track.items() if key != "style_id"}
        player.atomic_json(player.MUSIC_FILE, [legacy])
        self.assertIsNone(player.Radio().state()["music"][0]["style_id"])
        player.atomic_json(player.MUSIC_FILE, [{**legacy, "style_id": "missing"}])
        self.assertIsNone(player.Radio().state()["music"][0]["style_id"])

    def test_style_validation_and_invalid_upload(self):
        self.app.create_style("Jazz")
        ident = self.app.styles[0]["id"]
        for invalid in ("", "jAZZ", "All Music", "Unclassified", "bad\nname", None):
            with self.assertRaises(ValueError):
                self.app.create_style(invalid)
        self.app.create_style("Rock")
        with self.assertRaises(ValueError):
            self.app.rename_style(ident, "Rock")
        source = MagicMock()
        with self.assertRaises(ValueError):
            self.app.upload("invalid.mp3", 3, source, "missing")
        source.read.assert_not_called()
        track = self.upload()
        for ids, style in (([track["id"]], "missing"), (["missing"], ident),
                           ([track["id"], track["id"]], ident), ([], ident)):
            with self.assertRaises(ValueError):
                self.app.move_music(ids, style)
        self.assertIsNone(self.app.music[0]["style_id"])

    def test_upload_style_deleted_during_transfer(self):
        self.app.create_style("Jazz")
        ident = self.app.styles[0]["id"]
        source = MagicMock()
        def read_and_delete(length):
            self.app.delete_style(ident)
            return b"abc"
        source.read.side_effect = read_and_delete
        with self.assertRaisesRegex(ValueError, "style no longer exists"):
            self.app.upload("jazz.mp3", 3, source, ident)
        self.assertEqual(self.app.music, [])
        self.assertEqual(list(player.MUSIC_DIR.iterdir()), [])
        self.assertFalse(self.app.upload_lock.locked())

    def test_upload_and_reload(self):
        track = self.upload("Música #1.MP3")
        self.assertEqual((player.MUSIC_DIR / track["file"]).read_bytes(), b"fake media")
        self.assertEqual(player.Radio().music, [track])
        self.assertEqual(self.app.state()["music"][0]["name"], "Música #1.MP3")
        self.assertNotIn("file", self.app.state()["music"][0])

    def test_storage_reserve_config_and_report(self):
        self.assertEqual(player.parse_disk_reserve("1024"), 1024 * player.MIB)
        for invalid in ("", "0", "-1", "abc", "1.5"):
            with self.assertRaises(ValueError):
                player.parse_disk_reserve(invalid)
        with patch.object(player, "DISK_RESERVE", 1024 * player.MIB):
            self.disk_usage.return_value.free = 1500 * player.MIB
            self.assertEqual(self.app.state()["storage"], {
                "free_bytes": 1500 * player.MIB,
                "reserve_bytes": 1024 * player.MIB,
                "available_bytes": 476 * player.MIB})
            self.disk_usage.assert_called_with(player.MUSIC_DIR)
            self.disk_usage.return_value.free = 512 * player.MIB
            self.assertEqual(self.app.state()["storage"]["available_bytes"], 0)

    def test_upload_rejects_insufficient_space_before_reading(self):
        self.disk_usage.return_value.free = player.DISK_RESERVE + 2
        source = MagicMock()
        with self.assertRaisesRegex(ValueError, "Not enough disk space"):
            self.app.upload("too_large.mp3", 3, source)
        source.read.assert_not_called()
        self.assertEqual(list(player.MUSIC_DIR.iterdir()), [])
        self.assertEqual(self.app.music, [])

    def test_upload_aborts_if_space_drops_during_transfer(self):
        length = 2 * player.MIB
        self.disk_usage.side_effect = [
            MagicMock(free=player.DISK_RESERVE + length),
            MagicMock(free=player.DISK_RESERVE + length),
            MagicMock(free=player.DISK_RESERVE)]
        with self.assertRaisesRegex(ValueError, "Not enough disk space"):
            self.app.upload("interrupted.mp3", length, io.BytesIO(b"x" * length))
        self.assertEqual(list(player.MUSIC_DIR.iterdir()), [])
        self.assertEqual(self.app.music, [])
        self.assertFalse(self.app.upload_lock.locked())

    def test_upload_aborts_if_reserve_lost_after_flush(self):
        self.disk_usage.side_effect = [
            MagicMock(free=player.DISK_RESERVE + 3),
            MagicMock(free=player.DISK_RESERVE + 3),
            MagicMock(free=player.DISK_RESERVE - 1)]
        with self.assertRaisesRegex(ValueError, "Not enough disk space"):
            self.app.upload("no_space.mp3", 3, io.BytesIO(b"abc"))
        self.assertEqual(list(player.MUSIC_DIR.iterdir()), [])
        self.assertEqual(self.app.music, [])

    def test_invalid_and_partial_upload(self):
        for name in ("../../a.mp3", "a\\b.mp3", "x.m3u", "a\n.mp3"):
            with self.assertRaises(ValueError):
                self.upload(name)
        with self.assertRaises(ValueError):
            self.app.upload("partial.wav", 9, io.BytesIO(b"x"))
        self.assertEqual(list(player.MUSIC_DIR.iterdir()), [])
        self.assertEqual(self.app.music, [])

    def test_delete_persistent(self):
        track = self.upload()
        self.app.action({"action":"delete_music", "ids":[track["id"]]})
        self.assertFalse((player.MUSIC_DIR / track["file"]).exists())
        self.assertEqual(player.Radio().music, [])

    @patch("player.subprocess.Popen")
    def test_playlist_and_radio_are_exclusive(self, popen):
        process = MagicMock()
        process.poll.return_value = None
        popen.return_value = process
        first = self.upload("a.mp3")
        second = self.upload("b.mp4")
        self.app.action({"action":"play", "id":self.app.stations[0]["id"]})
        self.assertTrue(self.app.current)
        self.app.action({"action":"play_music","ids":[first["id"], second["id"]],
                         "repeat":True,"shuffle":False})
        self.assertIsNone(self.app.current)
        self.assertEqual(self.app.queue, [first["id"], second["id"]])
        self.assertEqual(popen.call_count, 2)
        args = popen.call_args.args[0]
        self.assertIn("--aout=alsa", args)
        self.assertIn("--alsa-audio-device=" + player.ALSA_DEVICE, args)
        self.assertIn("--loop", args)
        self.assertIn("--no-video", args)
        self.assertNotIn("--sout", args)
        self.assertEqual(player.PLAYLIST_FILE.read_text().splitlines()[1:],
                         [(player.MUSIC_DIR / x["file"]).as_uri() for x in (first, second)])
        self.app.action({"action":"stop"})
        self.assertFalse(self.app.queue)
        self.assertFalse(player.PLAYLIST_FILE.exists())

    def test_http_upload_and_token(self):
        server = player.ThreadingHTTPServer(("127.0.0.1", 0), player.Handler)
        server.radio = self.app
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        with urlopen(base + "/api/state", timeout=3) as response:
            state = json.load(response)
        self.assertEqual(state["music"], [])
        with urlopen(base + "/api/audio-info", timeout=3) as response:
            self.assertEqual(json.load(response), {"playback_id": None, "audio": {}})
        headers = {"Content-Type":"application/octet-stream", "X-Filename":"M%C3%BAsica.mp3"}
        req = Request(base + "/api/upload", data=b"abc", headers=headers)
        with self.assertRaises(HTTPError) as error:
            urlopen(req, timeout=3)
        self.assertEqual(error.exception.code, 403)
        headers["X-Radio-Token"] = state["token"]
        req = Request(base + "/api/upload", data=b"abc", headers=headers)
        with urlopen(req, timeout=3) as response:
            result = json.load(response)
        self.assertEqual(result["music"][0]["name"], "Música.mp3")
        self.assertEqual(result["music"][0]["size"], 3)
        self.assertIsNone(result["music"][0]["style_id"])
        self.app.create_style("Classical")
        ident = self.app.styles[0]["id"]
        headers["X-Style-ID"] = ident
        req = Request(base + "/api/upload", data=b"xyz", headers=headers)
        with urlopen(req, timeout=3) as response:
            result = json.load(response)
        self.assertEqual(result["music"][-1]["style_id"], ident)

    @patch("player.socket.socket")
    def test_next_uses_private_control_socket(self, socket_factory):
        self.app.queue = ["track"]
        self.app.process = MagicMock()
        self.app.process.poll.return_value = None
        connection = socket_factory.return_value.__enter__.return_value
        connection.recv.return_value = b"next: returned 0 (no error)\r\n"
        self.app.next_track()
        connection.connect.assert_called_once_with(str(player.RC_SOCKET))
        connection.sendall.assert_called_once_with(b"next\n")

    def test_saved_playlist_lifecycle_and_order(self):
        a, b, c = [self.upload(name) for name in ("a.mp3", "b.mp3", "c.mp4")]
        self.app.action({"action":"create_playlist","name":"Gym","ids":[b["id"],a["id"]]})
        item = self.app.playlists[0]
        self.assertEqual(player.Radio().playlists, [item])
        self.app.action({"action":"append_playlist","id":item["id"],"ids":[a["id"],c["id"]]})
        updated = self.app.playlists[0]
        self.assertEqual(updated["ids"], [b["id"],a["id"],c["id"]])
        with self.assertRaises(ValueError):
            self.app.action({"action":"edit_playlist","id":item["id"],"name":"Stale",
                             "ids":[], "original":item})
        self.app.action({"action":"edit_playlist","id":item["id"],"name":"Gym Mix",
                         "ids":[c["id"],b["id"]], "original":updated})
        self.assertEqual(player.Radio().playlists[0]["ids"], [c["id"],b["id"]])
        self.assertEqual(player.Radio().playlists[0]["name"], "Gym Mix")
        self.app.action({"action":"delete_playlist","id":item["id"]})
        self.assertEqual(player.Radio().playlists, [])
        self.assertEqual(len(player.Radio().music), 3)
        self.assertTrue(all((player.MUSIC_DIR / i["file"]).exists() for i in (a,b,c)))

    def test_music_delete_removes_references_everywhere(self):
        a, b = [self.upload(name) for name in ("a.mp3","b.mp3")]
        self.app.create_playlist("One",[a["id"],b["id"]])
        self.app.create_playlist("Two",[a["id"]])
        self.app.delete_music([a["id"]])
        loaded = player.Radio()
        self.assertEqual([p["ids"] for p in loaded.playlists], [[b["id"]],[]])
        self.assertEqual(loaded.music, [b])
        self.assertFalse((player.MUSIC_DIR / a["file"]).exists())
        self.assertTrue((player.MUSIC_DIR / b["file"]).exists())

    def test_saved_playlist_validation(self):
        a = self.upload()
        self.app.create_playlist("Rock",[a["id"]])
        for name, ids in (("rock",[a["id"]]), (" ",[a["id"]]), ("Empty",[]),
                          ("Unknown",["missing"]), ("Duplicate",[a["id"],a["id"]])):
            with self.assertRaises(ValueError):
                self.app.create_playlist(name,ids)
        self.assertEqual(len(self.app.playlists),1)

    @patch("player.subprocess.Popen")
    def test_saved_playlist_reuses_existing_vlc_path(self, popen):
        process = MagicMock()
        process.poll.return_value = None
        popen.return_value = process
        a, b = [self.upload(name) for name in ("a.mp3","b.mp4")]
        self.app.create_playlist("Mix",[b["id"],a["id"]])
        ident = self.app.playlists[0]["id"]
        result = self.app.action({"action":"play_playlist","id":ident,"repeat":True})
        self.assertEqual(result["playing_playlist"],ident)
        self.assertEqual(result["queue"],[b["id"],a["id"]])
        self.assertIn("--aout=alsa",popen.call_args.args[0])
        self.assertIn("--loop",popen.call_args.args[0])
        self.app.delete_playlist(ident)
        self.assertIsNone(self.app.current_playlist)
        self.assertEqual(self.app.queue,[])
        self.assertEqual(len(self.app.music),2)

    @patch("player.subprocess.Popen")
    def test_volume_persists_and_controls_running_player(self, popen):
        self.app.action({"action":"volume", "value":40})
        self.assertEqual(player.Radio().volume, 40)
        process = MagicMock()
        process.poll.return_value = None
        popen.return_value = process
        station = self.app.stations[0]["id"]
        self.app.set_radio_volume(station, 40)
        self.app.play(station)
        self.assertIn("--alsa-gain=0.064000000", popen.call_args.args[0])
        with patch.object(self.app, "rc_command", return_value=True) as command:
            state = self.app.action({"action":"volume", "value":50})
            command.assert_called_once_with("volume 128")
        self.assertEqual(state["volume"], 50)
        self.assertEqual(player.Radio().volume, 50)
        with patch.object(self.app, "rc_command", return_value=False):
            with self.assertRaises(ValueError):
                self.app.set_volume(70)
        self.assertEqual(self.app.volume, 50)
        for invalid in (-1, 101, True, 2.5, "50", None):
            with self.assertRaises(ValueError):
                self.app.set_volume(invalid)

    def test_radio_presets_migrate_and_survive_edit(self):
        old = {"id": "old", "name": "Old radio", "url": "https://example.com/old"}
        player.atomic_json(player.STATIONS_FILE, [old])
        app = player.Radio()
        self.assertEqual(app.stations[0], {**old, "default_volume": 50})
        self.assertEqual(json.loads(player.STATIONS_FILE.read_text()), app.stations)
        app.action({"action":"radio_volume", "id":"old", "value":65})
        app.action({"action":"edit", "id":"old", "name":"New name",
                    "url":"https://example.com/new"})
        app.action({"action":"add", "name":"Another", "url":"https://example.com/another"})
        self.assertEqual([s["default_volume"] for s in player.Radio().stations], [65, 50])
        for invalid in (-1, 101, True, 2.5, "50", None):
            with self.assertRaises(ValueError):
                app.set_radio_volume("old", invalid)
        with self.assertRaises(ValueError):
            app.set_radio_volume("unknown", 50)

    @patch("player.subprocess.Popen")
    def test_radio_preset_independent_of_live_volume(self, popen):
        process = MagicMock()
        process.poll.return_value = None
        popen.return_value = process
        first = self.app.stations[0]["id"]
        self.app.action({"action":"add", "name":"Other", "url":"https://example.com/other"})
        second = self.app.stations[-1]["id"]
        self.app.set_radio_volume(first, 35)
        self.app.set_radio_volume(second, 65)
        self.app.play(first)
        self.assertEqual(self.app.state()["volume"], 35)
        self.assertIn("--alsa-gain=0.042875000", popen.call_args.args[0])
        with patch.object(self.app, "rc_command", return_value=True) as command:
            self.app.set_volume(70)
            self.app.set_radio_volume(first, 40)
            self.assertEqual(self.app.volume, 70)
            command.assert_called_once_with("volume 179")
            self.app.play(first)
            self.assertEqual(self.app.volume, 40)
            self.assertEqual(command.call_args.args[0], "volume 102")
            self.assertEqual(popen.call_count, 1)
        self.app.play(second)
        self.assertEqual(self.app.volume, 65)
        self.assertIn("--alsa-gain=0.274625000", popen.call_args.args[0])
        self.assertEqual(player.Radio().find(first)["default_volume"], 40)
        self.assertEqual(player.Radio().find(second)["default_volume"], 65)
        # Music keeps the current global playback volume.
        track = self.upload()
        self.app.play_music([track["id"]])
        self.assertEqual(self.app.volume, 65)
        self.assertIn("--alsa-gain=0.274625000", popen.call_args.args[0])

    def test_audio_info_parses_source_not_decoded_bitrate(self):
        reply = ("+----[ Stream 0 ]\r\n| Type: Video\r\n| Bitrate: 5000 kb/s\r\n"
                 "+----[ Stream 1 ]\r\n| Codec: MPEG AAC Audio (mp4a)\r\n"
                 "| Type: Audio\r\n| Channels: Stereo\r\n| Sample rate: 44100 Hz\r\n"
                 "| Bitrate: 128 kb/s\r\n| Decoded Bitrate: 1411 kb/s\r\n"
                 "| Bits per sample: 16\r\n+----[ end of stream info ]\r\n")
        self.assertEqual(player.parse_audio_info(reply), {
            "codec": "MPEG AAC Audio (mp4a)", "bitrate_kbps": 128,
            "bitrate_kind": "source", "sample_rate_hz": 44100,
            "bits_per_sample": 16, "channels": "Stereo"})
        self.assertNotIn("bitrate_kbps", player.parse_audio_info(
            reply.replace("| Bitrate: 128 kb/s\r\n", "")))
        self.assertEqual(player.parse_audio_info("no input"), {})
        self.assertEqual(player.parse_audio_info(reply +
            "+----[ Stream 2 ]\n| Type: Audio\n"), {"multiple_audio": True})

    def test_stream_estimate_labeled(self):
        self.assertEqual(player.parse_stream_bitrate(
            "| input bitrate    :   132 kb/s\n| demux bitrate    :  126 kb/s\n"),
            {"bitrate_kbps": 126, "bitrate_kind": "demux"})
        self.assertEqual(player.parse_stream_bitrate(
            "| input bitrate : 66 kb/s\n| demux bitrate : 0 kb/s\n"),
            {"bitrate_kbps": 66, "bitrate_kind": "input"})
        self.assertEqual(player.parse_stream_bitrate("| demux bitrate : 0 kb/s"), {})

    @patch("player.subprocess.Popen")
    def test_audio_info_lifecycle_and_cache(self, popen):
        process = MagicMock()
        process.poll.return_value = None
        popen.return_value = process
        self.app.play(self.app.stations[0]["id"])
        first = self.app.playback_id
        self.assertTrue(first)
        info = "+----[ Stream 0 ]\n| Type: Audio\n| Codec: AAC\n"
        with patch.object(self.app, "rc_query", side_effect=[
                info, "| demux bitrate : 64 kb/s\n"]) as query:
            result = self.app.audio_info()
            self.assertEqual(result["audio"]["bitrate_kind"], "demux")
            self.assertEqual(self.app.audio_info(), result)
            self.assertEqual(query.call_count, 2)
        track = self.upload()
        self.app.play_music([track["id"]])
        self.assertNotEqual(first, self.app.playback_id)
        with patch.object(self.app, "rc_query", return_value=info) as query:
            self.assertNotIn("bitrate_kbps", self.app.audio_info()["audio"])
            query.assert_called_once()
        self.app.stop()
        self.assertEqual(self.app.audio_info(), {"playback_id": None, "audio": {}})

    @patch("player.socket.socket")
    def test_rc_info_query_handles_unavailable_socket(self, socket_factory):
        conn = socket_factory.return_value.__enter__.return_value
        conn.recv.side_effect = [b"+----[ Stream 0 ]\r\n", b"+----[ end of stream info ]\r\n"]
        self.assertIn("end of stream info", self.app.rc_query("info", b"end of stream info ]"))
        conn.sendall.assert_called_once_with(b"info\n")
        conn.connect.side_effect = OSError("not ready")
        self.assertEqual(self.app.rc_query("info", b"end of stream info ]"), "")

    def test_invalid_playlist(self):
        with self.assertRaises(ValueError):
            self.app.play_music([])
        with self.assertRaises(ValueError):
            self.app.play_music(["unknown"])


if __name__ == "__main__":
    unittest.main()
