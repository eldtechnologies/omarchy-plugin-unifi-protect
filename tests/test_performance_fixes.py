"""Regression tests for backend performance optimizations and review fixes."""

import asyncio
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from helpers import ROOT, helper as h


class LauncherTests(unittest.TestCase):
    def test_version_prints_to_stdout_not_stderr(self):
        proc = subprocess.run(
            [str(ROOT / "bin" / "eld-unifi-protect"), "--version"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stderr, "")
        self.assertEqual(proc.stdout.strip(), f"eld-unifi-protect {h.plugin_version()}")


class DemoProtectTests(unittest.TestCase):
    def test_demo_protect_sets_host_and_closes(self):
        console = {"id": "demo", "name": "Demo", "host": "demo.local", "demo": True}
        with h.DemoProtect(console) as client:
            self.assertEqual(client.host, "demo.local")
            self.assertEqual(client.console, console)


class AlertListenerRunTests(unittest.TestCase):
    def test_run_does_not_busy_loop_and_exits_when_unarmed(self):
        listener = h.AlertListener(follow_parent=False)
        refreshes = 0
        saves = 0

        def fake_refresh():
            nonlocal refreshes
            refreshes += 1
            listener.armed = {}

        def fake_save():
            nonlocal saves
            saves += 1

        listener.refresh = fake_refresh
        listener.save = fake_save

        async def run_bounded():
            await asyncio.wait_for(listener.run(), timeout=2.0)

        with mock.patch.object(h, "demo_on", return_value=False), \
             mock.patch.object(h, "plugin_gone", return_value=False):
            asyncio.run(run_bounded())

        self.assertEqual(refreshes, 1)
        self.assertEqual(saves, 1)

    def test_run_handles_recent_refresh_without_skipping_loop_body(self):
        listener = h.AlertListener(follow_parent=False)
        listener._last_refresh = time.monotonic()  # within 1.0s
        listener.armed = {}
        saved = []
        listener.refresh = mock.Mock()
        listener.save = lambda: saved.append(True)

        async def run_bounded():
            await asyncio.wait_for(listener.run(), timeout=2.0)

        with mock.patch.object(h, "demo_on", return_value=False), \
             mock.patch.object(h, "plugin_gone", return_value=False):
            asyncio.run(run_bounded())

        listener.refresh.assert_not_called()
        self.assertEqual(saved, [True])


class RelayPumpUpstreamTests(unittest.TestCase):
    def _make_session(self):
        relay = type("FakeRelay", (), {"port": 55400, "token": "token123"})()
        session = h.RelaySession(relay, None, None)
        session.local_base = "rtsp://127.0.0.1:55400/token123/c1"
        session.remote_base = "rtsps://console.local:7441"
        session.remote_pattern = h.re.compile(h.re.escape(session.remote_base), h.re.IGNORECASE)
        return session

    def test_pump_upstream_no_buffer_error_under_partial_write_backpressure(self):
        # Simulate CPython's _SelectorSocketTransport holding a memoryview export
        # on any written buffer across await writer.drain().
        class BackpressureWriter:
            def __init__(self):
                self.held_views = []
                self.received = bytearray()
                self._closed = False

            def write(self, data):
                mv = memoryview(data)
                self.held_views.append(mv)  # stays alive across drain()
                self.received.extend(data)

            async def drain(self):
                await asyncio.sleep(0)

            def is_closing(self):
                return self._closed

            def close(self):
                self._closed = True

        # Frame 1 (complete in first chunk) + first 2 bytes of Frame 2, then rest of Frame 2 + Frame 3.
        f1 = b"$\x00\x00\x04ABCD"
        f2 = b"$\x01\x00\x05EFGHI"
        f3 = b"$\x00\x00\x03JKL"

        class ChunkedReader:
            def __init__(self, chunks):
                self._chunks = list(chunks)

            async def read(self, _n):
                await asyncio.sleep(0)
                return self._chunks.pop(0) if self._chunks else b""

        session = self._make_session()
        writer = BackpressureWriter()
        # First chunk has f1 + partial f2 (triggers pos < end -> del buf[:pos]);
        # second chunk completes f2 + f3 (triggers pos == end -> rebind buf).
        session.upstream_reader = ChunkedReader([f1 + f2[:3], f2[3:] + f3])
        session.client_writer = writer

        asyncio.run(session.pump_upstream())
        self.assertEqual(bytes(writer.received), f1 + f2 + f3)

    def test_pump_upstream_picks_earliest_lf_lf_over_later_crlf_crlf(self):
        class CaptureWriter:
            def __init__(self):
                self.chunks = []
                self._closed = False

            def write(self, data):
                self.chunks.append(bytes(data))

            async def drain(self):
                await asyncio.sleep(0)

            def is_closing(self):
                return self._closed

            def close(self):
                self._closed = True

        class OneShotReader:
            def __init__(self, payload):
                self.payload = payload

            async def read(self, _n):
                out, self.payload = self.payload, b""
                return out

        body = b"v=0\r\n\r\n"
        # LF-only header block followed immediately by a body containing \r\n\r\n.
        raw = (
            b"RTSP/1.0 200 OK\n"
            b"CSeq: 1\n"
            + f"Content-Length: {len(body)}\n\n".encode()
            + body
        )
        session = self._make_session()
        writer = CaptureWriter()
        session.upstream_reader = OneShotReader(raw)
        session.client_writer = writer
        asyncio.run(session.pump_upstream())
        sent = b"".join(writer.chunks)
        self.assertTrue(sent.startswith(b"RTSP/1.0 200 OK\r\n"))
        self.assertTrue(sent.endswith(body))


class PoolWatchdogStopTests(unittest.TestCase):
    def test_conn_pool_skips_reuse_when_reusable_false(self):
        pool = h._ConnPool("127.0.0.1", 443, "a" * 64, maxsize=2)
        conn1 = h.PinnedHTTPSConnection("127.0.0.1", 443, "a" * 64, 5, deadline=10)
        conn1.sock = mock.Mock()
        pool.release(conn1)

        conn_post, reused = pool.acquire(5, 10, reusable=False)
        self.assertFalse(reused)
        self.assertIsNot(conn_post, conn1)
        conn_post.finish()

        conn_get, reused_get = pool.acquire(5, 10, reusable=True)
        self.assertTrue(reused_get)
        self.assertIs(conn_get, conn1)
        conn_get.finish()
        pool.close()

    def test_stop_unwatch_prevents_cutting_reused_connection(self):
        stop = h.Stop()
        conn = mock.Mock()
        stop.watch(conn)
        stop.unwatch(conn)
        stop.now("cancelled")
        conn.cut.assert_not_called()

    def test_watchdog_expiry_marks_expired_before_release(self):
        conn = h.PinnedHTTPSConnection("127.0.0.1", 443, "a" * 64, 5, deadline=0.05)
        conn.arm(0.05)
        deadline = time.monotonic() + 2.0
        while not conn._expired and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(conn._expired)
        pool = h._ConnPool("127.0.0.1", 443, "a" * 64, maxsize=2)
        pool.release(conn)
        self.assertTrue(pool._q.empty())
        pool.close()

    def test_protect_send_does_not_retry_expired_reused_get(self):
        console = {"id": "c1", "name": "C1", "host": "127.0.0.1", "apiKey": "k", "certSha256": "a" * 64}
        client = h.Protect(console)
        calls = 0

        class FakeConn:
            def __init__(self):
                self._expired = False
                self.finished = False

            def request(self, *_a, **_kw):
                nonlocal calls
                calls += 1
                self._expired = True
                raise TimeoutError("expired")

            def finish(self):
                self.finished = True

        fake = FakeConn()
        client._pool.acquire = mock.Mock(return_value=(fake, True))
        try:
            with self.assertRaises(h.ProtectError):
                client._send("GET", "/meta/info", None, None)
            self.assertEqual(calls, 1)
            self.assertTrue(fake.finished)
        finally:
            client.close()


class CmdStreamsTests(unittest.TestCase):
    def test_cmd_streams_validates_camera_id_on_subsequent_uids(self):
        config = {
            "consoles": [
                {"id": "c1", "name": "C1", "host": "127.0.0.1", "apiKey": "k", "certSha256": "a" * 64},
            ]
        }
        seen = []

        class FakeProtect:
            def __init__(self, console, _cfg):
                self.console = console

            def stream_url(self, camera_id, quality):
                seen.append((camera_id, quality))
                return f"rtsp://127.0.0.1:55400/tok/{camera_id}"

            def close(self):
                pass

        args = type("Args", (), {
            "cameras": ["c1_cam1", "c1_../meta/info", "c1", "c1_cam2", "c1_cam1"],
            "quality": "low",
        })()
        buf = io.StringIO()
        with mock.patch.object(h, "require_config", return_value=config), \
             mock.patch.object(h, "Protect", FakeProtect), \
             mock.patch.object(h, "_ensure_relay", return_value={"port": 55400, "token": "tok"}), \
             mock.patch.object(h, "relay_guard", return_value=mock.MagicMock(__enter__=lambda s: None, __exit__=lambda *a: None)), \
             mock.patch("sys.stdout", buf):
            h.cmd_streams(args)

        out = {line["uid"]: line for line in map(json.loads, buf.getvalue().splitlines())}
        self.assertEqual(set(out.keys()), {"c1_cam1", "c1_cam2"})
        self.assertEqual({cid for cid, _ in seen}, {"cam1", "cam2"})
        self.assertTrue(all(line["vouched"] for line in out.values()))

    def run_streams(self, cameras, stream_url, relay):
        config = {"consoles": [
            {"id": "c1", "name": "C1", "host": "127.0.0.1", "apiKey": "k", "certSha256": "a" * 64},
            {"id": "c2", "name": "C2", "host": "127.0.0.2", "apiKey": "k", "certSha256": "b" * 64},
        ]}

        class FakeProtect:
            def __init__(self, console, _cfg):
                self.console = console

            def stream_url(self, camera_id, quality):
                return stream_url(self.console["id"], camera_id)

            def close(self):
                pass

        args = type("Args", (), {"cameras": cameras, "quality": "low"})()
        lines = []

        class Out(io.StringIO):
            def write(self, text):
                for line in filter(None, text.splitlines()):
                    lines.append((time.monotonic(), json.loads(line)))
                return len(text)
        with mock.patch.object(h, "require_config", return_value=config), \
             mock.patch.object(h, "Protect", FakeProtect), \
             mock.patch.object(h, "_ensure_relay", side_effect=relay), \
             mock.patch.object(h, "relay_guard", return_value=mock.MagicMock(__enter__=lambda s: None, __exit__=lambda *a: None)), \
             mock.patch("sys.stdout", Out()):
            started = time.monotonic()
            h.cmd_streams(args)
        return started, lines

    def test_streams_vouch_only_for_addresses_on_the_relay_running_now(self):
        # The relay was replaced after the first address was made: that
        # address names the old port, and is not vouched for.
        def url(console_id, camera_id):
            port = 55400 if camera_id == "old" else 55500
            return f"rtsp://127.0.0.1:{port}/tok/{console_id}/{camera_id}"
        _, lines = self.run_streams(["c1_old", "c1_new"], url, lambda: {"port": 55500, "token": "tok"})
        vouched = {line["uid"]: line["vouched"] for _, line in lines}
        self.assertEqual(vouched, {"c1_old": False, "c1_new": True})
        # When the helper looked, by its own clock; never for one not vouched.
        checked = {line["uid"]: line["checkedAt"] for _, line in lines}
        self.assertEqual(checked["c1_old"], 0)
        self.assertLessEqual(abs(checked["c1_new"] - time.time()), 5)

    def test_streams_look_up_only_the_keys_of_the_consoles_asked_about(self):
        config = {"consoles": [
            {"id": "c1", "name": "C1", "host": "127.0.0.1", "keyStore": "keyring", "certSha256": "a" * 64},
            {"id": "c2", "name": "C2", "host": "127.0.0.2", "keyStore": "keyring", "certSha256": "b" * 64},
        ]}
        looked = []

        def lookup(console_id):
            looked.append(console_id)
            return "key"
        with mock.patch.object(h, "keyring_lookup", lookup):
            h.resolve_keys(config, only={"c2"})
        self.assertEqual(looked, ["c2"])
        self.assertEqual(config["consoles"][1]["apiKey"], "key")

    def test_streams_end_themselves_on_time(self):
        # A lookup that never answers: the run still ends, with the lines
        # it has, inside its own time limit (the wall kills at 30 s).
        script = f"""
import json, sys, threading, time
from unittest import mock
sys.path.insert(0, {str(ROOT / "tests")!r})
from helpers import helper as h
config = {{"consoles": [{{"id": "c1", "name": "C1", "host": "127.0.0.1", "apiKey": "k", "certSha256": "a" * 64}}]}}
class P:
    def __init__(self, *a): pass
    def stream_url(self, camera_id, quality):
        if camera_id == "hang":
            threading.Event().wait()
        return "rtsp://127.0.0.1:55400/tok/c1/" + camera_id
    def close(self): pass
args = type("A", (), {{"cameras": ["c1_fast", "c1_hang"], "quality": "low"}})()
with mock.patch.object(h, "require_config", return_value=config), mock.patch.object(h, "Protect", P), \
     mock.patch.object(h, "_ensure_relay", return_value={{"port": 55400, "token": "tok"}}), \
     mock.patch.object(h, "relay_guard", return_value=mock.MagicMock()), \
     mock.patch.object(h, "STREAMS_SECONDS", 1):
    h.cmd_streams(args)
print("not reached")
"""
        started = time.monotonic()
        proc = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=20)
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(proc.returncode, 0)
        self.assertNotIn("not reached", proc.stdout)
        self.assertEqual([json.loads(line)["uid"] for line in proc.stdout.splitlines()], ["c1_fast"])

    def test_streams_vouch_for_nothing_when_the_relay_cannot_be_confirmed(self):
        def gone():
            raise h.ProtectError("the stream relay did not start")
        _, lines = self.run_streams(["c1_cam"], lambda c, i: f"rtsp://127.0.0.1:55400/tok/{c}/{i}", gone)
        self.assertEqual([line["vouched"] for _, line in lines], [False])

    def test_a_slow_console_holds_back_only_its_own_cameras(self):
        def url(console_id, camera_id):
            if console_id == "c2":
                time.sleep(1.5)
            return f"rtsp://127.0.0.1:55400/tok/{console_id}/{camera_id}"
        started, lines = self.run_streams(["c2_slow", "c1_fast"], url, lambda: {"port": 55400, "token": "tok"})
        when = {line["uid"]: at - started for at, line in lines}
        self.assertLess(when["c1_fast"], 0.8)
        self.assertGreaterEqual(when["c2_slow"], 1.4)

    def test_streams_answer_every_camera_asked_about(self):
        def url(console_id, camera_id):
            raise h.ProtectError("no such camera")
        _, lines = self.run_streams(["c1_a", "c1_b"], url, lambda: {"port": 55400, "token": "tok"})
        self.assertEqual(sorted((line["uid"], line["url"]) for _, line in lines), [("c1_a", ""), ("c1_b", "")])


