"""Alerts: matching, the WebSocket client, and the listener end to end."""

import argparse
import asyncio
import base64
import hashlib
import io
import json
import os
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from helpers import helper as h


class Matching(unittest.TestCase):
    def test_smart_detections_match_armed_types_only(self):
        event = {"type": "smartDetectZone", "smartDetectTypes": ["animal", "person"]}
        self.assertEqual(h.alert_kind(event, ["person", "vehicle"]), "person")
        self.assertIsNone(h.alert_kind(event, ["vehicle"]))

    def test_empty_smart_add_does_not_match_yet(self):
        self.assertIsNone(h.alert_kind({"type": "smartDetectZone", "smartDetectTypes": []}, ["person"]))

    def test_ring_and_motion_need_arming(self):
        self.assertEqual(h.alert_kind({"type": "ring"}, ["ring"]), "ring")
        self.assertIsNone(h.alert_kind({"type": "motion"}, h.DEFAULT_TRIGGERS))
        self.assertEqual(h.alert_kind({"type": "motion"}, ["motion"]), "motion")

    def test_audio_and_other_events_never_match(self):
        self.assertIsNone(h.alert_kind({"type": "smartAudioDetect", "smartDetectTypes": ["alrmSpeak"]},
                                       list(h.ALERT_TRIGGERS)))

    def test_event_time_handles_milliseconds(self):
        self.assertEqual(h.event_time(1791700000000), 1791700000)
        self.assertEqual(h.event_time(1791700000), 1791700000)
        self.assertIsNone(h.event_time(None))
        # A console's numbers reach alerts.json and strftime: nothing absurd.
        for bad in (float("nan"), float("inf"), "Infinity", 1e300, -5, True, 12):
            self.assertIsNone(h.event_time(bad))


def unmask(frame):
    """Decode one masked client frame: (opcode, payload)."""
    length, i = frame[1] & 0x7F, 2
    if length == 126:
        length, i = int.from_bytes(frame[2:4], "big"), 4
    mask = frame[i:i + 4]
    return frame[0] & 0x0F, bytes(b ^ mask[j % 4] for j, b in enumerate(frame[i + 4:i + 4 + length]))


def server_frame(opcode, payload, fin=True):
    length = len(payload)
    head = bytes([(0x80 if fin else 0) | opcode])
    head += bytes([length]) if length < 126 else bytes([126]) + length.to_bytes(2, "big")
    return head + payload


class FakeWriter:
    def __init__(self):
        self.sent = []

    def write(self, data):
        self.sent.append(data)

    async def drain(self):
        pass


class WebSocketFrames(unittest.TestCase):
    def collect(self, data, idle=60):
        async def run():
            reader = asyncio.StreamReader()
            reader.feed_data(data)
            reader.feed_eof()
            writer = FakeWriter()
            out = []
            try:
                async for text in h.ws_messages(reader, writer, idle=idle):
                    out.append(text)
            except asyncio.IncompleteReadError:
                pass
            return out, writer.sent
        return asyncio.run(run())

    def test_client_frames_are_masked(self):
        frame = h.ws_frame(0x9, b"hello")
        self.assertTrue(frame[1] & 0x80)
        self.assertEqual(unmask(frame), (0x9, b"hello"))

    def test_text_fragments_and_ping(self):
        data = (server_frame(0x1, b'{"a":', fin=False) + server_frame(0x9, b"p")
                + server_frame(0x0, b"1}") + server_frame(0x8, b""))
        texts, sent = self.collect(data)
        self.assertEqual(texts, ['{"a":1}'])
        self.assertEqual([unmask(f) for f in sent], [(0xA, b"p")])

    def test_long_message(self):
        body = json.dumps({"x": "y" * 500}).encode()
        texts, _ = self.collect(server_frame(0x1, body) + server_frame(0x8, b""))
        self.assertEqual(texts, [body.decode()])

    def test_fragments_cannot_add_up_past_the_cap(self):
        chunk = b"x" * 60000
        data = server_frame(0x1, chunk, fin=False) + server_frame(0x0, chunk, fin=False) * 20
        with self.assertRaisesRegex(h.ProtectError, "too large"):
            self.collect(data)

    def test_oversized_control_frames_are_refused(self):
        with self.assertRaisesRegex(h.ProtectError, "control frame"):
            self.collect(server_frame(0x9, b"p" * 200))


