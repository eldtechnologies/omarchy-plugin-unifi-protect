"""Recordings: sign-in, the event list, thumbnails and clip export.

A local TLS server with a throwaway certificate plays the console: the
UniFi OS sign-in and the Protect endpoints the web app uses.
"""

import argparse
import base64
import hashlib
import http.server
import io
import json
import os
import re
import shutil
import stat
import ssl
import sys
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.parse
from unittest import mock

import helpers
from helpers import helper as h

# A JPEG that says its size (640 x 360), as a camera's does.
JPEG = (b"\xff\xd8\xff\xc0\x00\x11\x08" + (360).to_bytes(2, "big") + (640).to_bytes(2, "big")
        + b"\x03" + bytes(9) + b"\xff\xda\x00\x08\x03" + bytes(5) + b"thumb\xff\xd9")
def box(kind, body):
    return (8 + len(body)).to_bytes(4, "big") + kind + body


# The shape a console's export has: ftyp, the frames, the movie's index.
MP4 = box(b"ftyp", b"mp42" + b"\x00" * 12) + box(b"mdat", b"\x00" * 4000) + box(b"moov", b"\x00" * 64)
# What a ZIP archive ends with; here an empty one.
ZIP_END = b"PK\x05\x06" + bytes(18)
# Begins like an MP4, and is an archive: what mpv would open as one.
ARCHIVE = box(b"ftyp", b"mp42" + b"\x00" * 1012) + ZIP_END
CAMERA = "cam1"


def jwt(expires):
    claims = base64.urlsafe_b64encode(json.dumps({"exp": expires}).encode()).decode().rstrip("=")
    return f"e30.{claims}.sig"


class FakeConsole(http.server.BaseHTTPRequestHandler):
    server_version = "fake"
    log = []            # (method, path) of every request
    logins = 0
    valid = set()       # session tokens the console accepts
    no_role = set()     # tokens of an account that may not see Protect
    password = "right"
    login_status = None     # answer every sign-in with this status
    no_cookie = False       # sign in, but send no session cookie
    refuse_sessions = False     # turn down every session, the ones just given too

    def log_message(self, *args):
        pass

    def reply(self, status, body=b"", headers=()):
        self.send_response(status)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        FakeConsole.log.append(("POST", self.path))
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/api/auth/logout":
            FakeConsole.valid.discard((self.headers.get("Cookie") or "").removeprefix("TOKEN="))
            return self.reply(200, b"{}")
        if self.path != "/api/auth/login":
            return self.reply(404)
        FakeConsole.logins += 1
        if FakeConsole.login_status:
            return self.reply(FakeConsole.login_status, b"{}")
        if FakeConsole.no_cookie:
            return self.reply(200, b"{}")
        if body.get("username") not in ("viewer", "norole") or body.get("password") != FakeConsole.password:
            return self.reply(401, b'{"code":"AUTHENTICATION_FAILED"}')
        token = jwt(time.time() + 7200) + str(FakeConsole.logins)
        (FakeConsole.no_role if body["username"] == "norole" else FakeConsole.valid).add(token)
        self.reply(200, b"{}", [("Set-Cookie", f"TOKEN={token}; path=/; HttpOnly"),
                                ("X-Updated-CSRF-Token", "csrf-1")])

    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        query = urllib.parse.parse_qs(url.query)
        FakeConsole.log.append(("GET", url.path))
        if url.path == "/slow":
            # Headers, then a byte now and then: only a total deadline ends it.
            self.send_response(200)
            self.send_header("Content-Length", "1000")
            self.end_headers()
            for _ in range(40):
                try:
                    self.wfile.write(b"x")
                    self.wfile.flush()
                except OSError:
                    return
                time.sleep(0.1)
            return
        if url.path == "/short":
            self.send_response(200)
            self.send_header("Content-Length", "1000")
            self.end_headers()
            self.wfile.write(b"x" * 500)
            self.close_connection = True
            return
        token = (self.headers.get("Cookie") or "").removeprefix("TOKEN=")
        if token in FakeConsole.no_role:
            return self.reply(403)
        if token not in FakeConsole.valid or FakeConsole.refuse_sessions:
            return self.reply(401)
        if url.path == "/proxy/protect/api/events":
            self.server.last_query = query
            now = int(time.time() * 1000)
            events = [
                {"id": "ev1", "type": "smartDetectZone", "camera": CAMERA, "start": now - 60000,
                 "end": now - 48000, "smartDetectTypes": ["vehicle"], "score": 91},
                {"id": "ev2", "type": "ring", "camera": CAMERA, "start": now - 3600000, "end": now - 3595000},
                {"id": "other", "type": "ring", "camera": "cam2", "start": now - 5000, "end": now},
                {"id": "../etc", "type": "ring", "camera": CAMERA, "start": now - 5000, "end": now},
            ]
            return self.reply(200, json.dumps(events).encode())
        if url.path.endswith("/thumbnail"):
            return self.reply(200, JPEG, [("Content-Type", "image/jpeg")])
        if url.path == "/proxy/protect/api/cameras":
            oldest = int((time.time() - 86400 * 30) * 1000)
            cameras = [
                {"id": CAMERA, "recordingSettings": {"mode": "always"},
                 "stats": {"video": {"recordingStart": oldest}}},
                {"id": "cam2", "recordingSettings": {"mode": "detections"}, "stats": {"video": {}}},
                {"id": "cam3", "recordingSettings": {"mode": "never"}},
                {"id": "cam4", "recordingSettings": {"mode": "schedule"}},
                {"id": "cam5", "recordingSettings": {"mode": ["always"]}},
                {"id": "../etc", "recordingSettings": {"mode": "always"}},
                "nonsense",
            ]
            return self.reply(200, json.dumps(cameras).encode())
        if url.path.endswith("/recording-snapshot"):
            self.server.last_still = query
            if "/gone/" in url.path:
                return self.reply(404)
            return self.reply(200, JPEG, [("Content-Type", "image/jpeg")])
        if url.path == "/proxy/protect/api/video/export":
            self.server.last_export = query
            if query.get("camera") == ["gone"]:
                return self.reply(404)
            if query.get("camera") == ["empty"]:
                return self.reply(200, b'{"error":"no recording"}')
            if query.get("camera") == ["archive"]:
                return self.reply(200, ARCHIVE)
            return self.reply(200, MP4, [("Content-Type", "video/mp4")])
        self.reply(404)