class ConfigPrefsAndCleanupTests(unittest.TestCase):
    def test_load_config_api_keys_false_strips_file_api_key_and_skips_keyring(self):
        raw_cfg = {
            "consoles": [{
                "id": "c1",
                "name": "C1",
                "host": "192.0.2.1",
                "apiKey": "secret-api-key",
                "loginUser": "viewer",
                "loginPassword": "secret-login-pw",
                "certSha256": "a" * 64,
            }]
        }
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            with open(cfg_path, "w") as handle:
                json.dump(raw_cfg, handle)
            os.chmod(cfg_path, 0o600)
            with mock.patch.object(h, "CONFIG_PATH", cfg_path), \
                 mock.patch.object(h, "demo_on", return_value=False), \
                 mock.patch.object(h, "resolve_keys") as rk:
                cfg = h.load_config(api_keys=False)
                rk.assert_not_called()
                self.assertNotIn("apiKey", cfg["consoles"][0])
                self.assertEqual(cfg["consoles"][0]["loginPassword"], "secret-login-pw")

    def test_reapply_prefs_preserves_updated_at_and_restores_order_on_unfavorite(self):
        state = {
            "configured": True,
            "updatedAt": 123456,
            "cameras": [
                {"uid": "c1_b", "id": "b", "console": "c1", "consoleName": "Home", "name": "Zebra", "favorite": True},
                {"uid": "c1_a", "id": "a", "console": "c1", "consoleName": "Home", "name": "Alpha", "favorite": False},
            ],
        }
        written = {}
        with mock.patch.object(h, "previous_state", return_value=state), \
             mock.patch.object(h, "load_prefs", return_value={"hidden": [], "favorite": "", "alerts": {}, "hideOffline": False, "notify": True}), \
             mock.patch.object(h, "demo_on", return_value=False), \
             mock.patch.object(h, "write_json", side_effect=lambda _p, data: written.update(data)):
            result = h.reapply_prefs_to_state()
        self.assertEqual(result["updatedAt"], 123456)
        self.assertEqual([c["name"] for c in result["cameras"]], ["Alpha", "Zebra"])

    def test_timeline_server_cleanup_closes_pooled_sessions(self):
        closed = []

        class FakeSession:
            def close(self):
                closed.append(True)

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(h, "TIMELINE_DIR", tmp):
                server = h.TimelineServer({"consoles": []})
                server.sessions["c1"] = (FakeSession(), time.monotonic())
                server.cleanup()
        self.assertEqual(closed, [True])
        self.assertEqual(server.sessions, {})

    def test_export_prechecks_spend_and_runtime_room_before_write_for_small_clip(self):
        console = {
            "id": "c1",
            "name": "C1",
            "host": "127.0.0.1",
            "loginUser": "u",
            "loginPassword": "p",
            "certSha256": "a" * 64,
        }
        session = h.ProtectSession(console, fresh=True)
        events = []

        class FakeResponse:
            def __init__(self, payload):
                self._chunks = [payload]
                self.length = 0

            def read1(self, _n):
                return self._chunks.pop(0) if self._chunks else b""

        class FakeConn:
            def finish(self):
                pass

        # Minimal valid ftyp + moov boxes >= 1024 bytes so is_mp4 passes.
        ftyp = b"\x00\x00\x00\x14ftypisom\x00\x00\x02\x00isom"
        moov_body = b"\x00" * 1024
        moov = (len(moov_body) + 8).to_bytes(4, "big") + b"moov" + moov_body
        mp4_payload = ftyp + moov
        with tempfile.TemporaryDirectory() as tmp:
            out_path = os.path.join(tmp, "clip.mp4")

            def fake_spend(n):
                events.append(("spend", n))
                raise h.ProtectError("budget hit before write")

            with mock.patch.object(session, "open", return_value=(FakeConn(), FakeResponse(mp4_payload))), \
                 mock.patch.object(h, "runtime_room", side_effect=lambda n: events.append(("room", n))):
                with self.assertRaises(h.ProtectError):
                    session.export("cam1", 100, 110, "low", out_path, spend=fake_spend)
                self.assertEqual(events, [("spend", len(mp4_payload))])
                self.assertFalse(os.path.exists(out_path))

            # Verify runtime_room is called once before write (not again after EOF).
            events.clear()
            with mock.patch.object(session, "open", return_value=(FakeConn(), FakeResponse(mp4_payload))), \
                 mock.patch.object(h, "runtime_room", side_effect=lambda n: events.append(("room", n))):
                session.export("cam1", 100, 110, "low", out_path, spend=lambda n: events.append(("spend", n)))
            self.assertEqual(events[0], ("spend", len(mp4_payload)))
            self.assertEqual(len([e for e in events if e[0] == "room"]), 1)
            self.assertTrue(os.path.exists(out_path))
        session.close()