class ListenerLifecycle(unittest.TestCase):
    def listener(self):
        listener = h.AlertListener()
        listener.alerts = []
        listener.config = {"consoles": []}
        listener.prefs_stamp = "fixed"   # keep refresh() from re-reading files
        listener.refresh = lambda: None
        listener.armed = {"nvr": {"cam1": {"uid": "nvr_cam1", "name": "Front Door",
                                            "consoleName": "NVR", "alerts": ["person", "ring"]}}}
        listener.save = lambda: None
        return listener

    def test_add_then_update_then_end(self):
        lst = self.listener()
        lst.handle("nvr", {"type": "add", "item": {"id": "e1", "modelKey": "event", "type": "smartDetectZone",
                                                   "device": "cam1", "start": 1791700000000, "smartDetectTypes": []}})
        self.assertEqual(lst.alerts, [])   # nothing classified yet
        # Updates may omit the device; the listener remembers it per event.
        lst.handle("nvr", {"type": "update", "item": {"id": "e1", "modelKey": "event", "type": "smartDetectZone",
                                                      "smartDetectTypes": ["person"]}})
        self.assertEqual([(a["kind"], a["camera"], a["end"]) for a in lst.alerts], [("person", "Front Door", None)])
        lst.handle("nvr", {"type": "update", "item": {"id": "e1", "end": 1791700012000}})
        self.assertEqual(lst.alerts[0]["end"], 1791700012)
        self.assertEqual(len(lst.alerts), 1)

    def test_unarmed_cameras_and_other_consoles_are_ignored(self):
        lst = self.listener()
        lst.handle("nvr", {"item": {"id": "e2", "type": "ring", "device": "cam9"}})
        lst.handle("gateway", {"item": {"id": "e3", "type": "ring", "device": "cam1"}})
        self.assertEqual(lst.alerts, [])

    def test_an_open_alert_is_closed_after_its_camera_is_disarmed(self):
        lst = self.listener()
        lst.save = lambda: None
        lst.handle("nvr", {"item": {"id": "e5", "type": "ring", "device": "cam1"}})
        self.assertIsNone(lst.alerts[0]["end"])
        del lst.armed["nvr"]["cam1"]
        lst.handle("nvr", {"item": {"id": "e5", "end": int(time.time() * 1000)}})
        self.assertIsNotNone(lst.alerts[0]["end"])
        # Nothing new is opened for it, and another console's event of
        # the same id closes nothing.
        lst.handle("nvr", {"item": {"id": "e6", "type": "ring", "device": "cam1"}})
        self.assertEqual(len(lst.alerts), 1)

    def test_doorbell_ring(self):
        lst = self.listener()
        lst.handle("nvr", {"item": {"id": "e4", "type": "ring", "device": "cam1", "start": 1791700000000}})
        self.assertEqual(lst.alerts[0]["kind"], "ring")

    def test_console_times_never_run_into_the_future(self):
        lst = self.listener()
        lst.handle("nvr", {"item": {"id": "f1", "type": "ring", "device": "cam1", "start": 4000000000000}})
        self.assertLessEqual(lst.alerts[0]["start"], time.time())
        lst.handle("nvr", {"item": {"id": "f1", "end": "x"}})
        lst.handle("nvr", {"item": {"id": "f1", "end": 4000000000000}})
        self.assertIsNone(lst.alerts[0]["end"])

    def test_a_flood_of_new_events_is_capped(self):
        lst = self.listener()
        for i in range(50):
            lst.handle("nvr", {"item": {"id": f"flood{i}", "type": "ring", "device": "cam1"}})
        self.assertEqual(len(lst.alerts), h.ALERTS_PER_MINUTE)

    def test_a_cleared_alert_does_not_come_back_with_its_events_next_update(self):
        lst = self.listener()
        item = {"id": "e7", "modelKey": "event", "type": "smartDetectZone", "device": "cam1",
                "smartDetectTypes": ["person"]}
        lst.handle("nvr", {"type": "add", "item": item})
        lst.alerts = []                      # cleared
        lst.handle("nvr", {"type": "update", "item": dict(item, smartDetectTypes=["person", "vehicle"])})
        self.assertEqual(lst.alerts, [])

    def test_one_console_cannot_touch_anothers_events(self):
        lst = self.listener()
        lst.armed["gw"] = {"cam9": {"uid": "gw_cam9", "name": "Yard", "consoleName": "GW", "alerts": ["person"]}}
        event = {"modelKey": "event", "type": "smartDetectZone", "start": 1791700000000}
        lst.handle("nvr", {"item": dict(event, id="e1", device="cam1", smartDetectTypes=[])})
        # Another console floods the listener with events, of unarmed
        # cameras and of an armed one: the first console's are not forgotten.
        for n in range(h.EVENTS_REMEMBERED + 50):
            lst.handle("gw", {"item": dict(event, id=f"x{n}", device="zz", smartDetectTypes=[])})
            lst.handle("gw", {"item": dict(event, id=f"y{n}", device="cam9", smartDetectTypes=[])})
        self.assertLessEqual(len(lst.event_cameras), h.EVENTS_REMEMBERED + 1)
        lst.handle("nvr", {"item": {"id": "e1", "modelKey": "event", "type": "smartDetectZone",
                                    "smartDetectTypes": ["person"]}})
        self.assertEqual([a["uid"] for a in lst.alerts], ["nvr_cam1"])
        # Nor can it end the other's alert by using its event's id...
        lst.handle("gw", {"item": dict(event, id="e1", device="cam9", end=1791700005000)})
        self.assertIsNone(lst.alerts[0]["end"])
        # ...and an event of its own with that id is its own.
        lst.handle("gw", {"item": dict(event, id="e1", device="cam9", smartDetectTypes=["person"])})
        self.assertEqual(sorted(a["uid"] for a in lst.alerts), ["gw_cam9", "nvr_cam1"])

    def test_a_slow_snapshot_does_not_hold_back_the_notification(self):
        lst = self.listener()
        lst.config = {"consoles": [{"id": "nvr"}, {"id": "gw"}]}
        told, release = [], threading.Event()
        lst.notify = lambda console_id, camera, alert: told.append((console_id, time.monotonic()))

        class Slow:
            def __init__(self, console, config):
                self.slow = console["id"] == "gw"

            def snapshot(self, camera_id):
                if self.slow:
                    release.wait(30)
                raise h.ProtectError("no picture")

        async def run():
            started = time.monotonic()
            cameras = [{"uid": f"gw_c{n}", "id": f"c{n}", "name": "Yard", "consoleName": "GW"} for n in range(12)]
            slow = [asyncio.ensure_future(lst.capture("gw", c, {"id": f"g{n}"})) for n, c in enumerate(cameras)]
            await asyncio.sleep(0.05)
            # Only a few of a console's pictures are ever taken or waited for at once.
            self.assertEqual(lst.capturing["gw"], h.CAPTURES_AT_ONCE + h.CAPTURES_WAITING)
            await lst.capture("nvr", {"uid": "nvr_cam1", "id": "cam1", "name": "Door", "consoleName": "NVR"},
                              {"id": "n1"})
            quick = time.monotonic() - started
            await asyncio.gather(*slow)
            waited = time.monotonic() - started
            release.set()
            return quick, waited

        with mock.patch.object(h, "Protect", Slow), mock.patch.object(h, "CAPTURE_WAIT", 0.3):
            quick, waited = asyncio.run(run())
        # The other console's alert was told of at once, and the slow
        # console's own after the short wait, not when its snapshots ended.
        self.assertLess(quick, 0.25)
        self.assertLess(waited, 2)
        self.assertEqual(len(told), 13)

    def test_malformed_messages_are_ignored(self):
        lst = self.listener()
        for message in ([], {"item": []}, {"item": {"id": "e9", "device": ["cam1"], "type": "ring"}},
                        {"item": {"id": "e9", "device": "cam1", "type": "smartDetectZone",
                                  "smartDetectTypes": 5}}):
            lst.handle("nvr", message)
        self.assertEqual(lst.alerts, [])
        self.assertEqual(h.event_kind({"type": "smartDetectZone", "smartDetectTypes": 5}), "motion")

    def test_unsafe_event_ids_are_dropped(self):
        # The ID names the alert's snapshot file, so a console must not be
        # able to point it anywhere else.
        lst = self.listener()
        for event_id in ("../../evil", "/tmp/evil", "a/b", "..", "x" * 65, "e 1"):
            lst.handle("nvr", {"item": {"id": event_id, "type": "ring", "device": "cam1"}})
        self.assertEqual(lst.alerts, [])