@unittest.skipUnless(shutil.which("openssl"), "openssl is needed to make a test certificate")
class RecordingsAgainstFakeConsole(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cert, key = os.path.join(cls.tmp, "c.pem"), os.path.join(cls.tmp, "k.pem")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt",
                        "ec_paramgen_curve:prime256v1", "-nodes", "-keyout", key, "-out", cert,
                        "-days", "1", "-subj", "/CN=fake-console"], check=True, capture_output=True)
        with open(cert) as handle:
            cls.pin = hashlib.sha256(ssl.PEM_cert_to_DER_cert(handle.read())).hexdigest()
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(cert, key)
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeConsole)
        cls.server.socket = context.wrap_socket(cls.server.socket, server_side=True)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        FakeConsole.log.clear()
        FakeConsole.logins = 0
        FakeConsole.valid.clear()
        FakeConsole.no_role.clear()
        FakeConsole.password = "right"
        FakeConsole.login_status, FakeConsole.no_cookie, FakeConsole.refuse_sessions = None, False, False
        # The fake clips here are MP4 in shape only: FFmpeg's word on them
        # is stood in for, except where a test is about it.
        for stand_in in (mock.patch.object(h, "opens_as_movie", return_value=True),
                         mock.patch.object(h, "need_ffprobe")):      # a test machine may have no ffmpeg
            stand_in.start()
            self.addCleanup(stand_in.stop)
        for path in (h.SESSIONS_PATH, h.REJECTED_PATH, h.CONFIG_PATH):
            if os.path.exists(path):
                os.remove(path)
        shutil.rmtree(h.CLIPS_DIR, ignore_errors=True)
        shutil.rmtree(h.TIMELINE_DIR, ignore_errors=True)
        self.console = {"id": "nvr", "name": "NVR", "host": f"127.0.0.1:{self.server.server_port}",
                        "certSha256": self.pin, "apiKey": "k", "loginUser": "viewer", "loginPassword": "right"}
        self.config = {"consoles": [self.console]}
        # Sign-ins check the saved config before they keep a session.
        h.save_config(self.config)

    def test_events_are_filtered_and_classified(self):
        result = h.recordings_for(self.config, f"nvr_{CAMERA}")
        self.assertEqual([(e["id"], e["kind"]) for e in result["events"]], [("ev1", "vehicle"), ("ev2", "ring")])
        self.assertEqual(self.server.last_query["cameras"], [CAMERA])
        self.assertNotIn("motion", self.server.last_query["types"])
        # Thumbnails are on disk, named by event id, private.
        thumb = result["events"][0]["thumb"]
        self.assertEqual(os.path.basename(thumb), "ev1.jpg")
        with open(thumb, "rb") as handle:
            self.assertEqual(handle.read(), JPEG)

    def test_one_sign_in_is_reused(self):
        h.recordings_for(self.config, f"nvr_{CAMERA}")
        h.recordings_for(self.config, f"nvr_{CAMERA}")
        self.assertEqual(FakeConsole.logins, 1)
        self.assertEqual(h.load_sessions()["nvr"]["csrf"], "csrf-1")

    def test_expired_session_signs_in_once_more(self):
        h.recordings_for(self.config, f"nvr_{CAMERA}")
        FakeConsole.valid.clear()          # the console forgot the session
        h.recordings_for(self.config, f"nvr_{CAMERA}")
        self.assertEqual(FakeConsole.logins, 2)

    def test_wrong_password_is_tried_once_and_asks_again(self):
        FakeConsole.password = "changed"
        result = h.recordings_for(self.config, f"nvr_{CAMERA}")
        self.assertTrue(result["needsLogin"])
        self.assertIn("rejected the username or password", result["loginError"])
        # Other helper processes don't try again either, for a while.
        h.recordings_for(self.config, f"nvr_{CAMERA}")
        with self.assertRaises(h.LoginRejected):
            h.fetch_clip(self.config, f"nvr_{CAMERA}", time.time() - 60, time.time() - 50, "low")
        self.assertEqual(FakeConsole.logins, 1)
        # Signing in again (the `login` command) clears it.
        FakeConsole.password = "right"
        h.save_config(self.config)
        with mock.patch.object(h.sys, "stdin", io.StringIO("viewer\nright\n")), \
                mock.patch.object(h, "poll_cameras"), mock.patch.object(h, "store_login", return_value="file"), \
                mock.patch("sys.stdout", new_callable=io.StringIO):
            h.cmd_login(argparse.Namespace(console="nvr", stdin=True, json=True))
        self.assertEqual(len(h.recordings_for(self.config, f"nvr_{CAMERA}")["events"]), 2)
        os.remove(h.CONFIG_PATH)

    def test_a_failed_sign_in_is_never_retried_by_other_requests(self):
        FakeConsole.password = "changed"
        session = h.ProtectSession(self.console, self.config)
        for _ in range(3):
            with self.assertRaises(h.ProtectError):
                session.thumbnail("ev1")
        self.assertEqual(FakeConsole.logins, 1)

    def test_a_sign_in_that_gave_no_session_is_not_tried_again(self):
        # Whatever the reason, not only a wrong password: the stored
        # password is not sent again by this or any other helper.
        cases = (("login_status", 500, False), ("login_status", 499, True), ("login_status", 404, False),
                 ("no_cookie", True, False), ("refuse_sessions", True, False))
        for name, value, until_login in cases:
            self.setUp()
            setattr(FakeConsole, name, value)
            for _ in range(3):      # each as a new helper process would
                with self.assertRaises(h.ProtectError):
                    h.ProtectSession(self.console, self.config).thumbnail("ev1")
            self.assertEqual(FakeConsole.logins, 1, (name, value))
            # Client errors wait for `login`; the rest for a while.
            self.assertEqual("nvr" in h.load_rejected(), until_login, (name, value))
            if not until_login:
                self.assertIn("failed", h.load_sessions()["nvr"])
        # The console away: remembered too, for a shorter while.
        self.setUp()
        away = dict(self.console, host="127.0.0.1:9")
        for _ in range(2):
            with self.assertRaises(h.ProtectError):
                h.ProtectSession(away, {"consoles": [away], "timeoutSec": 1}).thumbnail("ev1")
        self.assertEqual(h.load_sessions()["nvr"]["wait"], h.LOGIN_UNANSWERED_WAIT)
        self.assertEqual(FakeConsole.logins, 0)

    def test_a_clip_must_be_a_movie_and_nothing_else(self):
        # A console's file is handed to a player, and players decide for
        # themselves what a file is: mpv opens one it does not know as a
        # movie as an archive, and plays what a playlist inside names.
        def shaped(data):
            return h.is_mp4(io.BytesIO(data), len(data))
        self.assertTrue(shaped(MP4))
        self.assertFalse(shaped(ARCHIVE))                                   # no movie in it
        self.assertFalse(shaped(MP4 + ZIP_END))                             # something after the movie
        self.assertFalse(shaped(MP4 + box(b"free", ZIP_END)))               # an archive in a box at the end
        self.assertFalse(shaped(MP4 + box(b"free", b"PK\x05\x06" + bytes(16) + b"\x02\x00hi")))  # with a comment
        self.assertFalse(shaped(MP4[:-10]))                                 # cut short
        self.assertFalse(shaped(box(b"ftyp", b"mp42" + bytes(12)) + box(b"mdat", bytes(2000))))    # no moov
        self.assertFalse(shaped(box(b"mdat", bytes(2000)) + box(b"moov", bytes(64))))              # no ftyp first
        self.assertFalse(shaped(box(b"ftyp", bytes(16)) + box(b"mo\x00v", bytes(2000))))
        long = box(b"ftyp", b"mp42" + bytes(12)) + b"\x00\x00\x00\x01mdat" + (2016).to_bytes(8, "big") \
            + bytes(2000) + box(b"moov", bytes(64))
        self.assertTrue(shaped(long))                                       # a 64-bit length
        # Through an export: refused, and nothing is left behind.
        path = os.path.join(h.CLIPS_DIR, "x.mp4")
        os.makedirs(h.CLIPS_DIR, exist_ok=True)
        with self.assertRaises(h.NoFootage):
            h.ProtectSession(self.console, self.config).export("archive", 0, 10, "low", path)
        self.assertEqual(os.listdir(h.CLIPS_DIR), [])
        # And mpv is told to read a clip as a movie, by FFmpeg, or not at all.
        self.assertIn("--demuxer=lavf", h.mpv_clip_command("mpv"))

    def test_pictures_and_clips_leave_room_in_the_runtime_folder(self):
        # The runtime folder is memory the whole session shares. Asked of
        # the filesystem at each write: it holds across helper processes.
        def filesystem(free):
            return mock.Mock(f_blocks=1000, f_frsize=1024 * 1024, f_bavail=free)
        path = os.path.join(h.CLIPS_DIR, "x.mp4")
        os.makedirs(h.CLIPS_DIR, exist_ok=True)
        with mock.patch.object(h.os, "statvfs", return_value=filesystem(100)):
            with self.assertRaisesRegex(h.ProtectError, "nearly full"):
                h.write_atomic(os.path.join(h.CLIPS_DIR, "p.jpg"), JPEG, cache=True)
            with self.assertRaisesRegex(h.ProtectError, "nearly full"):
                h.ProtectSession(self.console, self.config).export(CAMERA, 0, 10, "low", path)
            self.assertEqual(os.listdir(h.CLIPS_DIR), [])
            # State is not a picture: it is still written (Clear, a session).
            h.write_atomic(os.path.join(h.CLIPS_DIR, "state"), b"{}")
        os.remove(os.path.join(h.CLIPS_DIR, "state"))
        with mock.patch.object(h.os, "statvfs", return_value=filesystem(200)):
            h.ProtectSession(self.console, self.config).export(CAMERA, 0, 10, "low", path)
        self.assertEqual(os.listdir(h.CLIPS_DIR), ["x.mp4"])
        # An eighth of the filesystem, between a floor and a ceiling.
        with mock.patch.object(h.os, "statvfs", return_value=mock.Mock(f_blocks=100, f_frsize=1024 * 1024,
                                                                       f_bavail=63)):
            with self.assertRaises(h.ProtectError):
                h.runtime_room(1)

    def test_room_for_a_clip_is_made_before_it_is_fetched(self):
        os.makedirs(h.CLIPS_DIR, exist_ok=True)
        for n in range(3):
            with open(os.path.join(h.CLIPS_DIR, f"old{n}.mp4"), "wb") as handle:
                handle.write(b"x" * 100)
            os.utime(os.path.join(h.CLIPS_DIR, f"old{n}.mp4"), (1000 + n, 1000 + n))
        seen = []
        real = h.ProtectSession.export

        def export(self, *args, **kwargs):
            seen.append(sorted(os.listdir(h.CLIPS_DIR)))
            return real(self, *args, **kwargs)
        start = time.time() - 60
        with mock.patch.object(h, "CLIPS_MAX_BYTES", 350), mock.patch.object(h, "CLIP_MAX_BYTES", 200), \
                mock.patch.object(h.ProtectSession, "export", export):
            with self.assertRaises(h.ClipTooLarge):
                h.fetch_clip(self.config, f"nvr_{CAMERA}", start, start + 12, "low")
        # What was kept and the one arriving fit the cap together: the
        # oldest went before the console was asked, not after.
        self.assertEqual(seen, [["old2.mp4"]])

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg")
    def test_a_clip_that_leaves_the_plugin_must_open_as_a_movie(self):
        # MP4 in shape is not yet a movie a player reads: a file can be
        # boxes from end to end and an archive or disc image as well.
        mock.patch.stopall()    # FFmpeg's own word, here
        folder = tempfile.mkdtemp()
        real = os.path.join(folder, "real.mp4")
        subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=d=1:s=160x120:r=5",
                        "-pix_fmt", "yuv420p", real], check=True)
        try:
            with open(real, "rb") as handle:
                self.assertTrue(h.is_mp4(handle, os.path.getsize(real)))
                self.assertTrue(h.opens_as_movie(handle))
            shaped = io.BytesIO(MP4)
            self.assertTrue(h.is_mp4(shaped, len(MP4)))
            with open(os.path.join(folder, "shaped.mp4"), "w+b") as handle:
                handle.write(MP4)
                handle.flush()
                self.assertFalse(h.opens_as_movie(handle))
            # A save of such a file is refused, and nothing is left.
            server, out = self.timeline_server()
            start = time.time() - 3600
            saved = tempfile.mkdtemp()
            with mock.patch.object(h, "saved_clips_dir", lambda: (saved, os.open(saved, os.O_RDONLY))):
                server.handle({"id": 1, "op": "save", "uid": f"nvr_{CAMERA}", "start": start, "end": start + 5,
                               "quality": "low"})
            self.assertIn("not a movie", self.replies(out)[1]["error"])
            self.assertEqual(os.listdir(saved), [])
            shutil.rmtree(saved, ignore_errors=True)
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    def test_saving_says_at_once_when_it_cannot_check_the_clip(self):
        # Not after the console has sent an hour of video.
        mock.patch.stopall()
        server, out = self.timeline_server()
        start = time.time() - 3600
        with mock.patch.object(h.shutil, "which", return_value=None):
            server.handle({"id": 1, "op": "save", "uid": f"nvr_{CAMERA}", "start": start, "end": start + 5,
                           "quality": "low"})
        self.assertIn("ffprobe", self.replies(out)[1]["error"])
        self.assertNotIn(("GET", "/proxy/protect/api/video/export"), FakeConsole.log)

    def test_a_saved_clip_never_replaces_a_file(self):
        # The name was free when it was chosen; by the end of the export
        # another window's save has it. The next name is taken.
        folder = tempfile.mkdtemp()
        fd = os.open(folder, os.O_RDONLY)
        names = h.saved_clip_names("Door", 0)
        try:
            with h.NewFile(os.path.join(folder, names[0]), fd, names[1:]) as new:
                new.file.write(b"mine")
                for name in names[:2]:
                    with open(os.path.join(folder, name), "w") as other:
                        other.write("theirs")
                new.publish()
                self.assertEqual(new.name, names[2])
            for name in names[:2]:
                with open(os.path.join(folder, name)) as other:
                    self.assertEqual(other.read(), "theirs")
            with open(os.path.join(folder, names[2])) as mine:
                self.assertEqual(mine.read(), "mine")
            self.assertEqual(sorted(os.listdir(folder)), sorted(names[:3]))
        finally:
            os.close(fd)
            shutil.rmtree(folder, ignore_errors=True)

    def test_a_refused_walk_leaves_nothing_it_made(self):
        base = os.path.realpath(tempfile.mkdtemp())
        try:
            real_fstat, seen = os.fstat, []

            def loose_at_the_end(fd):
                info = real_fstat(fd)
                seen.append(fd)
                # The third folder made turns out writable by others.
                if len(seen) > 1 and os.path.basename(os.readlink(f"/proc/self/fd/{fd}")) == "c":
                    return mock.Mock(st_uid=info.st_uid, st_mode=info.st_mode | 0o002)
                return info
            with mock.patch.object(h.os, "fstat", loose_at_the_end):
                with self.assertRaisesRegex(h.ProtectError, "others may write there"):
                    h.open_private_folder(os.path.join(base, "a", "b", "c"))
            self.assertEqual(os.listdir(base), [])
            # And one that exists is never removed.
            os.makedirs(os.path.join(base, "a"))
            with mock.patch.object(h.os, "fstat", loose_at_the_end):
                with self.assertRaises(h.ProtectError):
                    h.open_private_folder(os.path.join(base, "a", "b", "c"))
            self.assertEqual(os.listdir(base), ["a"])
            self.assertEqual(os.listdir(os.path.join(base, "a")), [])
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_a_stop_reaches_an_export_before_its_first_byte(self):
        stop = h.Stop()
        stop.now()
        with self.assertRaises(h.Stopped):
            h.ProtectSession(self.console, self.config).export(CAMERA, 0, 10, "low",
                                                               os.path.join(h.CLIPS_DIR, "s.mp4"), stop=stop)
        self.assertNotIn(("GET", "/proxy/protect/api/video/export"), FakeConsole.log)
        # And a deadline that passes before there is a socket is not lost.
        conn = h.PinnedHTTPSConnection("127.0.0.1", self.server.server_port, self.pin, 5, deadline=60)
        conn.cut()
        with self.assertRaises(TimeoutError):
            conn.connect()
        conn.finish()

    def test_a_failure_kept_on_disk_for_a_while_is_only_that(self):
        # Once its while is over it is as if it were not there: the saved
        # session is used, and a hold beside the sessions still counts.
        h.recordings_for(self.config, f"nvr_{CAMERA}")
        self.assertEqual(FakeConsole.logins, 1)
        with h.sessions_lock():
            h.set_rejected("nvr", {"user": "viewer", "error": "x", "until": time.time() - 5})
        h.recordings_for(self.config, f"nvr_{CAMERA}")
        self.assertEqual(FakeConsole.logins, 1)             # the saved session, not a new sign-in
        sessions = h.load_sessions()
        sessions["nvr"] = {"failed": time.time(), "error": "limited", "wait": 600}
        h.write_json(h.SESSIONS_PATH, sessions)
        with self.assertRaisesRegex(h.ProtectError, "limited"):
            h.ProtectSession(self.console, self.config).thumbnail("ev1")
        self.assertEqual(FakeConsole.logins, 1)
        # In force, it holds; a sign-in that works clears it.
        os.remove(h.SESSIONS_PATH)
        with h.sessions_lock():
            h.set_rejected("nvr", {"user": "viewer", "error": "held", "until": time.time() + 50})
        with self.assertRaisesRegex(h.ProtectError, "held"):
            h.ProtectSession(self.console, self.config).thumbnail("ev1")
        with h.sessions_lock():
            h.set_rejected("nvr", {"user": "viewer", "error": "x", "until": time.time() - 5})
        h.ProtectSession(self.console, self.config).thumbnail("ev1")
        self.assertEqual(FakeConsole.logins, 2)
        self.assertNotIn("nvr", h.load_rejected())

    def test_one_console_cannot_use_up_the_others_share_of_what_is_fetched(self):
        second = dict(self.console, id="barn", name="Barn")
        server, out = self.timeline_server()
        server.config = {"consoles": [self.console, second]}
        server.refresh_config = lambda: None
        gate = threading.Event()

        class Greedy:
            def export(self, camera_id, start, end, quality, path, limit=None, spend=None, deadline=None,
                       dir_fd=None, stop=None, others=None):
                spend(70)
                gate.wait(5)
                h.write_atomic(path, MP4)

        server.session = lambda console_id: (self.console, Greedy())
        start = (time.time() - 7200) // 60 * 60

        def clip(n, uid):
            return {"id": n, "op": "clip", "uid": uid, "start": start + 60 * n, "end": start + 60 * n + 60,
                    "quality": "low"}
        with mock.patch.object(h, "TIMELINE_FETCHING_MAX_BYTES", 300), \
                mock.patch.object(h, "TIMELINE_FETCH_SHARE_MIN", 100), mock.patch.object(h, "TIMELINE_FETCH_ROOM", 10):
            self.assertEqual(server.fetch_share(), 150)
            threads = [threading.Thread(target=server.handle, args=(clip(n, f"nvr_{CAMERA}"),)) for n in range(3)]
            for thread in threads:
                thread.start()
            time.sleep(0.3)
            # Two of the first console's fit its share; its third does not...
            self.assertEqual(server.fetching_of, {"nvr": 140})
            self.assertTrue(self.replies(out)[[n for n in self.replies(out)][0]]["busy"])
            # ...and the other console's clip is fetched all the same.
            other = threading.Thread(target=server.handle, args=(clip(7, f"barn_{CAMERA}"),))
            other.start()
            time.sleep(0.3)
            self.assertEqual(server.fetching_of, {"nvr": 140, "barn": 70})
            gate.set()
            for thread in threads + [other]:
                thread.join()
        self.assertTrue(self.replies(out)[7]["ok"])
        self.assertEqual((server.fetching, server.fetching_of), (0, {}))

    def test_a_cancel_reaches_a_request_wherever_it_is(self):
        server, out = self.timeline_server()
        begun = threading.Event()

        class Slow:
            def export(self, camera_id, start, end, quality, path, limit=None, spend=None, deadline=None,
                       dir_fd=None, stop=None, others=None):
                begun.set()
                for _ in range(500):
                    if stop.wanted:
                        raise h.Stopped()
                    time.sleep(0.01)
                h.write_atomic(path, MP4)

            def still(self, camera_id, at, quality):
                begun.set()
                for _ in range(500):
                    if h.WORK.stop.wanted:      # as a cut connection would end it
                        raise h.ProtectError("the console stopped answering partway")
                    time.sleep(0.01)
                return JPEG

        server.session = lambda console_id: (self.console, Slow())
        start = (time.time() - 7200) // 60 * 60
        clip = {"op": "clip", "uid": f"nvr_{CAMERA}", "start": start, "end": start + 60, "quality": "low"}
        # Two requests for one minute: the second waits on the first's
        # export. Both are cancelled; neither export runs to its end, and
        # the second does not begin one of its own.
        threads = []
        for n in (1, 2):
            server.stops[n] = h.Stop()      # as admit makes them
            threads.append(threading.Thread(target=server.handle, args=(dict(clip, id=n),)))
            threads[-1].start()
            self.assertTrue(begun.wait(5))
        time.sleep(0.1)
        server.cancel({"id": "c2", "op": "cancel", "request": 2})
        server.cancel({"id": "c1", "op": "cancel", "request": 1})
        for thread in threads:
            thread.join(5)
        replies = self.replies(out)
        self.assertTrue(replies[1]["cancelled"] and replies[2]["cancelled"])
        self.assertTrue(replies["c1"]["found"] and replies["c2"]["found"])
        self.assertFalse(os.path.exists(h.timeline_clip_path(server.folder, clip["uid"], start, start + 60, "low")))
        # A still under way is ended too, and answered as cancelled.
        begun.clear()
        server.stops[3] = h.Stop()
        thread = threading.Thread(target=server.handle, args=({"id": 3, "op": "still", "uid": f"nvr_{CAMERA}",
                                                                "at": start, "quality": "low", "slot": "grid"},))
        thread.start()
        self.assertTrue(begun.wait(5))
        server.cancel({"id": "c3", "op": "cancel", "request": 3})
        thread.join(5)
        self.assertTrue(self.replies(out)[3]["cancelled"])
        # One that is not there (answered already) is said so.
        server.cancel({"id": "c4", "op": "cancel", "request": 99})
        self.assertFalse(self.replies(out)["c4"]["found"])
        self.assertEqual((server.stops, server.running_clips, server.clip_locks), ({}, {}, {}))

    def test_cancelled_means_nothing_was_kept(self):
        # A cancel that comes once the file has its name is too late: the
        # save is answered as done, never "cancelled" with the file there.
        server, out = self.timeline_server()
        folder = tempfile.mkdtemp()
        start = time.time() - 3600
        save = {"op": "save", "uid": f"nvr_{CAMERA}", "start": start, "end": start + 5, "quality": "low"}
        real = h.NewFile.publish

        def publish_then_cancel(new):
            real(new)
            server.cancel({"id": "late", "op": "cancel", "save": 1})
        try:
            with mock.patch.object(h, "saved_clips_dir", lambda: (folder, os.open(folder, os.O_RDONLY))):
                with mock.patch.object(h.NewFile, "publish", publish_then_cancel):
                    server.stops[1] = h.Stop()
                    server.handle(dict(save, id=1))
                self.assertTrue(self.replies(out)[1]["ok"], self.replies(out)[1])
                self.assertEqual(os.listdir(folder), [os.path.basename(self.replies(out)[1]["path"])])
                # One that comes just before is in time: nothing is kept.
                real_check = h.opens_as_movie

                def cancel_during_check(file):
                    server.cancel({"id": "early", "op": "cancel", "save": 2})
                    return real_check(file)
                with mock.patch.object(h, "opens_as_movie", cancel_during_check):
                    server.stops[2] = h.Stop()
                    server.handle(dict(save, id=2, start=start + 60, end=start + 65))
                self.assertTrue(self.replies(out)[2]["cancelled"])
                self.assertEqual(len(os.listdir(folder)), 1)
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    def test_a_sign_in_is_not_begun_without_time_to_finish(self):
        # With little of the request's time left the password is not
        # sent only to be cut off, which would count as a failed sign-in.
        session = h.ProtectSession(self.console, self.config)
        with self.assertRaisesRegex(h.ProtectError, "too slow"):
            session.open("/events", deadline=h.LOGIN_NEEDS - 1)
        self.assertEqual(FakeConsole.logins, 0)
        self.assertIsNone(session.login_error)
        self.assertNotIn("nvr", h.load_sessions())
        conn, _ = session.open("/events", deadline=60)
        conn.finish()
        self.assertEqual(FakeConsole.logins, 1)

    def test_a_stop_cuts_every_connection_of_its_request(self):
        stop = h.Stop()
        conns = [mock.Mock() for _ in range(3)]
        for conn in conns[:2]:
            stop.watch(conn)
        stop.now("superseded")
        stop.now("cancelled")       # the first reason stays
        stop.watch(conns[2])        # one made after: cut at once
        self.assertEqual([conn.cut.call_count for conn in conns], [2, 2, 1])
        self.assertEqual(stop.why, "superseded")
        # The thread's Stop is used by the requests it makes on the way,
        # but never by a sign-in.
        h.WORK.stop = stop
        try:
            with self.assertRaises(h.Stopped):
                h.ProtectSession(self.console, self.config).thumbnail("ev1")
        finally:
            h.WORK.stop = None
        self.assertEqual(FakeConsole.logins, 1)
        self.assertNotIn(("GET", "/proxy/protect/api/events/ev1/thumbnail"), FakeConsole.log)

    def test_one_time_for_an_export_whatever_happens_on_the_way(self):
        # A saved session turned down: signed in anew and tried again
        # with what is left of the time, not the whole of it again.
        session = h.ProtectSession(self.console, self.config)
        clock, given = [1000.0], []

        def send(method, path, **kwargs):
            given.append((path.rsplit("/", 1)[-1], kwargs.get("deadline")))
            clock[0] += 100
            if path.endswith("/login"):
                return mock.Mock(), mock.Mock(status=200, headers=mock.Mock(
                    get_all=lambda name: [f"TOKEN={jwt(time.time() + 7200)}"], get=lambda name: ""),
                    read1=lambda n: b"", length=0)
            return mock.Mock(), mock.Mock(status=401 if len(given) == 1 else 200)
        session.session = {"token": "old", "expires": time.time() + 7200}
        with mock.patch.object(session, "_send", send), mock.patch.object(h.time, "monotonic", lambda: clock[0]):
            session.open("/video/export", deadline=300)
        self.assertEqual(given, [("export", 300.0), ("login", 60.0), ("export", 100.0)])

    def test_the_lanes_are_answered_within_a_time(self):
        calls = []

        class Slow:
            def recording_modes(self):
                return {}

            def events(self, camera_id, since, until, motion=False, limit=100):
                calls.append(camera_id)
                time.sleep(0.3)
                return []
        uids = [f"nvr_cam{n}" for n in range(12)]
        started = time.monotonic()
        index = h.timeline_index(self.config, uids, session_for=lambda console: Slow(), seconds=0.4)["cameras"]
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(len(index), 12)
        self.assertLess(len(calls), 12)
        self.assertIn("too slow", next(v["error"] for v in index.values() if v.get("error")))

    def test_the_helpers_own_files_are_read_within_a_size(self):
        with mock.patch.object(h, "OWN_FILE_MAX", 20):
            self.assertEqual(h.load_json(io.StringIO('{"a": 1}')), {"a": 1})
            with self.assertRaises(ValueError):
                h.load_json(io.StringIO('{"a": "' + "x" * 50 + '"}'))

    def test_a_save_that_ends_early_or_loses_its_console_leaves_nothing_behind(self):
        server, out = self.timeline_server()
        start = time.time() - 3600
        bad = {"op": "save", "uid": f"nvr_{CAMERA}", "start": start, "end": start + 99999, "quality": "low"}
        server.serve([json.dumps(dict(bad, id=1)), json.dumps(dict(bad, id=2, quality="nonsense"))], wait=True)
        self.assertFalse(self.replies(out)[1]["ok"] or self.replies(out)[2]["ok"])
        self.assertEqual(server.stops, {})
        # A console removed while its requests wait: they are answered.
        server, out = self.timeline_server()
        go = threading.Event()
        server.handle = lambda request: go.wait(5)
        with mock.patch.dict(h.TIMELINE_WORKERS, {"save": 1}):
            server.admit(dict(bad, id="a"))
            server.admit(dict(bad, id="b"))
            os.remove(h.CONFIG_PATH)
            server.refresh_config()
            go.set()
        self.assertIn("no longer set up", self.replies(out)["b"]["error"])
        self.assertNotIn("b", server.stops)
        self.assertEqual(server.pools, {})

    def test_a_failed_sign_in_is_held_back_when_nothing_can_be_written(self):
        # The runtime directory full: the failure is kept on disk instead,
        # and in the process, so the password still is not sent again.
        FakeConsole.login_status = 500
        real = h.write_json

        def full(path, value):
            if path == h.SESSIONS_PATH:
                raise OSError(28, "No space left on device", path)
            return real(path, value)
        with mock.patch.object(h, "write_json", full):
            for _ in range(3):
                with self.assertRaises(h.ProtectError):
                    h.ProtectSession(self.console, self.config).thumbnail("ev1")
            self.assertEqual(FakeConsole.logins, 1)
            self.assertIn("until", h.load_rejected()["nvr"])
            # A long-lived timeline keeps its failed session for the wait.
            server, out = self.timeline_server()
            with mock.patch.object(h, "set_rejected", side_effect=OSError(28, "full")), \
                    mock.patch.object(h, "load_rejected", return_value={}):
                first = server.session("nvr")[1]
                with self.assertRaises(h.ProtectError):
                    first.thumbnail("ev1")
                server.sessions["nvr"] = (first, time.monotonic() - 120)   # made two minutes ago
                self.assertIs(server.session("nvr")[1], first)
        self.assertEqual(FakeConsole.logins, 2)

    def test_an_export_has_time_in_step_with_its_length(self):
        self.assertEqual(h.clip_deadline(60), 300)
        self.assertEqual(h.clip_deadline(5), 120)
        self.assertEqual(h.clip_deadline(3600), h.CLIP_DEADLINE)

    def test_an_answer_too_long_for_the_window_is_not_sent(self):
        server, out = self.timeline_server()
        with mock.patch.object(h, "TIMELINE_REPLY", 200):
            server.reply(1, ok=True, cameras={"x": "y" * 500})
        self.assertEqual(self.replies(out)[1], {"ok": False, "error": "the answer was too long", "id": 1})

    def test_logout_ends_the_session_on_the_console(self):
        h.recordings_for(self.config, f"nvr_{CAMERA}")
        self.assertEqual(len(FakeConsole.valid), 1)
        h.save_config(self.config)
        with mock.patch.object(h, "poll_cameras"), mock.patch("sys.stdout", new_callable=io.StringIO):
            h.cmd_logout(argparse.Namespace(console="nvr"))
        self.assertIn(("POST", "/api/auth/logout"), FakeConsole.log)
        self.assertEqual(FakeConsole.valid, set())
        self.assertNotIn("nvr", h.load_sessions())
        os.remove(h.CONFIG_PATH)

    def test_a_mistyped_new_login_keeps_the_saved_logins_failure(self):
        FakeConsole.password = "changed"
        h.recordings_for(self.config, f"nvr_{CAMERA}")       # saved login rejected: 1
        h.save_config(self.config)
        with mock.patch.object(h.sys, "stdin", io.StringIO("viewer\ntypo\n")):
            with self.assertRaises(h.LoginRejected):
                h.cmd_login(argparse.Namespace(console="nvr", stdin=True, json=True))   # 2
        # The saved (rejected) login is still not retried behind the user's back.
        result = h.recordings_for(h.load_config(), f"nvr_{CAMERA}")
        self.assertTrue(result["needsLogin"])
        self.assertEqual(FakeConsole.logins, 2)
        os.remove(h.CONFIG_PATH)

    def test_a_failure_from_the_future_does_not_block(self):
        h.write_json(h.SESSIONS_PATH, {"nvr": {"failed": time.time() + 3600, "error": "x", "rejected": False}})
        self.assertEqual(len(h.recordings_for(self.config, f"nvr_{CAMERA}")["events"]), 2)

    def test_reads_are_bounded_in_time_and_must_be_whole(self):
        session = h.ProtectSession(self.console, self.config)
        started = time.monotonic()
        conn, response = session._send("GET", "/slow", deadline=1)
        with self.assertRaises(h.ProtectError):
            h.read_body(response, 1 << 20)
        conn.finish()
        self.assertLess(time.monotonic() - started, 3)
        conn, response = session._send("GET", "/short")
        with self.assertRaisesRegex(h.ProtectError, "partway|mid-answer"):
            h.read_body(response, 1 << 20)
        conn.finish()

    def test_clip_output_is_private_and_never_follows_a_link(self):
        start = time.time() - 60
        h.save_config(self.config)
        target = os.path.join(tempfile.mkdtemp(), "door.mp4")
        args = argparse.Namespace(camera=f"nvr_{CAMERA}", start=start, end=start + 12, quality="low",
                                  output=target, play=False, title=None, sound="on", json=False)
        with mock.patch("sys.stdout", new_callable=io.StringIO):
            h.cmd_clip(args)
        self.assertEqual(os.stat(target).st_mode & 0o777, 0o600)
        victim = target + ".victim"
        open(victim, "w").close()
        link = target + ".link"
        os.symlink(victim, link)
        args.output = link
        with mock.patch("sys.stdout", new_callable=io.StringIO):
            h.cmd_clip(args)
        # The link is replaced by a new private file; what it pointed at is untouched.
        self.assertEqual(os.path.getsize(victim), 0)
        self.assertFalse(os.path.islink(link))
        self.assertEqual(os.stat(link).st_mode & 0o777, 0o600)
        # An existing looser file, or another link to it, keeps nothing.
        os.chmod(target, 0o666)
        other = target + ".hardlink"
        os.link(target, other)
        with mock.patch("sys.stdout", new_callable=io.StringIO):
            h.cmd_clip(argparse.Namespace(**dict(vars(args), output=target)))
        self.assertEqual(os.stat(target).st_mode & 0o777, 0o600)
        self.assertNotEqual(os.stat(target).st_ino, os.stat(other).st_ino)
        os.remove(h.CONFIG_PATH)

    def test_an_output_named_by_the_user_follows_the_rules_for_saved_clips(self):
        # --output is a destination like any other: a folder others can
        # write in is refused, and the path told is the file written.
        start = time.time() - 60
        h.save_config(self.config)
        base = os.path.realpath(tempfile.mkdtemp())
        shared = os.path.join(base, "shared")
        os.mkdir(shared)
        os.chmod(shared, 0o777)
        args = argparse.Namespace(camera=f"nvr_{CAMERA}", start=start, end=start + 12, quality="low",
                                  output=os.path.join(shared, "door.mp4"), play=False, title=None, sound="on",
                                  json=False)
        try:
            with self.assertRaisesRegex(h.ProtectError, "others may write there"):
                h.cmd_clip(args)
            self.assertEqual(os.listdir(shared), [])
            # Under a folder where others may rename things: refused too,
            # and the folder asked for is not made first.
            args.output = os.path.join(shared, "mine", "door.mp4")
            with self.assertRaisesRegex(h.ProtectError, "others may rename things in " + re.escape(shared)):
                h.cmd_clip(args)
            self.assertEqual(os.listdir(shared), [])
            # A folder of one's own, reached through one's own link: the
            # real path is what is told.
            os.mkdir(os.path.join(base, "own"))
            os.symlink("own", os.path.join(base, "link"))
            args.output = os.path.join(base, "link", "new", "door.mp4")
            # No folder is made for a path that was typed.
            with self.assertRaisesRegex(h.ProtectError, "there is no folder " + re.escape(os.path.join(base, "own", "new"))):
                h.cmd_clip(args)
            self.assertEqual(os.listdir(os.path.join(base, "own")), [])
            os.mkdir(os.path.join(base, "own", "new"))
            with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                h.cmd_clip(args)
            self.assertEqual(out.getvalue().strip(), os.path.join(base, "own", "new", "door.mp4"))
            with open(out.getvalue().strip(), "rb") as handle:
                self.assertEqual(handle.read(), MP4)
            # A snapshot's output goes the same way.
            with self.assertRaisesRegex(h.ProtectError, "others may write there"):
                h.write_private(os.path.join(shared, "a.jpg"), data=JPEG)
            self.assertEqual(h.write_private(os.path.join(base, "own", "a.jpg"), data=JPEG),
                             os.path.join(base, "own", "a.jpg"))
        finally:
            shutil.rmtree(base, ignore_errors=True)
            os.remove(h.CONFIG_PATH)

    def test_a_helper_running_during_logout_leaves_no_session_behind(self):
        h.recordings_for(self.config, f"nvr_{CAMERA}")
        straggler = h.ProtectSession(dict(self.console), self.config)   # started before logout
        with mock.patch.object(h, "poll_cameras"), mock.patch("sys.stdout", new_callable=io.StringIO):
            h.cmd_logout(argparse.Namespace(console="nvr"))
        with self.assertRaises(h.ProtectError):
            straggler.events(CAMERA, time.time() - 3600, time.time())   # re-signs in, then sees the logout
        self.assertNotIn("nvr", h.load_sessions())
        self.assertEqual(FakeConsole.valid, set())      # every token signed out on the console

    def test_no_login_asks_for_one(self):
        del self.console["loginUser"]
        result = h.recordings_for(self.config, f"nvr_{CAMERA}")
        self.assertTrue(result["needsLogin"])
        self.assertEqual(FakeConsole.log, [])

    def test_a_rejected_login_keeps_the_working_one(self):
        h.recordings_for(self.config, f"nvr_{CAMERA}")
        session_before = h.load_sessions()["nvr"]
        h.save_config(self.config)
        args = argparse.Namespace(console="nvr", stdin=True, json=True)
        with mock.patch.object(h.sys, "stdin", io.StringIO("norole\nright\n")):
            with self.assertRaisesRegex(h.ProtectError, "may not view recordings"):
                h.cmd_login(args)
        # The working account keeps its session: no new sign-in needed.
        self.assertEqual(h.load_sessions()["nvr"], session_before)
        config = h.load_config()
        self.assertEqual(config["consoles"][0]["loginUser"], "viewer")
        self.assertEqual(len(h.recordings_for(config, f"nvr_{CAMERA}")["events"]), 2)
        os.remove(h.CONFIG_PATH)

    def test_clip_export_and_cache(self):
        start = time.time() - 60
        clip = h.fetch_clip(self.config, f"nvr_{CAMERA}", start, start + 12, "medium")
        query = self.server.last_export
        self.assertEqual(query["channel"], ["1"])
        self.assertEqual(int(query["start"][0]), int((start - h.CLIP_PAD) * 1000))
        with open(clip["path"], "rb") as handle:
            self.assertEqual(handle.read(), MP4)
        self.assertEqual(os.stat(clip["path"]).st_mode & 0o777, 0o600)
        exports = sum(1 for _, p in FakeConsole.log if p.endswith("/export"))
        h.fetch_clip(self.config, f"nvr_{CAMERA}", start, start + 12, "medium")
        self.assertEqual(sum(1 for _, p in FakeConsole.log if p.endswith("/export")), exports)

    def test_clip_times_can_come_from_the_environment(self):
        # The panel keeps event times off the command line.
        start = time.time() - 60
        h.save_config(self.config)
        args = argparse.Namespace(camera=f"nvr_{CAMERA}", start=None, end=None, quality="low",
                                  output=None, play=False, title=None, sound="on", json=True)
        event = json.dumps({"start": start, "end": start + 12})
        with mock.patch.dict(os.environ, {"ELD_UNIFI_PROTECT_EVENT": event}), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            h.cmd_clip(args)
        self.assertEqual(json.loads(out.getvalue())["start"], start - h.CLIP_PAD)
        self.assertEqual(int(self.server.last_export["start"][0]), int((start - h.CLIP_PAD) * 1000))
        args.start = None
        with mock.patch.dict(os.environ, {"ELD_UNIFI_PROTECT_EVENT": "nonsense"}):
            with self.assertRaisesRegex(h.ProtectError, "--start"):
                h.cmd_clip(args)
        os.remove(h.CONFIG_PATH)

    def test_an_error_page_is_not_saved_as_a_clip(self):
        start = time.time() - 60
        with self.assertRaisesRegex(h.ProtectError, "no video"):
            h.fetch_clip(self.config, "nvr_empty", start, start + 5, "low")
        self.assertEqual([n for n in os.listdir(h.CLIPS_DIR)], [])

    # ---- timeline ----

    def test_timeline_index_says_where_footage_is(self):
        other = {"id": "gw", "name": "Gateway", "host": "127.0.0.1:1", "certSha256": self.pin, "apiKey": "k"}
        config = {"consoles": [self.console, other]}
        uids = [f"nvr_{CAMERA}", "nvr_cam2", "nvr_cam3", "nvr_cam4", "nvr_cam5", "nvr_unknown", "gw_cam9",
                "nowhere_cam1", "nvr_../etc"]
        index = h.timeline_index(config, uids)["cameras"]
        self.assertEqual({uid: c.get("coverage") for uid, c in index.items()},
                         {f"nvr_{CAMERA}": "always", "nvr_cam2": "events", "nvr_cam3": "never",
                          "nvr_cam4": "unknown", "nvr_cam5": "unknown", "nvr_unknown": "unknown",
                          "gw_cam9": None})
        self.assertAlmostEqual(index[f"nvr_{CAMERA}"]["from"], time.time() - 86400 * 30, delta=5)
        self.assertIsNone(index["nvr_cam2"]["from"])
        # Motion too: on a camera that records detections only, it is footage.
        self.assertIn("motion", self.server.last_query["types"])
        self.assertEqual([e["kind"] for e in index[f"nvr_{CAMERA}"]["events"]], ["vehicle", "ring"])
        self.assertEqual(set(index[f"nvr_{CAMERA}"]["events"][0]), {"kind", "start", "end"})
        # No sign-in on that console: said so, and nothing asked of it.
        self.assertTrue(index["gw_cam9"]["needsLogin"])
        self.assertEqual(index["gw_cam9"]["console"], "gw")

    def test_timeline_index_with_a_rejected_login(self):
        FakeConsole.password = "changed"
        index = h.timeline_index(self.config, [f"nvr_{CAMERA}"])["cameras"]
        self.assertTrue(index[f"nvr_{CAMERA}"]["needsLogin"])
        self.assertIn("rejected", index[f"nvr_{CAMERA}"]["loginError"])
        self.assertEqual(FakeConsole.logins, 1)

    def timeline_server(self):
        out = io.StringIO()
        return h.TimelineServer(self.config, out), out

    def replies(self, out):
        return {r["id"]: r for r in map(json.loads, out.getvalue().splitlines())}

    def test_timeline_stills(self):
        server, out = self.timeline_server()
        at = time.time() - 3600
        paths = []
        for n in range(4):
            server.handle({"id": n, "op": "still", "uid": f"nvr_{CAMERA}", "at": at + n,
                           "quality": "low", "slot": "grid"})
            paths.append(self.replies(out)[n]["path"])
        self.assertEqual(self.server.last_still["channel"], ["2"])
        self.assertEqual(int(self.server.last_still["ts"][0]), int((at + 3) * 1000))
        # A new file each time (the window swaps pictures); only the last two stay.
        self.assertEqual(len(set(paths)), 4)
        self.assertEqual([os.path.exists(p) for p in paths], [False, False, True, True])
        with open(paths[-1], "rb") as handle:
            self.assertEqual(handle.read(), JPEG)
        self.assertEqual(os.stat(paths[-1]).st_mode & 0o777, 0o600)
        self.assertTrue(paths[-1].startswith(h.TIMELINE_DIR + os.sep))
        server.handle({"id": "gone", "op": "still", "uid": "nvr_gone", "at": at, "quality": "low", "slot": "grid"})
        self.assertTrue(self.replies(out)["gone"]["noFootage"])
        for bad in ({"slot": "../x"}, {"quality": "best"}, {"at": "soon"}, {"at": float("nan")},
                    {"at": True}, {"uid": "nvr_../etc"}, {"uid": None}):
            request = dict({"id": "bad", "op": "still", "uid": f"nvr_{CAMERA}", "at": at,
                            "quality": "low", "slot": "grid"}, **bad)
            server.handle(request)
            reply = self.replies(out)["bad"]
            self.assertFalse(reply["ok"], bad)
            self.assertNotIn("noFootage", reply, bad)

    def test_timeline_clips(self):
        server, out = self.timeline_server()
        start = (time.time() - 3600) // 60 * 60
        request = {"id": 1, "op": "clip", "uid": f"nvr_{CAMERA}", "start": start, "end": start + 60,
                   "quality": "low"}
        server.handle(request)
        reply = self.replies(out)[1]
        self.assertEqual((reply["ok"], reply["start"], reply["end"]), (True, start, start + 60))
        self.assertEqual(self.server.last_export["channel"], ["2"])
        self.assertEqual(int(self.server.last_export["start"][0]), int(start * 1000))
        with open(reply["path"], "rb") as handle:
            self.assertEqual(handle.read(), MP4)
        self.assertEqual(os.stat(reply["path"]).st_mode & 0o777, 0o600)
        # The same minute again (played, and fetched ahead): one export.
        exports = sum(1 for _, p in FakeConsole.log if p.endswith("/export"))
        server.handle(dict(request, id=2))
        self.assertEqual(self.replies(out)[2]["path"], reply["path"])
        self.assertEqual(sum(1 for _, p in FakeConsole.log if p.endswith("/export")), exports)
        # No footage is an answer of its own, whichever way the console says it.
        for camera in ("gone", "empty"):
            server.handle(dict(request, id=camera, uid=f"nvr_{camera}"))
            self.assertTrue(self.replies(out)[camera]["noFootage"], camera)
        server.handle(dict(request, id="future", start=time.time() + 600, end=time.time() + 660))
        self.assertTrue(self.replies(out)["future"]["noFootage"])
        for bad in ({"end": start}, {"end": start + 86400}, {"quality": "best"}, {"start": "x"}):
            server.handle(dict(request, id="bad", **bad))
            self.assertFalse(self.replies(out)["bad"]["ok"], bad)
            self.assertNotIn("noFootage", self.replies(out)["bad"], bad)
        self.assertEqual(sorted(os.listdir(os.path.join(server.folder, "clips"))),
                         [os.path.basename(reply["path"])])
        self.assertTrue(server.folder.startswith(h.TIMELINE_DIR + os.sep))
        for folder in (server.folder, os.path.join(server.folder, "clips")):
            self.assertEqual(os.stat(folder).st_mode & 0o777, 0o700)
        self.assertEqual(server.clip_locks, {})
        # Only where footage was asked for does "not found" mean there is none.
        with self.assertRaises(h.NotFound) as raised:
            server.session("nvr")[1].get("/nowhere")
        self.assertNotIsInstance(raised.exception, h.NoFootage)

    def test_timeline_saves_a_stretch_to_the_videos_folder(self):
        server, out = self.timeline_server()
        start = time.time() - 3600
        request = {"id": 1, "op": "save", "uid": f"nvr_{CAMERA}", "start": start, "end": start + 45,
                   "quality": "high"}
        server.handle(request)
        reply = self.replies(out)[1]
        self.assertTrue(reply["ok"], reply)
        folder = os.path.join(helpers.VIDEOS, "UniFi Protect")
        self.assertEqual(os.path.dirname(reply["path"]), folder)
        self.assertEqual(self.server.last_export["channel"], ["0"])
        self.assertEqual(int(self.server.last_export["end"][0]), int((start + 45) * 1000))
        with open(reply["path"], "rb") as handle:
            self.assertEqual(handle.read(), MP4)
        self.assertEqual(os.stat(reply["path"]).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(folder).st_mode & 0o777, 0o700)
        # The same stretch again is a second file, not the first written over.
        server.handle(dict(request, id=2))
        again = self.replies(out)[2]["path"]
        self.assertNotEqual(again, reply["path"])
        self.assertTrue(os.path.exists(reply["path"]) and os.path.exists(again))
        # Nothing is left behind by a save that fails.
        before = sorted(os.listdir(folder))
        for camera in ("gone", "empty"):
            server.handle(dict(request, id=camera, uid=f"nvr_{camera}"))
            self.assertTrue(self.replies(out)[camera]["noFootage"], camera)
        for bad in ({"end": start}, {"end": start + 601}, {"quality": "best"}, {"start": "x"},
                    {"uid": "nvr_../etc"}, {"start": time.time() + 5, "end": time.time() + 50}):
            server.handle(dict(request, id="bad", **bad))
            self.assertFalse(self.replies(out)["bad"]["ok"], bad)
        self.assertEqual(sorted(os.listdir(folder)), before)

    def test_clips_being_fetched_share_one_budget_of_memory(self):
        # A console decides how much it sends, and six clips are fetched
        # at once into RAM: together they may take only so much.
        server, out = self.timeline_server()
        gate, taken = threading.Event(), []

        class Greedy:
            def export(self, camera_id, start, end, quality, path, limit=None, spend=None, deadline=None,
                       dir_fd=None, stop=None, others=None):
                taken.append(limit)
                spend(40)
                gate.wait(5)
                spend(40)
                h.write_atomic(path, MP4)

        server.session = lambda console_id: (self.console, Greedy())
        start = (time.time() - 7200) // 60 * 60
        with mock.patch.object(h, "TIMELINE_FETCHING_MAX_BYTES", 200), \
                mock.patch.object(h, "TIMELINE_FETCH_ROOM", 40):
            threads = [threading.Thread(target=server.handle, args=({
                "id": n, "op": "clip", "uid": f"nvr_{CAMERA}", "start": start + 60 * n,
                "end": start + 60 * n + 60, "quality": "low"},)) for n in range(4)]
            for thread in threads:
                thread.start()
            time.sleep(0.2)
            self.assertEqual(server.fetching, 160)
            gate.set()
            for thread in threads:
                thread.join()
        replies = self.replies(out)
        # 4 x 40 fit; the second 40s do not all (one that fails gives its
        # share back, so how many get through depends on their order).
        results = [r["ok"] for r in replies.values()]
        self.assertIn(False, results)
        self.assertIn(True, results)
        self.assertTrue(all("at once" in r["error"] for r in replies.values() if not r["ok"]))
        # Marked as worth asking again: the window does, in a moment.
        self.assertTrue(all(r.get("busy") for r in replies.values() if not r["ok"]))
        self.assertEqual(server.fetching, 0)
        # One clip may take a console's whole share of the budget, no more.
        self.assertEqual(taken, [h.TIMELINE_FETCH_SHARE_MIN] * 4)
        self.assertEqual(server.fetching_of, {})
        # With no room left, the console is not even asked.
        server.fetching = 190
        with mock.patch.object(h, "TIMELINE_FETCHING_MAX_BYTES", 200), \
                mock.patch.object(h, "TIMELINE_FETCH_ROOM", 40):
            server.handle({"id": "full", "op": "clip", "uid": f"nvr_{CAMERA}", "start": start + 600,
                           "end": start + 660, "quality": "low"})
        self.assertTrue(self.replies(out)["full"]["busy"])
        self.assertEqual(len(taken), 4)
        server.fetching = 0

    def test_a_clip_is_written_to_a_new_file_never_through_a_link(self):
        session = h.ProtectSession(self.console, self.config)
        folder = tempfile.mkdtemp()
        target = os.path.join(folder, "clip.mp4")
        victim = os.path.join(folder, "victim")
        with open(victim, "w") as handle:
            handle.write("keep")
        start = time.time() - 600
        with mock.patch.object(h.secrets, "token_hex", return_value="00000000"):
            os.symlink(victim, f"{target}.{os.getpid()}.00000000.part")
            with self.assertRaisesRegex(h.ProtectError, "cannot save"):
                session.export(CAMERA, start, start + 5, "low", target)
        with open(victim) as handle:
            self.assertEqual(handle.read(), "keep")
        self.assertFalse(os.path.exists(target))

    def test_saved_clips_go_only_to_a_folder_of_ones_own(self):
        server, out = self.timeline_server()
        folder = os.path.join(helpers.VIDEOS, "UniFi Protect")
        shutil.rmtree(folder, ignore_errors=True)
        elsewhere = tempfile.mkdtemp()
        os.makedirs(helpers.VIDEOS, exist_ok=True)
        os.symlink(elsewhere, folder)
        start = time.time() - 3600
        request = {"id": 1, "op": "save", "uid": f"nvr_{CAMERA}", "start": start, "end": start + 5,
                   "quality": "low"}
        real_fstat = os.fstat

        def someone_elses(fd):
            info = real_fstat(fd)
            if stat.S_ISLNK(info.st_mode):
                return mock.Mock(st_mode=info.st_mode, st_uid=info.st_uid + 1)
            return info
        try:
            # A link someone else put there would choose where clips go:
            # refused, and nothing is written through it.
            with mock.patch.object(h.os, "fstat", someone_elses):
                server.handle(request)
            reply = self.replies(out)[1]
            self.assertFalse(reply["ok"])
            self.assertIn("link", reply["error"])
            self.assertEqual(os.listdir(elsewhere), [])
            # The user's own link is theirs to make: followed, and the
            # path told is the real folder, with no link in it.
            server.handle(dict(request, id=2))
            reply = self.replies(out)[2]
            self.assertTrue(reply["ok"], reply)
            self.assertEqual(os.path.dirname(reply["path"]), os.path.realpath(elsewhere))
            self.assertEqual(os.listdir(elsewhere), [os.path.basename(reply["path"])])
        finally:
            os.remove(folder)
            shutil.rmtree(elsewhere, ignore_errors=True)

    def test_half_written_saves_are_cleared_away(self):
        server, out = self.timeline_server()
        folder, folder_fd = h.saved_clips_dir()
        os.close(folder_fd)
        mine = os.path.join(folder, f"Door 2026-11-20 17.04.10.mp4.{os.getpid()}.0a1b2c3d.part")
        other = os.path.join(folder, "Door 2026-11-20 17.04.10.mp4.4194999.0a1b2c3d.part")
        old = os.path.join(folder, "Gate 2026-11-19 09.00.00.mp4.4194998.ffffffff.part")
        kept = [os.path.join(folder, name) for name in ("Door 2026-11-20 17.04.10.mp4", "notes.part",
                                                        "holiday.mp4.12.part")]
        for path in [mine, other, old] + kept:
            with open(path, "w") as handle:
                handle.write("x")
        os.utime(old, (time.time() - 3600, time.time() - 3600))
        try:
            # As the window closes: this server's own unfinished save goes.
            server.saved_to = folder
            server.cleanup()
            self.assertFalse(os.path.exists(mine))
            self.assertTrue(os.path.exists(other) and os.path.exists(old))
            # At the next save: those long abandoned go too; another
            # window's save under way, and anything not ours, stays.
            start = time.time() - 3600
            server.handle({"id": 1, "op": "save", "uid": f"nvr_{CAMERA}", "start": start, "end": start + 5,
                           "quality": "low"})
            self.assertTrue(self.replies(out)[1]["ok"])
            self.assertFalse(os.path.exists(old))
            self.assertTrue(all(os.path.exists(path) for path in [other] + kept))
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    def test_a_removed_console_is_gone_from_an_open_timeline(self):
        h.save_config(self.config)
        server, out = self.timeline_server()
        server.config_stamp = server.stamp()
        console, _ = server.session("nvr")
        self.assertEqual(console["id"], "nvr")
        # The last console removed: the config file goes with it.
        os.remove(h.CONFIG_PATH)
        with self.assertRaisesRegex(h.ProtectError, "no such console"):
            server.session("nvr")
        self.assertEqual(server.sessions, {})
        self.assertEqual(server.config, {"consoles": []})

    def test_a_console_added_back_is_found_by_an_open_timeline(self):
        h.save_config(self.config)
        server, out = self.timeline_server()
        os.remove(h.CONFIG_PATH)
        request = {"op": "still", "uid": f"nvr_{CAMERA}", "at": time.time() - 3600, "quality": "low",
                   "slot": "grid"}
        server.handle(dict(request, id=1))
        self.assertFalse(self.replies(out)[1]["ok"])
        self.assertEqual(server.config, {"consoles": []})
        # Requests name cameras, and those are looked up in the config:
        # it has to be read again before that, not only when signing in.
        h.save_config(self.config)
        server.session = lambda console_id: (self.console, mock.Mock(spec=["still"], still=lambda *a: JPEG))
        server.handle(dict(request, id=2))
        self.assertTrue(self.replies(out)[2]["ok"], self.replies(out)[2])
        self.assertEqual([c["id"] for c in server.config["consoles"]], ["nvr"])

    def test_a_clip_too_large_says_what_fits_the_request(self):
        server, out = self.timeline_server()

        class Huge:
            def export(self, camera_id, start, end, quality, path, limit=None, spend=None, deadline=None,
                       dir_fd=None, stop=None, others=None):
                raise h.ClipTooLarge("the clip is too large to keep in memory; try a lower quality")

        server.session = lambda console_id: (self.console, Huge())
        start = (time.time() - 7200) // 60 * 60
        request = {"uid": f"nvr_{CAMERA}", "start": start, "end": start + 60, "quality": "low"}
        folder = tempfile.mkdtemp()
        with mock.patch.object(h, "saved_clips_dir", lambda: (folder, os.open(folder, os.O_RDONLY))):
            server.handle(dict(request, id="clip", op="clip"))
            server.handle(dict(request, id="save", op="save"))
        replies = self.replies(out)
        self.assertIn("lower quality", replies["clip"]["error"])
        self.assertIn("shorter stretch", replies["save"]["error"])
        shutil.rmtree(folder, ignore_errors=True)

    def test_saved_clips_need_a_folder_nobody_else_can_swap(self):
        folder = os.path.join(helpers.VIDEOS, "UniFi Protect")
        shutil.rmtree(folder, ignore_errors=True)
        os.makedirs(helpers.VIDEOS, exist_ok=True)

        def opened():
            path, fd = h.saved_clips_dir()
            os.close(fd)
            return path
        try:
            # Anyone, or a group, may rename things in the folder above:
            # refused...
            for mode in (0o777, 0o775):
                os.chmod(helpers.VIDEOS, mode)
                with self.assertRaisesRegex(h.ProtectError, "others may rename"):
                    h.saved_clips_dir()
            # ...unless it is sticky, like /tmp, where only one's own can be.
            os.chmod(helpers.VIDEOS, 0o1777)
            self.assertEqual(opened(), folder)
            os.chmod(helpers.VIDEOS, 0o755)
            # The folder itself: nobody but its owner may write in it.
            for mode in (0o777, 0o775, 0o770):
                os.chmod(folder, mode)
                with self.assertRaisesRegex(h.ProtectError, "others may write"):
                    h.saved_clips_dir()
            os.chmod(folder, 0o755)
            self.assertEqual(opened(), folder)
        finally:
            os.chmod(helpers.VIDEOS, 0o755)
            shutil.rmtree(folder, ignore_errors=True)

    def test_saved_clips_are_told_of_by_a_path_nobody_else_can_change(self):
        # The path the user is told must keep meaning the folder written
        # to: every folder on the way to it is checked, not only the last.
        folder = os.path.join(helpers.VIDEOS, "UniFi Protect")
        shutil.rmtree(folder, ignore_errors=True)
        os.makedirs(helpers.VIDEOS, exist_ok=True)
        above = os.path.dirname(helpers.VIDEOS)
        mode = stat.S_IMODE(os.stat(above).st_mode)
        elsewhere = tempfile.mkdtemp()
        link = os.path.join(elsewhere, "videos")
        try:
            # A folder higher up where a group may rename things: refused.
            os.chmod(above, 0o775)
            with self.assertRaisesRegex(h.ProtectError, "others may rename things in " + re.escape(above)):
                h.saved_clips_dir()
            os.chmod(above, mode)
            # A videos folder that is a link: the real path is what is
            # opened and told of.
            os.symlink(helpers.VIDEOS, link)
            with mock.patch.object(h, "videos_dir", return_value=link):
                path, fd = h.saved_clips_dir()
            os.close(fd)
            self.assertEqual(path, os.path.join(os.path.realpath(helpers.VIDEOS), "UniFi Protect"))
            # Nothing is made before the folder it would be made in has
            # been checked: refused means nothing was left behind either.
            shutil.rmtree(folder, ignore_errors=True)
            os.chmod(helpers.VIDEOS, 0o777)
            with self.assertRaisesRegex(h.ProtectError, "others may rename things in " + re.escape(helpers.VIDEOS)):
                h.saved_clips_dir()
            self.assertFalse(os.path.lexists(folder))
            os.chmod(helpers.VIDEOS, 0o755)
            # A link that points up and back down is walked, never taken
            # on its word; one that leads through a folder others can
            # write in is refused like any other way there.
            loose = os.path.join(elsewhere, "loose")
            os.mkdir(loose)
            os.chmod(loose, 0o777)
            os.mkdir(os.path.join(loose, "inner"))
            for target, fine in ((os.path.join("..", os.path.basename(elsewhere), "videos"), True),
                                 (os.path.join(loose, "inner"), False)):
                hop = os.path.join(elsewhere, "hop")
                os.symlink(target, hop)
                with mock.patch.object(h, "videos_dir", return_value=hop):
                    if fine:
                        path, fd = h.saved_clips_dir()
                        os.close(fd)
                        self.assertEqual(path, os.path.join(os.path.realpath(helpers.VIDEOS), "UniFi Protect"))
                    else:
                        with self.assertRaisesRegex(h.ProtectError, "others may rename things in "
                                                    + re.escape(os.path.realpath(loose))):
                            h.saved_clips_dir()
                os.remove(hop)
            # Links without end are given up on.
            os.symlink("round", os.path.join(elsewhere, "round"))
            with mock.patch.object(h, "videos_dir", return_value=os.path.join(elsewhere, "round")):
                with self.assertRaisesRegex(h.ProtectError, "is a link"):
                    h.saved_clips_dir()
        finally:
            os.chmod(above, mode)
            shutil.rmtree(elsewhere, ignore_errors=True)
            shutil.rmtree(folder, ignore_errors=True)

    def test_a_saved_clip_goes_to_the_folder_that_was_checked(self):
        # The folder is renamed away while the console is still sending,
        # and another put under its name: the clip is in the one that was
        # opened, and nothing is written by the name.
        server, out = self.timeline_server()
        folder = os.path.join(helpers.VIDEOS, "UniFi Protect")
        aside = folder + " moved"
        for path in (folder, aside):
            shutil.rmtree(path, ignore_errors=True)
        real = h.NewFile.publish

        def swap(new):
            os.rename(folder, aside)
            os.mkdir(folder)
            real(new)
        start = time.time() - 3600
        try:
            with mock.patch.object(h.NewFile, "publish", swap):
                server.handle({"id": 1, "op": "save", "uid": f"nvr_{CAMERA}", "start": start,
                               "end": start + 5, "quality": "low"})
            self.assertTrue(self.replies(out)[1]["ok"], self.replies(out)[1])
            self.assertEqual(os.listdir(folder), [])
            self.assertEqual([name.endswith(".mp4") for name in os.listdir(aside)], [True])
        finally:
            for path in (folder, aside):
                shutil.rmtree(path, ignore_errors=True)

    def test_a_clip_is_the_file_that_was_written(self):
        folder = tempfile.mkdtemp()
        target = os.path.join(folder, "clip.mp4")

        def plant(path):
            os.remove(path)
            with open(path, "w") as handle:
                handle.write("planted")

        def content(path):
            with open(path, "rb") as handle:
                return handle.read()
        # Its unfinished file replaced before it gets its name: refused,
        # and the stand-in is neither given the name nor removed.
        with self.assertRaisesRegex(h.ProtectError, "changed while it was written"):
            with h.NewFile(target) as new:
                new.file.write(b"received")
                planted = new.partial
                plant(planted)
                new.publish()
        self.assertFalse(os.path.exists(target))
        self.assertEqual(content(planted), b"planted")
        os.remove(planted)
        # Replaced as it gets its name, however it gets it: refused.
        link, rename = os.link, os.rename

        def late_link(src, dst, **where):
            link(src, dst, **where)
            plant(dst)

        def late_rename(src, dst, **where):
            rename(src, dst, **where)
            plant(dst)
        with mock.patch.object(h.os, "link", late_link), mock.patch.object(h.os, "rename", late_rename):
            with self.assertRaisesRegex(h.ProtectError, "changed while it was written"):
                with h.NewFile(target) as new:
                    new.file.write(b"received")
                    new.publish()
        os.remove(target)
        # Left alone, by path or by an open folder: what was written, and
        # nothing else left behind.
        fd = os.open(folder, os.O_RDONLY)
        for path, dir_fd in ((os.path.join(folder, "one.mp4"), None), (os.path.join(folder, "two.mp4"), fd)):
            with h.NewFile(path, dir_fd) as new:
                new.file.write(b"received")
                new.publish()
            self.assertEqual(content(path), b"received")
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            self.assertEqual(os.stat(path).st_nlink, 1)
        os.close(fd)
        self.assertEqual(sorted(os.listdir(folder)), ["one.mp4", "two.mp4"])
        shutil.rmtree(folder)

    def test_a_clip_is_named_through_its_descriptor_where_that_works(self):
        folder = tempfile.mkdtemp()
        probe = os.path.join(folder, "probe")
        with open(probe, "wb") as handle:
            try:
                os.link(f"/proc/self/fd/{handle.fileno()}", probe + ".linked")
            except OSError as error:
                shutil.rmtree(folder)
                self.skipTest(f"no linking by descriptor here: {error}")
        # Nothing is renamed: the open file itself gets the name.
        target = os.path.join(folder, "clip.mp4")
        with h.NewFile(target) as new, mock.patch.object(h.os, "rename", side_effect=AssertionError):
            new.file.write(b"received")
            new.publish()
        with open(target, "rb") as handle:
            self.assertEqual(handle.read(), b"received")
        self.assertEqual(sorted(os.listdir(folder)), ["clip.mp4", "probe", "probe.linked"])
        shutil.rmtree(folder)

    def test_a_clip_is_renamed_where_it_cannot_be_linked(self):
        # No hard links (FAT), or the name is taken: renamed, and only if
        # the unfinished file is still the one that was written.
        folder = tempfile.mkdtemp()
        target = os.path.join(folder, "clip.mp4")
        with open(target, "w") as handle:
            handle.write("an older one")
        with h.NewFile(target) as new:
            new.file.write(b"received")
            new.publish()
        with open(target, "rb") as handle:
            self.assertEqual(handle.read(), b"received")
        with mock.patch.object(h.os, "link", side_effect=PermissionError(1, "no links here")):
            with h.NewFile(target) as new:
                new.file.write(b"again")
                new.publish()
            with open(target, "rb") as handle:
                self.assertEqual(handle.read(), b"again")
            with self.assertRaisesRegex(h.ProtectError, "changed while it was written"):
                with h.NewFile(target) as new:
                    new.file.write(b"received")
                    os.remove(new.partial)
                    with open(new.partial, "w") as handle:
                        handle.write("planted")
                    planted = new.partial
                    new.publish()
        with open(target, "rb") as handle:
            self.assertEqual(handle.read(), b"again")
        self.assertEqual(sorted(os.listdir(folder)), sorted(["clip.mp4", os.path.basename(planted)]))
        shutil.rmtree(folder)

    def test_a_config_unreadable_for_a_moment_is_read_again(self):
        h.save_config(self.config)
        server, out = self.timeline_server()
        server.config_stamp = None      # as if the file had just changed
        with mock.patch.object(h, "load_config", side_effect=h.ProtectError("being rewritten")):
            server.refresh_config()
        self.assertEqual([c["id"] for c in server.config["consoles"]], ["nvr"])
        self.assertIsNone(server.config_stamp)
        server.refresh_config()
        self.assertEqual(server.config_stamp, server.stamp())

    def test_a_save_does_not_take_a_worker_from_the_stills(self):
        server, out = self.timeline_server()
        ran = {}
        server.handle = lambda request: ran.setdefault(request["op"], threading.current_thread())
        server.serve([json.dumps({"id": n, "op": op, "uid": f"nvr_{CAMERA}"})
                      for n, op in enumerate(("save", "still", "clip"))], wait=True)
        self.assertEqual(len(set(ran.values())), 3)
        self.assertEqual(sorted(server.pools), [("clip", "nvr"), ("other", "nvr"), ("save", "nvr")])

    def test_one_console_slow_to_answer_does_not_hold_up_another(self):
        # Each console has workers and a queue of its own.
        second = dict(self.console, id="barn", name="Barn")
        server, out = self.timeline_server()
        server.config = {"consoles": [self.console, second]}
        server.refresh_config = lambda: None
        go = threading.Event()

        def handle(request):
            if request["uid"].startswith("nvr_"):
                go.wait(10)
            server.reply(request["id"], ok=True)
        server.handle = handle
        with mock.patch.dict(h.TIMELINE_WORKERS, {"other": 1}):
            lines = [json.dumps({"id": n, "op": "still", "uid": f"nvr_{CAMERA}"}) for n in range(3)]
            lines.append(json.dumps({"id": "barn", "op": "still", "uid": f"barn_{CAMERA}"}))
            threading.Timer(0.5, go.set).start()
            thread = threading.Thread(target=server.serve, args=(lines,), kwargs={"wait": True})
            thread.start()
            deadline = time.time() + 5
            while "barn" not in self.replies(out) and time.time() < deadline:
                time.sleep(0.01)
            # Answered while the first console's requests were all still held.
            self.assertEqual(list(self.replies(out)), ["barn"])
            thread.join()
        self.assertEqual(len(self.replies(out)), 4)

    def test_a_save_may_take_longer_than_a_clip(self):
        server, out = self.timeline_server()
        asked = {}

        class Slow:
            def export(self, camera_id, start, end, quality, path, limit=None, spend=None, deadline=None,
                       dir_fd=None, stop=None, others=None):
                asked.update(limit=limit, deadline=deadline)
                h.write_atomic(path, MP4)

        server.session = lambda console_id: (self.console, Slow())
        folder = tempfile.mkdtemp()
        start = time.time() - 3600
        with mock.patch.object(h, "saved_clips_dir", lambda: (folder, os.open(folder, os.O_RDONLY))):
            server.handle({"id": 1, "op": "save", "uid": f"nvr_{CAMERA}", "start": start, "end": start + 600,
                           "quality": "high"})
        shutil.rmtree(folder, ignore_errors=True)
        self.assertTrue(self.replies(out)[1]["ok"])
        self.assertEqual(asked, {"limit": h.SAVED_CLIP_MAX_BYTES, "deadline": h.SAVED_CLIP_DEADLINE})
        self.assertGreater(h.SAVED_CLIP_DEADLINE, h.CLIP_DEADLINE)

    def test_a_saved_clip_is_named_safely(self):
        folder = tempfile.mkdtemp()
        start = time.mktime((2026, 11, 20, 17, 4, 10, 0, 0, -1))
        self.assertEqual(os.path.basename(h.saved_clip_path(folder, "Front Door", start)),
                         "Front Door 2026-11-20 17.04.10.mp4")
        # A console names its cameras: nothing of a path, no hidden file,
        # no option, no control characters.
        for name, expected in (("../../.ssh/authorized_keys", "ssh authorized_keys"),
                               ("/etc/passwd", "etc passwd"), (".hidden", "hidden"),
                               ("--help", "help"), ("a\x1b[31m\nb\0c", "a 31m b c"),
                               ("", "Camera"), ("///", "Camera"), ("Einfahrt Süd", "Einfahrt Süd"),
                               ("x" * 200, "x" * 40)):
            path = h.saved_clip_path(folder, name, start)
            self.assertEqual(os.path.dirname(path), folder, name)
            self.assertEqual(os.path.basename(path), f"{expected} 2026-11-20 17.04.10.mp4", name)
        # A name already taken (a file, or a link planted there) is left alone.
        first = h.saved_clip_path(folder, "Gate", start)
        os.symlink("/etc/hostname", first)
        second = h.saved_clip_path(folder, "Gate", start)
        self.assertEqual(os.path.basename(second), "Gate 2026-11-20 17.04.10 (2).mp4")

    def test_the_videos_folder_comes_from_the_user_dirs(self):
        listed = os.path.join(os.environ["XDG_CONFIG_HOME"], "user-dirs.dirs")
        with open(listed) as handle:
            kept = handle.read()
        home = os.path.expanduser("~")
        try:
            for line, expected in (('XDG_VIDEOS_DIR="$HOME/Film"', os.path.join(home, "Film")),
                                   ('XDG_VIDEOS_DIR="/srv/video"', "/srv/video"),
                                   ('XDG_VIDEOS_DIR="$HOME/"', os.path.join(home, "Videos")),
                                   ('XDG_VIDEOS_DIR="$(rm -rf x)"', os.path.join(home, "Videos")),
                                   ('XDG_VIDEOS_DIR="relative"', os.path.join(home, "Videos")),
                                   ('# nothing here', os.path.join(home, "Videos"))):
                with open(listed, "w") as handle:
                    handle.write("XDG_MUSIC_DIR=\"$HOME/Music\"\n" + line + "\n")
                self.assertEqual(h.videos_dir(), expected, line)
        finally:
            with open(listed, "w") as handle:
                handle.write(kept)

    def test_timeline_clips_nobody_waits_for_are_not_exported(self):
        server, out = self.timeline_server()
        start = (time.time() - 3600) // 60 * 60
        request = {"op": "clip", "uid": f"nvr_{CAMERA}", "start": start, "end": start + 60, "quality": "low"}
        # The playhead has moved twice since this one was asked for.
        server.note_serial({"serial": 7})
        server.handle(dict(request, id=1, serial=5))
        self.assertTrue(self.replies(out)[1]["superseded"])
        self.assertFalse(any(p.endswith("/export") for _, p in FakeConsole.log))
        server.handle(dict(request, id=2, serial=7))
        self.assertTrue(self.replies(out)[2]["ok"])
        # Once it is there, anyone may have it.
        server.handle(dict(request, id=3, serial=5))
        self.assertTrue(self.replies(out)[3]["ok"])
        for nonsense in (True, "9", 9.5, None):
            server.note_serial({"serial": nonsense})
        self.assertEqual(server.serial, 7)

    def test_one_clip_is_never_exported_twice_at_once(self):
        server, out = self.timeline_server()
        state = {"running": 0, "peak": 0, "calls": 0}
        gate = threading.Lock()

        class Slow:
            def export(self, camera_id, start, end, quality, path, limit=None, spend=None, deadline=None,
                       dir_fd=None, stop=None, others=None):
                with gate:
                    state["running"] += 1
                    state["calls"] += 1
                    state["peak"] = max(state["peak"], state["running"])
                    first = state["calls"] == 1
                time.sleep(0.15)
                with gate:
                    state["running"] -= 1
                if first:
                    raise h.ProtectError("the console stopped sending the clip partway; try again")
                h.write_atomic(path, MP4)

        server.session = lambda console_id: (self.console, Slow())
        start = (time.time() - 3600) // 60 * 60
        request = {"op": "clip", "uid": f"nvr_{CAMERA}", "start": start, "end": start + 60, "quality": "low"}
        threads = []
        for n in range(4):
            threads.append(threading.Thread(target=server.handle, args=(dict(request, id=n),)))
            threads[-1].start()
            time.sleep(0.05)       # the fourth arrives after the first has failed
        for thread in threads:
            thread.join()
        self.assertEqual(state["peak"], 1)
        self.assertEqual(state["calls"], 2)      # the failure, then one that the rest share
        self.assertEqual(sorted(r["ok"] for r in self.replies(out).values()), [False, True, True, True])
        self.assertEqual(server.clip_locks, {})

    def test_a_long_lived_timeline_recovers_its_sign_in(self):
        server, _ = self.timeline_server()
        _, session = server.session("nvr")
        self.assertIs(server.session("nvr")[1], session)
        # The console was away when it signed in: not held against it forever.
        session.login_error = "cannot reach the console"
        self.assertIs(server.session("nvr")[1], session)         # not hammered either
        with mock.patch.object(h.TimelineServer, "SESSION_RETRY", 0):
            fresh = server.session("nvr")[1]
        self.assertIsNot(fresh, session)
        self.assertIsNone(fresh.login_error)
        # A login given to another console while the window is open is seen.
        other = dict(self.console, id="gw", name="Gateway")
        del other["loginUser"], other["loginPassword"]
        h.save_config({"consoles": [self.console, other]})
        with self.assertRaises(h.LoginRejected):
            server.session("gw")
        h.save_config({"consoles": [self.console, dict(other, loginUser="viewer", loginPassword="right")]})
        os.utime(h.CONFIG_PATH, ns=(1, 1))        # whatever the clock's resolution
        self.assertEqual(server.session("gw")[0]["loginUser"], "viewer")
        with self.assertRaisesRegex(h.ProtectError, "no such console"):
            server.session("elsewhere")

    def test_timeline_without_a_login_asks_for_one(self):
        del self.console["loginUser"], self.console["loginPassword"]
        server, out = self.timeline_server()
        server.handle({"id": 1, "op": "still", "uid": f"nvr_{CAMERA}", "at": time.time() - 60,
                       "quality": "low", "slot": "grid"})
        self.assertTrue(self.replies(out)[1]["needsLogin"])
        self.assertEqual(FakeConsole.logins, 0)

    def test_timeline_serve_answers_each_line(self):
        server, out = self.timeline_server()
        start = (time.time() - 3600) // 60 * 60
        server.serve(wait=True, lines=[
            "not json\n", "[1, 2]\n", json.dumps({"id": 1, "op": "nonsense"}) + "\n",
            json.dumps({"id": 2, "op": "index", "uids": [f"nvr_{CAMERA}", 7]}) + "\n",
            json.dumps({"id": 3, "op": "clip", "uid": f"nvr_{CAMERA}", "start": start, "end": start + 60,
                        "quality": "low"}) + "\n",
            "x" * 70000 + "\n",
        ])
        replies = self.replies(out)
        self.assertEqual(sorted(replies), [1, 2, 3])
        self.assertFalse(replies[1]["ok"])
        self.assertEqual(list(replies[2]["cameras"]), [f"nvr_{CAMERA}"])
        self.assertTrue(replies[3]["ok"])
        # One sign-in for all of it.
        self.assertEqual(FakeConsole.logins, 1)

    def test_requests_waiting_are_bounded(self):
        # A console slow to export, and a window that keeps asking: past
        # what may wait, a request is answered at once, and asked again.
        server, out = self.timeline_server()
        begun, go = threading.Event(), threading.Event()

        def slow(request):
            begun.set()
            go.wait(10)
            server.reply(request["id"], ok=True)
        server.handle = slow
        clip = {"op": "clip", "uid": f"nvr_{CAMERA}"}
        try:
            with mock.patch.dict(h.TIMELINE_WAITING, {"clip": 2}), mock.patch.dict(h.TIMELINE_WORKERS, {"clip": 1}):
                server.admit(dict(clip, id=1, serial=1))
                self.assertTrue(begun.wait(5))
                server.admit(dict(clip, id=2, serial=1))
                server.admit(dict(clip, id=3, serial=1))
                self.assertEqual(list(self.replies(out)), [3])
                self.assertTrue(self.replies(out)[3]["busy"])
                pool = server.pools[("clip", "nvr")]
                # The playhead moves on: the one that had not begun is
                # answered now, not when the slow one before it is done,
                # and its place is free again.
                server.note_serial({"serial": 2})
                server.drop_superseded()
                self.assertTrue(self.replies(out)[2]["superseded"])
                # Free because it is gone from the queue itself: what is
                # counted is what is held.
                self.assertEqual(len(pool.items), 0)
                self.assertEqual(server.held("clip"), 1)
                server.admit(dict(clip, id=4, serial=2))
                self.assertEqual(sorted(self.replies(out)), [2, 3])
                # Moving about again and again behind a slow export: the
                # queue never holds more than its limit, however often.
                for serial in range(3, 60):
                    server.note_serial({"serial": serial})
                    server.drop_superseded()
                    for n in range(3):
                        server.admit(dict(clip, id=f"{serial}.{n}", serial=serial))
                    self.assertLessEqual(len(pool.items) + pool.running, 2)
                    self.assertEqual(len(pool.items), 1)
        finally:
            go.set()
            server.pools[("clip", "nvr")].close(wait=True)
        replies = self.replies(out)
        self.assertTrue(replies[1]["ok"])
        self.assertEqual(server.held("clip"), 0)

    def test_a_clip_being_exported_is_stopped_when_the_playhead_moves_on(self):
        server, out = self.timeline_server()
        begun, stops = threading.Event(), []

        class Slow:
            def export(self, camera_id, start, end, quality, path, limit=None, spend=None, deadline=None,
                       dir_fd=None, stop=None, others=None):
                stops.append(stop)
                begun.set()
                for _ in range(500):
                    if stop.wanted:
                        raise h.Stopped()
                    time.sleep(0.01)
                h.write_atomic(path, MP4)

        server.session = lambda console_id: (self.console, Slow())
        start = (time.time() - 7200) // 60 * 60
        clip = {"op": "clip", "uid": f"nvr_{CAMERA}", "start": start, "end": start + 60, "quality": "low"}
        thread = threading.Thread(target=server.handle, args=(dict(clip, id=1, serial=1),))
        thread.start()
        self.assertTrue(begun.wait(5))
        # A newer request for the very same clip: the export goes on.
        server.note_serial({"serial": 2})
        server.drop_superseded(dict(clip, serial=2))
        self.assertFalse(stops[0].wanted)
        # A move within the same minute sends no new request for this
        # camera; another camera's does not make this one unwanted.
        server.note_serial({"serial": 3})
        server.drop_superseded(dict(clip, uid="nvr_cam2", start=start + 600, end=start + 660, serial=3))
        server.drop_superseded({"op": "still", "uid": f"nvr_{CAMERA}", "serial": 3})
        self.assertFalse(stops[0].wanted)
        # This camera's playhead leaves for another clip: stopped, and said so.
        server.drop_superseded(dict(clip, start=start + 600, end=start + 660, serial=3))
        thread.join(5)
        self.assertTrue(self.replies(out)[1]["superseded"])
        self.assertEqual(server.running_clips, {})

    def test_a_save_can_be_cancelled(self):
        server, out = self.timeline_server()
        begun = threading.Event()

        class Slow:
            def export(self, camera_id, start, end, quality, path, limit=None, spend=None, deadline=None,
                       dir_fd=None, stop=None, others=None):
                begun.set()
                for _ in range(500):
                    if stop.wanted:
                        raise h.Stopped()
                    time.sleep(0.01)

        server.session = lambda console_id: (self.console, Slow())
        folder = tempfile.mkdtemp()
        start = time.time() - 3600
        save = {"op": "save", "uid": f"nvr_{CAMERA}", "start": start, "end": start + 60, "quality": "low"}
        with mock.patch.object(h, "saved_clips_dir", lambda: (folder, os.open(folder, os.O_RDONLY))):
            thread = threading.Thread(target=server.serve, args=([json.dumps(dict(save, id="a")),
                                                                  json.dumps(dict(save, id="b"))],),
                                      kwargs={"wait": True})
            thread.start()
            self.assertTrue(begun.wait(5))
            # "a" can begin before the server has read "b": wait for both.
            waited = time.monotonic()
            while "b" not in server.stops and time.monotonic() - waited < 5:
                time.sleep(0.01)
            # One waiting (a console exports one save at a time), one under way.
            server.admit({"id": "c1", "op": "cancel", "save": "b"})
            server.admit({"id": "c2", "op": "cancel", "save": "a"})
            thread.join(5)
        replies = self.replies(out)
        self.assertTrue(replies["a"]["cancelled"] and replies["b"]["cancelled"])
        self.assertTrue(replies["c1"]["ok"] and replies["c2"]["ok"])
        self.assertEqual(os.listdir(folder), [])
        self.assertEqual((server.stops, server.saving_names), ({}, set()))
        shutil.rmtree(folder, ignore_errors=True)

    def test_an_overlong_request_line_is_never_held_whole(self):
        stream = io.BytesIO(b'{"id": 1}\n' + b"x" * 5000 + b"\n" + b'{"id": 2}\n' + b"y" * 300)
        self.assertEqual(list(h.bounded_lines(stream, 100)), ['{"id": 1}\n', '{"id": 2}\n'])

    def test_stills_have_a_budget_together(self):
        server, out = self.timeline_server()
        server.session = lambda console_id: (self.console, mock.Mock(spec=["still"], still=lambda *a: JPEG))
        request = {"op": "still", "uid": f"nvr_{CAMERA}", "at": time.time() - 3600, "quality": "low"}
        with mock.patch.object(h, "TIMELINE_STILLS_KEPT", 3):
            for n, slot in enumerate("abcdef"):
                server.handle(dict(request, id=n, slot=slot))
        # The pairs longest unasked-for went, with their files.
        self.assertEqual([slot for _, slot in server.stills], ["d", "e", "f"])
        self.assertEqual(len(os.listdir(os.path.join(server.folder, "stills"))), 3)
        with mock.patch.object(h, "TIMELINE_STILLS_BYTES", len(JPEG) + 1):
            server.handle(dict(request, id=9, slot="g"))
        self.assertEqual([slot for _, slot in server.stills], ["g"])
        self.assertEqual(server.stills_bytes, len(JPEG))

    def test_old_timeline_clips_are_pruned(self):
        folder = os.path.join(h.TIMELINE_DIR, "1", "clips")
        os.makedirs(folder)
        for n in range(6):
            path = os.path.join(folder, f"{n}.mp4")
            with open(path, "wb") as handle:
                handle.write(b"x" * 10)
            os.utime(path, (1000 + n, 1000 + n))
        with mock.patch.object(h, "TIMELINE_CLIPS_KEEP", 3):
            h.prune_timeline_clips(os.path.dirname(folder), keep_path=os.path.join(folder, "0.mp4"))
        self.assertEqual(sorted(os.listdir(folder)), ["0.mp4", "3.mp4", "4.mp4", "5.mp4"])

    def test_only_dead_timeline_servers_are_swept(self):
        # Each server has a folder named for its pid; one still running
        # (here, our parent stands in) keeps its files.
        alive, dead = str(os.getppid()), "4194999"
        for name in (alive, dead, str(os.getpid()), "stills"):
            os.makedirs(os.path.join(h.TIMELINE_DIR, name, "clips"))
        h.sweep_timeline_dirs()
        self.assertEqual(os.listdir(h.TIMELINE_DIR), [alive])
        server, _ = self.timeline_server()
        os.makedirs(server.folder)
        server.cleanup()
        self.assertEqual(os.listdir(h.TIMELINE_DIR), [alive])