if __name__ == "__main__":
    unittest.main()


class StopAndBudgetTests(unittest.TestCase):
    def test_sigterm_never_waits_on_the_servers_lock(self):
        # The stop signal can land while the main thread holds the lock;
        # the way out must not take it, or the helper never ends.
        script = f"""
import os, signal, sys, tempfile
sys.path.insert(0, {str(ROOT / "tests")!r})
from helpers import helper as h
server = h.TimelineServer({{"consoles": []}}, out=open(os.devnull, "w"), folder=tempfile.mkdtemp())
def leave(code):
    server.cleanup(leaving=True)
    os._exit(code)
signal.signal(signal.SIGTERM, lambda *_: leave(143))
with server.lock:
    os.kill(os.getpid(), signal.SIGTERM)
    x = 1
print("not reached")
"""
        proc = subprocess.run([sys.executable, "-c", script], capture_output=True, timeout=20)
        self.assertEqual(proc.returncode, 143)

    def test_a_retry_gets_only_what_is_left_of_the_deadline(self):
        # The first try on a kept-alive connection fails late; the retry on
        # a fresh one must not be given the whole deadline again.
        class Conn:
            sock, _expired = object(), False
            def request(self, *a, **k):
                time.sleep(1.2)
                raise ConnectionResetError("reset")
            def finish(self):
                pass
        given = []

        class Pool:
            def acquire(self, timeout, deadline, reusable=True):
                given.append(deadline)
                return Conn(), len(given) == 1
            def release(self, *a):
                pass
        p = object.__new__(h.Protect)
        p.host, p.key, p.timeout, p._pool = "console", "k", 1, Pool()
        with self.assertRaises(h.ProtectError):
            p._send("GET", "/a", None, None, deadline=4)
        self.assertEqual(len(given), 2)
        self.assertLessEqual(given[1], 4 - 1.2 + 0.05)
        # With less than RETRY_NEEDS left, no second try at all.
        given.clear()
        with self.assertRaises(h.ProtectError):
            p._send("GET", "/a", None, None, deadline=2.5)
        self.assertEqual(len(given), 1)