class AlertImages(unittest.TestCase):
    def test_paths_stay_in_the_alert_folder(self):
        self.assertEqual(h.alert_image_path("abc123.jpg"), os.path.join(h.ALERT_IMAGES_DIR, "abc123.jpg"))
        for name in ("../x.jpg", "/tmp/x.jpg", "a/b.jpg", "x.png", "", None, ".jpg"):
            self.assertEqual(h.alert_image_path(name), "")

    def test_capture_never_writes_outside_the_folder(self):
        listener = h.AlertListener()
        listener.config = {"consoles": [{"id": "nvr"}]}
        listener.save = lambda: None
        listener.notify = lambda *args: None
        alert = {"id": "../../escaped", "kind": "person", "start": 0}
        camera = {"uid": "nvr_cam1", "id": "cam1"}
        with mock.patch.object(h, "Protect") as protect:
            protect.return_value.snapshot.return_value = b"\xff\xd8jpeg\xff\xd9"
            asyncio.run(listener.capture("nvr", camera, alert))
        self.assertNotIn("image", alert)
        self.assertFalse(os.path.exists(os.path.join(h.ALERT_IMAGES_DIR, "../../escaped.jpg")))

    def test_saved_alerts_with_unsafe_ids_or_images_are_not_loaded(self):
        now = time.time()
        h.write_json(h.ALERTS_PATH, {"alerts": [
            {"id": "good", "start": now, "image": "good.jpg"},
            {"id": "../bad", "start": now},
            {"id": "ok", "start": now, "image": "../../home.jpg"},
        ]})
        alerts = h.load_alerts()
        self.assertEqual([(a["id"], a.get("image")) for a in alerts], [("good", "good.jpg"), ("ok", None)])

    def test_saved_alerts_with_impossible_times_are_repaired_or_dropped(self):
        # As an older version could write them: not valid JSON, but Python reads it.
        os.makedirs(os.path.dirname(h.ALERTS_PATH), exist_ok=True)
        with open(h.ALERTS_PATH, "w") as handle:
            handle.write('{"alerts": [{"id": "a", "start": Infinity}, {"id": "b", "start": %f, "end": NaN}]}'
                         % time.time())
        alerts = h.load_alerts()
        self.assertEqual([(a["id"], a["end"]) for a in alerts], [("b", None)])
        listener = h.AlertListener()
        listener.save()     # writes strict JSON again
        os.remove(h.ALERTS_PATH)