class TimelineRules(unittest.TestCase):
    def test_the_moment_can_come_from_the_environment(self):
        # The panel keeps times off the command line.
        args = argparse.Namespace(at=None)
        with mock.patch.object(h, "open_wall") as opened, \
                mock.patch.dict(os.environ, {"ELD_UNIFI_PROTECT_EVENT": json.dumps({"start": 1234.5, "end": None})}):
            h.cmd_timeline(args)
        opened.assert_called_once_with(args, timeline=True)
        self.assertEqual(args.at, 1234.5)
        for bad in ("nonsense", "{}", json.dumps({"start": "soon"})):
            with mock.patch.object(h, "open_wall"), \
                    mock.patch.dict(os.environ, {"ELD_UNIFI_PROTECT_EVENT": bad}):
                with self.assertRaisesRegex(h.ProtectError, "--at"):
                    h.cmd_timeline(argparse.Namespace(at=None))
        with mock.patch.object(h, "open_wall"):
            with self.assertRaisesRegex(h.ProtectError, "Unix seconds"):
                h.cmd_timeline(argparse.Namespace(at=float("inf")))

    def test_the_timeline_is_not_the_wall(self):
        # Two windows of one Quickshell config, told apart by how they were
        # started: closing one must never close the other.
        self.assertNotEqual(h.WALL_ARGV, h.TIMELINE_ARGV)
        # One file, reached through two folders: two configs to Quickshell.
        for _ in range(2):      # again over the link already there
            h.link_timeline_shell()
        self.assertTrue(os.path.samefile(os.path.join(h.TIMELINE_QML_DIR, "shell.qml"),
                                         os.path.join(h.WALL_DIR, "shell.qml")))
        self.assertEqual(os.listdir(h.TIMELINE_QML_DIR), ["shell.qml"])
        self.assertNotEqual(os.path.realpath(h.TIMELINE_QML_DIR), os.path.realpath(h.WALL_DIR))
        self.assertNotEqual(h.WALL_PID, h.TIMELINE_PID)
        self.assertNotEqual(h.WALL_CONFIG, h.TIMELINE_CONFIG)
        os.makedirs(h.RUNTIME_DIR, mode=0o700, exist_ok=True)
        with open(h.TIMELINE_PID, "w") as handle:
            handle.write(f"{os.getpid()} {h.process_start_time(os.getpid())}")
        try:
            self.assertIsNone(h.running_wall(h.TIMELINE_PID, h.TIMELINE_ARGV))   # this is no Quickshell
            self.assertIsNone(h.running_wall())
        finally:
            os.remove(h.TIMELINE_PID)

    def test_demo_cameras_that_record_detections_only_have_gaps(self):
        session = h.DemoSession({"id": "nvr", "demo": True})
        modes = session.recording_modes()
        garden = h.demo_camera_id("garden")
        self.assertEqual(modes[garden]["coverage"], "events")
        self.assertEqual(modes[h.demo_camera_id("driveway")]["coverage"], "always")
        now = time.time()
        with self.assertRaises(h.NoFootage):
            session.footage(garden, now - 70, now - 65)
        session.footage(h.demo_camera_id("driveway"), now - 70, now - 65)
        event = session.events(garden, now - 86400, now)[0]
        session.footage(garden, event["start"], event["start"] + 2)
        # The events stand still from one listing to the next, so the lanes
        # and the gaps agree, and a detection listed a while ago still plays.
        hour = 1_800_000_000 - 1_800_000_000 % 3600
        first = session.events(garden, hour - 86400 + 60, hour + 60, motion=True)
        later = session.events(garden, hour - 86400 + 3000, hour + 3000, motion=True)
        self.assertEqual([e["start"] for e in first], [e["start"] for e in later])
        self.assertTrue(all(e["start"] < hour for e in first))

    def test_a_demo_clip_plays_whatever_the_gaps(self):
        # `clip` (the panel's recordings) plays any demo event, as before
        # the timeline; only the timeline shows the gaps.
        session = h.DemoSession({"id": "nvr", "demo": True})
        folder = tempfile.mkdtemp()
        target = os.path.join(folder, "x.mp4")
        with mock.patch.object(h.shutil, "which", return_value="/usr/bin/ffmpeg"), \
                mock.patch.object(h, "run_media") as run:
            session.export(h.demo_camera_id("garden"), time.time() - 70, time.time() - 65, "low", target)
        run.assert_called_once()
        # ffmpeg is handed the open file, not a name in the folder.
        command, options = run.call_args[0][0], run.call_args[1]
        self.assertRegex(command[-1], r"^/proc/self/fd/\d+$")
        self.assertEqual(options["pass_fds"], [int(command[-1].rsplit("/", 1)[1])])
        # Under the save lock: it has a time by which it is done.
        self.assertLessEqual(options["timeout"], 60)
        self.assertEqual(os.listdir(folder), ["x.mp4"])
        shutil.rmtree(folder)

    def test_a_media_tool_is_given_a_time_and_a_size(self):
        # What it says of a failure is kept up to a few kilobytes...
        noisy = [sys.executable, "-c", "import sys; sys.stderr.write('x' * 2_000_000); sys.exit(3)"]
        with self.assertRaisesRegex(h.ProtectError, "the demo clip failed: x+$") as failed:
            h.run_media(noisy, "the demo clip")
        self.assertLessEqual(len(str(failed.exception)), h.MEDIA_SAID_BYTES + 100)
        # ...one that hangs is stopped...
        began = time.monotonic()
        with self.assertRaisesRegex(h.ProtectError, "took too long"):
            h.run_media([sys.executable, "-c", "import time; time.sleep(60)"], "the demo clip", timeout=0.3)
        self.assertLess(time.monotonic() - began, 10)
        # ...and one that works says nothing.
        self.assertIsNone(h.run_media([sys.executable, "-c", "print('fine')"], "the demo clip"))