class JpegPaddingTests(unittest.TestCase):
    def test_padding_is_bounded_and_cheap(self):
        picture = h.is_complete_jpeg
        body = b"\xff\xd8" + b"\0" * (16 * 1024 * 1024)
        started = time.process_time()
        self.assertFalse(picture(body))
        self.assertLess(time.process_time() - started, 0.3)
        # Up to JPEG_MAX_PADDING of zeros after the end marker is still a
        # picture to look at (jpeg_size_ok decides the rest).
        with mock.patch.object(h, "jpeg_size_ok", return_value=True):
            self.assertTrue(picture(b"\xff\xd8xx\xff\xd9" + b"\0" * h.JPEG_MAX_PADDING))
            self.assertFalse(picture(b"\xff\xd8xx\xff\xd9" + b"\0" * (h.JPEG_MAX_PADDING + 1)))
            self.assertTrue(picture(b"\xff\xd8\xff\xd9"))


class TimelineConfigTests(unittest.TestCase):
    def test_an_older_config_never_replaces_a_newer_one(self):
        server = h.TimelineServer({"consoles": []}, out=io.StringIO(), folder=tempfile.mkdtemp())
        stamps = iter([1, 2])
        loads = iter([{"consoles": [{"id": "older"}]}, {"consoles": [{"id": "newer"}]}])
        gate = threading.Event()
        order = []

        def load_config(api_keys=True):
            config = next(loads)
            order.append(config["consoles"][0]["id"])
            if config["consoles"][0]["id"] == "older":
                gate.wait(1)        # the older load is slow
            return config
        with mock.patch.object(server, "stamp", side_effect=lambda: next(stamps, 2)), \
             mock.patch.object(h, "load_config", load_config), \
             mock.patch.object(h, "demo_on", return_value=False):
            first = threading.Thread(target=server.refresh_config)
            first.start()
            time.sleep(0.2)
            second = threading.Thread(target=server.refresh_config)
            second.start()
            time.sleep(0.2)
            gate.set()
            first.join(5)
            second.join(5)
        self.assertEqual([c["id"] for c in server.config["consoles"]], ["newer"])