class AlertLog(unittest.TestCase):
    def test_clear_drops_older_alerts_and_their_snapshots(self):
        os.makedirs(h.ALERT_IMAGES_DIR, exist_ok=True)
        for name in ("old.jpg", "new.jpg", "stray.jpg"):
            open(os.path.join(h.ALERT_IMAGES_DIR, name), "wb").close()
        now = time.time()
        h.write_json(h.ALERTS_ACK_PATH, {"ackedAt": now - 50, "clearedAt": now - 50})
        listener = h.AlertListener()
        listener.alerts = [{"id": "a", "start": now - 100, "image": "old.jpg"},
                           {"id": "b", "start": now - 10, "image": "new.jpg"}]
        listener.save()
        self.assertEqual([a["id"] for a in listener.alerts], ["b"])
        self.assertEqual(sorted(os.listdir(h.ALERT_IMAGES_DIR)), ["new.jpg"])
        os.remove(h.ALERTS_ACK_PATH)

    def test_clear_works_when_the_runtime_directory_is_full(self):
        # Something else filled the session's runtime directory: the ack
        # cannot be written until the snapshots being cleared are gone.
        os.makedirs(h.ALERT_IMAGES_DIR, exist_ok=True)
        image = os.path.join(h.ALERT_IMAGES_DIR, "old.jpg")
        open(image, "wb").close()
        write = h.write_json

        def full(path, value):
            if os.path.exists(image):
                raise OSError(28, "No space left on device", path)
            write(path, value)
        args = argparse.Namespace(ack=False, clear=True, notify=None, camera=None)
        with mock.patch.object(h, "write_json", full):
            h.cmd_alert(args)
        self.assertFalse(os.path.exists(image))
        self.assertIn("clearedSeq", h.read_ack())
        # Still full after that: said plainly, where the panel can show it.
        err = io.StringIO()
        with mock.patch.object(h, "write_json", side_effect=OSError(28, "No space left on device",
                                                                    h.ALERTS_ACK_PATH)), \
                mock.patch.object(sys, "argv", ["eld-unifi-protect", "alert", "--clear"]), \
                mock.patch.object(h.signal, "signal"), \
                mock.patch.object(sys, "stderr", err), self.assertRaises(SystemExit) as stopped:
            h.main()
        self.assertEqual(stopped.exception.code, 1)
        self.assertIn(f"no space left in {h.RUNTIME_BASE}", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())
        os.remove(h.ALERTS_ACK_PATH)

    def test_clear_and_seen_follow_the_monotonic_clock(self):
        # The wall clock stepped back: this alert's wall time is "before" the
        # Clear, but it was opened after it, and stays.
        now, mono = time.time(), time.monotonic()
        h.write_json(h.ALERTS_ACK_PATH, {"ackedAt": now, "clearedAt": now,
                                         "ackedSeq": mono - 10, "clearedSeq": mono - 10})
        listener = h.AlertListener()
        listener.alerts = [{"id": "opened_after", "start": now - 600, "seq": mono, "image": None},
                           {"id": "opened_before", "start": now + 600, "seq": mono - 20, "image": None}]
        listener.save()
        # ...and one dated in the future but opened before the Clear goes.
        self.assertEqual([a["id"] for a in listener.alerts], ["opened_after"])
        os.remove(h.ALERTS_ACK_PATH)

    def test_alerts_without_seq_compare_wall_times(self):
        now = time.time()
        h.write_json(h.ALERTS_ACK_PATH, {"clearedAt": now - 60})
        self.assertTrue(h.cleared_by({"start": now - 120}, h.read_ack()))
        self.assertFalse(h.cleared_by({"start": now - 30}, h.read_ack()))
        os.remove(h.ALERTS_ACK_PATH)

    def test_day_old_alerts_expire(self):
        listener = h.AlertListener()
        listener.alerts = [{"id": "a", "start": time.time() - h.ALERTS_MAX_AGE - 5}]
        listener.save()
        self.assertEqual(listener.alerts, [])