class ClipRules(unittest.TestCase):
    def test_window_pads_and_caps(self):
        self.assertEqual(h.clip_window(1000, 1010, now=5000), (1000 - h.CLIP_PAD, 1010 + h.CLIP_PAD))
        start, end = h.clip_window(1000, 9000, now=99999)
        self.assertEqual(end - start, h.CLIP_MAX_SECONDS + 2 * h.CLIP_PAD)

    def test_ongoing_event_takes_what_exists_so_far(self):
        self.assertEqual(h.clip_window(1000, None, now=1020), (1000 - h.CLIP_PAD, 1020))

    def test_a_slow_desktop_clock_does_not_cut_the_clip(self):
        # The console says the event ran 1020-1025; this machine thinks it is 1000.
        self.assertEqual(h.clip_window(1020, 1025, now=1000), (1020 - h.CLIP_PAD, 1025 + h.CLIP_PAD))
        start, end = h.clip_window(1020, None, now=1000)
        self.assertGreater(end, start)

    def test_stale_partial_downloads_are_pruned(self):
        os.makedirs(h.CLIPS_DIR, exist_ok=True)
        old, fresh = (os.path.join(h.CLIPS_DIR, f"{n}.mp4.1.part") for n in ("old", "fresh"))
        for path in (old, fresh):
            with open(path, "wb") as handle:
                handle.write(b"x")
        os.utime(old, (1000, 1000))
        h.prune_clips()
        self.assertEqual(os.listdir(h.CLIPS_DIR), ["fresh.mp4.1.part"])
        shutil.rmtree(h.CLIPS_DIR)

    def test_a_locked_keyring_is_a_clean_error(self):
        console = {"id": "locked", "loginStore": "keyring", "loginUser": "viewer"}
        with mock.patch.object(h, "_secret_tool", side_effect=h.KeyringUnavailable("locked")):
            with self.assertRaisesRegex(h.ProtectError, "keyring"):
                h.login_password(console)

    def test_event_kinds(self):
        self.assertEqual(h.event_kind({"type": "smartDetectLine", "smartDetectTypes": ["animal"]}), "animal")
        self.assertEqual(h.event_kind({"type": "smartDetectZone", "smartDetectTypes": []}), "motion")
        self.assertEqual(h.event_kind({"type": "ring"}), "ring")

    def test_session_expiry_comes_from_the_token(self):
        self.assertEqual(h.token_expiry(jwt(1234567890)), 1234567890)
        # With iat, the lifetime counts from this machine's clock.
        claims = base64.urlsafe_b64encode(json.dumps({"iat": 1000, "exp": 8200}).encode()).decode().rstrip("=")
        self.assertAlmostEqual(h.token_expiry(f"e30.{claims}.sig"), time.time() + 7200, delta=5)
        self.assertGreater(h.token_expiry("not-a-jwt"), time.time())

    def test_pruning_keeps_the_newest(self):
        os.makedirs(h.CLIPS_DIR, exist_ok=True)
        for i in range(h.CLIPS_KEEP + 3):
            path = os.path.join(h.CLIPS_DIR, f"{i:03}.mp4")
            with open(path, "wb") as handle:
                handle.write(b"x")
            os.utime(path, (1000 + i, 1000 + i))
        h.prune_clips()
        left = sorted(os.listdir(h.CLIPS_DIR))
        self.assertEqual(len(left), h.CLIPS_KEEP)
        self.assertEqual(left[0], "003.mp4")
        shutil.rmtree(h.CLIPS_DIR)


if __name__ == "__main__":
    unittest.main()