class AlertListenerConfigTests(unittest.TestCase):
    def test_a_config_change_makes_the_listener_save(self):
        # The save is what prunes a removed console's alerts.
        listener = h.AlertListener.__new__(h.AlertListener)
        listener.prefs_stamp, listener.config, listener.dirty = None, None, False
        with mock.patch.object(h, "load_config", return_value={"consoles": []}), \
             mock.patch.object(h, "load_prefs", return_value={"notify": True}), \
             mock.patch.object(h, "armed_cameras", return_value={}):
            listener.refresh()
        self.assertTrue(listener.dirty)


class WatchLiveTests(unittest.TestCase):
    def test_a_shell_that_never_answers_is_not_waited_on(self):
        listener = h.AlertListener.__new__(h.AlertListener)
        listener.listening = 0

        async def notify(*a, **k):
            return "live"

        async def run():
            proc = await asyncio.create_subprocess_exec("sleep", "60")
            with mock.patch.object(asyncio, "create_subprocess_exec", mock.AsyncMock(return_value=proc)):
                await listener.send_notification({}, {"name": "Cam", "consoleName": "C", "uid": "c1_x"},
                                                 {"kind": "person", "start": time.time()})
            return proc.returncode
        with mock.patch.object(h, "send_desktop_notification", notify), \
             mock.patch.object(h, "alert_image_path", return_value=None), \
             mock.patch.object(h.shutil, "which", return_value="/usr/bin/omarchy-shell"), \
             mock.patch.object(h, "SHELL_CALL_SECONDS", 0.5):
            started = time.monotonic()
            code = asyncio.run(run())
        self.assertLess(time.monotonic() - started, 5)
        self.assertIsNotNone(code)      # killed and reaped