class Notifications(unittest.TestCase):
    def listener(self, enabled=True):
        listener = h.AlertListener()
        listener.config = {"consoles": []}
        listener.notify_enabled = enabled
        listener.sent = []

        async def fake_send(console, camera, alert):
            listener.sent.append((camera["uid"], alert["kind"]))
        listener.send_notification = fake_send
        return listener

    def notify_twice(self, listener, uids):
        camera = {"uid": "", "id": "c", "name": "Door", "consoleName": "NVR"}

        async def run():
            for uid in uids:
                listener.notify("nvr", dict(camera, uid=uid), {"id": uid, "kind": "person", "start": 0})
            await asyncio.sleep(0)
        # Independent of whether this machine (or CI) has a session bus.
        with mock.patch.object(h, "session_bus_path", return_value="/run/user/0/bus"):
            asyncio.run(run())

    def test_at_most_one_notification_per_camera_per_minute(self):
        lst = self.listener()
        self.notify_twice(lst, ["nvr_a", "nvr_a", "nvr_b"])
        self.assertEqual(lst.sent, [("nvr_a", "person"), ("nvr_b", "person")])

    def test_notifications_can_be_turned_off(self):
        lst = self.listener(enabled=False)
        self.notify_twice(lst, ["nvr_a"])
        self.assertEqual(lst.sent, [])


@unittest.skipUnless(shutil.which("openssl"), "openssl is needed to make a test certificate")
class ListenerEndToEnd(unittest.TestCase):
    """A fake console serves the events WebSocket; the listener records alerts."""

    def test_events_over_pinned_websocket(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        cert, key = os.path.join(tmp, "c.pem"), os.path.join(tmp, "k.pem")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt",
                        "ec_paramgen_curve:prime256v1", "-nodes", "-keyout", key, "-out", cert,
                        "-days", "1", "-subj", "/CN=fake-console"], check=True, capture_output=True)
        with open(cert) as handle:
            pin = hashlib.sha256(ssl.PEM_cert_to_DER_cert(handle.read())).hexdigest()
        seen = {}

        async def console(reader, writer):
            head = (await reader.readuntil(b"\r\n\r\n")).decode()
            seen["request"] = head.split("\r\n")[0]
            seen["apikey"] = "X-API-KEY: secret-key" in head
            ws_key = next(l.split(":", 1)[1].strip() for l in head.split("\r\n")
                          if l.lower().startswith("sec-websocket-key:"))
            accept = base64.b64encode(hashlib.sha1((ws_key + h.WS_GUID).encode()).digest()).decode()
            writer.write(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                          f"Connection: Upgrade\r\nSec-WebSocket-Accept: {accept}\r\n\r\n").encode())
            for item in ({"id": "ev1", "modelKey": "event", "type": "smartDetectZone", "device": "cam1",
                          "start": int(time.time() * 1000) - 2000, "smartDetectTypes": []},
                         {"id": "ev1", "modelKey": "event", "type": "smartDetectZone", "device": "cam1",
                          "smartDetectTypes": ["vehicle"]},
                         {"id": "ev2", "modelKey": "event", "type": "motion", "device": "cam1",
                          "start": int(time.time() * 1000) - 1000}):
                writer.write(server_frame(0x1, json.dumps({"type": "add", "item": item}).encode()))
            await writer.drain()
            await asyncio.sleep(5)

        console_config = {"id": "nvr", "name": "NVR", "certSha256": pin, "apiKey": "secret-key"}

        async def run():
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            context.load_cert_chain(cert, key)
            server = await asyncio.start_server(console, "127.0.0.1", 0, ssl=context)
            port = server.sockets[0].getsockname()[1]
            listener = h.AlertListener()
            listener.alerts = []
            listener.config = {"consoles": [dict(console_config, host=f"127.0.0.1:{port}")]}
            listener.refresh = lambda: None
            listener.on_new_alert = lambda *args: None   # no snapshot or notification here
            listener.armed = {"nvr": {"cam1": {"uid": "nvr_cam1", "name": "Front Door",
                                                "consoleName": "NVR", "alerts": ["vehicle"]}}}
            task = asyncio.create_task(listener.watch_console("nvr"))
            for _ in range(50):
                await asyncio.sleep(0.05)
                if listener.alerts:
                    break
            await asyncio.sleep(0.2)
            task.cancel()
            server.close()
            return listener

        listener = asyncio.run(run())
        self.assertEqual(seen["request"], f"GET {h.EVENTS_WS_PATH} HTTP/1.1")
        self.assertTrue(seen["apikey"])
        self.assertEqual([(a["kind"], a["camera"]) for a in listener.alerts], [("vehicle", "Front Door")])
        self.assertEqual(listener.status["nvr"]["connected"], True)
        with open(h.ALERTS_PATH) as handle:
            self.assertEqual(json.load(handle)["alerts"][0]["kind"], "vehicle")


if __name__ == "__main__":
    unittest.main()
