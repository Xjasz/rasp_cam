import os
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests

FRAME = Mock(tobytes=lambda: b"jpeg")
CV2 = types.SimpleNamespace(IMWRITE_JPEG_QUALITY=1, imencode=Mock(return_value=(True, FRAME)))

# The Pi-only libraries are replaced, so these tests run on any machine with requests installed.
NO_SERVO = types.SimpleNamespace(ServoKit=None, ServoUnavailableError=Exception)
PI_MODULES = {"cv2": CV2, "numpy": Mock(), "picamera2": types.SimpleNamespace(Picamera2=Mock()), "helpers.rasp_servo": NO_SERVO}
with patch.dict(sys.modules, PI_MODULES):
    with patch.dict(os.environ, {"RASP_DEVICE_KEY": "fake-device-key-for-tests"}):
        import cam_main


class StopLoop(BaseException):
    pass


def reply(status=200, body=b"{}", **data):
    response = requests.Response()
    response.status_code = status
    response.json = lambda: data
    response._content = body
    return response


class CamTestCase(unittest.TestCase):
    def setUp(self):
        now = time.monotonic()
        self.set(stream_enabled=True, viewer_active=False, timeline_enabled=True, update_running=False, poll_interval=1.0)
        self.set(poll_failures=0, last_poll_ok=now, last_capture_ok=now, last_command_id=0, last_transient_seq=0)
        self.set(latest_jpeg=None, latest_frame_id=0, stills_waiting=0, camera_fps=cam_main.VIEWER_FPS, DEVICE_MODE="service")
        self.set(server_reached=threading.Event(), camera_working=threading.Event(), picam2=Mock(), poll_session=Mock())
        CV2.imencode.reset_mock()

    def set(self, **values):
        for name, value in values.items():
            p = patch.object(cam_main, name, value)
            p.start()
            self.addCleanup(p.stop)

    def run_loop(self, target, passes, on_sleep=None):
        count = 0

        def fake_sleep(seconds):
            nonlocal count
            count += 1
            if on_sleep:
                on_sleep(count, seconds)
            if count >= passes:
                raise StopLoop

        with patch.object(cam_main.time, "sleep", fake_sleep), self.assertRaises(StopLoop):
            target()


class CaptureTests(CamTestCase):
    def test_no_viewer_encodes_nothing_and_slows_the_camera(self):
        self.run_loop(cam_main.frame_capture_process, 5)
        CV2.imencode.assert_not_called()
        cam_main.picam2.set_controls.assert_called_once_with({"FrameRate": cam_main.IDLE_FPS})

    def test_viewer_arriving_and_leaving_switches_encoding_and_speed(self):
        def viewer(count, _seconds):
            cam_main.viewer_active = 2 <= count < 5
        self.run_loop(cam_main.frame_capture_process, 8, viewer)
        self.assertEqual(CV2.imencode.call_count, 3)
        speeds = [c.args[0]["FrameRate"] for c in cam_main.picam2.set_controls.call_args_list]
        self.assertEqual(speeds, [cam_main.IDLE_FPS, cam_main.VIEWER_FPS, cam_main.IDLE_FPS])

    def test_feed_off_encodes_nothing_even_with_a_viewer(self):
        self.set(viewer_active=True, stream_enabled=False, stills_waiting=1)
        self.run_loop(cam_main.frame_capture_process, 3)
        CV2.imencode.assert_not_called()

    def test_viewer_is_dropped_without_a_recent_good_poll(self):
        self.set(viewer_active=True, last_poll_ok=time.monotonic() - cam_main.VIEWER_STALE_SECONDS - 1)
        self.assertFalse(cam_main.viewer_watching())

    def test_fresh_jpeg_waits_for_a_new_frame(self):
        self.set(latest_jpeg=b"old", latest_frame_id=7)
        self.set(FRESH_FRAME_TIMEOUT_SECONDS=5)
        result = []
        waiter = threading.Thread(target=lambda: result.append(cam_main.fresh_jpeg()))
        waiter.start()
        while not cam_main.stills_waiting:
            time.sleep(0.01)
        cam_main.publish_frame(object())
        waiter.join(5)
        self.assertEqual((result, cam_main.stills_waiting), ([b"jpeg"], 0))

    def test_fresh_jpeg_never_returns_an_old_frame(self):
        self.set(latest_jpeg=b"old", latest_frame_id=7, FRESH_FRAME_TIMEOUT_SECONDS=0.05)
        self.assertIsNone(cam_main.fresh_jpeg())
        self.assertEqual(cam_main.stills_waiting, 0)


class UploadTests(CamTestCase):
    def test_new_viewer_never_gets_a_frame_from_an_earlier_view(self):
        self.set(latest_jpeg=b"old", latest_frame_id=7)
        new_frame = threading.Timer(0.1, cam_main.publish_frame, args=(object(),))

        def viewer_arrives(_count, _seconds):
            cam_main.viewer_active = True
            new_frame.start()
        with patch.object(cam_main, "upload_frame_event", side_effect=StopLoop) as upload:
            self.run_loop(cam_main.frame_upload_process, 5, viewer_arrives)
        new_frame.join()
        self.assertEqual(upload.call_args.kwargs["jpeg_bytes"], b"jpeg")

    def timeline(self, waits):
        event = Mock(wait=Mock(side_effect=[False] * waits + [True]))
        self.set(shutdown_event=event)
        cam_main.timeline_upload_process()
        return [c.args[0] for c in event.wait.call_args_list]

    def test_timeline_off_takes_and_sends_nothing(self):
        self.set(timeline_enabled=False)
        with patch.object(cam_main, "fresh_jpeg") as fresh, patch.object(cam_main, "post_image") as post:
            self.assertEqual(self.timeline(1), [30, 60])
        fresh.assert_not_called()
        post.assert_not_called()

    def test_timeline_sends_a_fresh_picture_then_waits_for_the_next_hour(self):
        self.set(seconds_to_next_hour=lambda: 1000, fresh_jpeg=lambda: b"new")
        with patch.object(cam_main, "post_image", return_value=reply()) as post:
            waits = self.timeline(1)
        post.assert_called_once_with(cam_main.UPLOAD_TIMELINE24_URL, b"new")
        self.assertTrue(1030 <= waits[1] <= 1300, waits)

    def test_timeline_waits_as_long_as_the_server_asks(self):
        with patch.object(cam_main, "post_image", return_value=reply(429, retry_after=900)):
            self.assertEqual(cam_main.upload_timeline24_event(b"new"), 900)

    def test_take_picture_needs_a_viewer_and_sends_a_fresh_frame(self):
        self.set(fresh_jpeg=lambda: b"new")
        with patch.object(cam_main, "post_image", return_value=reply()) as post:
            cam_main.take_still()
            post.assert_not_called()
            cam_main.viewer_active = True
            cam_main.take_still()
        post.assert_called_once_with(cam_main.UPLOAD_PICTURE_URL, b"new")

    def test_timeline_sends_nothing_when_the_camera_gives_no_frame(self):
        with patch.object(cam_main, "fresh_jpeg", return_value=None), patch.object(cam_main, "post_image") as post:
            self.assertEqual(self.timeline(1), [30, 120])
        post.assert_not_called()


class PollTests(CamTestCase):
    def poll(self, response):
        cam_main.poll_session.get.return_value = response
        with patch.object(cam_main.time, "sleep") as sleep:
            cam_main.poll_event()
        return sleep.call_args.args[0] if sleep.called else None

    def test_follows_the_server_interval_and_timeline_setting(self):
        self.poll(reply(viewer_active=False, poll_after_ms=3000, timeline_enabled=False))
        self.assertEqual((cam_main.poll_interval, cam_main.timeline_enabled), (3.0, False))
        self.assertTrue(cam_main.server_reached.is_set())

    def test_an_older_server_keeps_the_old_behaviour(self):
        self.poll(reply(viewer_active=True, command="none", command_id=0, transient_entries=[]))
        self.assertEqual((cam_main.poll_interval, cam_main.timeline_enabled, cam_main.viewer_active), (1.0, True, True))

    def test_interval_is_kept_inside_its_limits(self):
        for sent, used in ((0, 1.0), (999999, 5)):
            self.poll(reply(poll_after_ms=sent))
            self.assertEqual(cam_main.poll_interval, used)

    def test_only_a_refused_key_slows_down(self):
        refused = b'{"ok":false,"error":"forbidden"}'
        for status, body, longest in ((403, refused, 300), (403, b"<h1>Blocked</h1>", 8), (503, b"{}", 8)):
            self.set(poll_failures=0)
            waits = [self.poll(reply(status, body)) for _ in range(12)]
            self.assertTrue(longest * 0.75 <= waits[-1] <= longest * 1.25, waits)
            self.assertLess(waits[0], 3)

    def test_commands_run_once_and_old_ones_are_dropped(self):
        entries = [{"seq": 1, "cmd": "w", "ts": int(time.time())}, {"seq": 2, "cmd": "a", "ts": int(time.time()) - 60}]
        with patch.object(cam_main, "execute_command") as execute:
            for _ in range(2):
                self.poll(reply(command="r", command_id=5, transient_entries=entries))
        self.assertEqual([c.args[0] for c in execute.call_args_list], ["r", "w"])


class FakeServo:
    def __init__(self):
        self.center = {0: 135, 1: 110}
        self.angles = {0: [], 1: []}

    def setAngle(self, port, angle):
        self.angles[port].append(angle)


class GestureTests(CamTestCase):
    def setUp(self):
        super().setUp()
        self.servo = FakeServo()
        self.set(rasp_servokit=self.servo, gesture_thread=None, PAN_ANGLE=100, TILT_ANGLE=100)

    def gesture(self, command):
        with patch.object(cam_main.time, "sleep"):
            cam_main.execute_command(command)
            cam_main.gesture_thread.join(5)

    def swings(self, port):
        signs = [a > self.servo.center[port] for a in self.servo.angles[port] if abs(a - self.servo.center[port]) > 1e-6]
        return [s for i, s in enumerate(signs) if i == 0 or s != signs[i - 1]]

    def test_yes_nods_twice_over_the_full_swing_and_ends_at_center(self):
        self.gesture("yes")
        angles = self.servo.angles[0]
        self.assertEqual(self.servo.angles[1], [])
        self.assertEqual(len(angles), int(cam_main.GESTURE_SECONDS / cam_main.GESTURE_STEP_SECONDS) + 1)
        self.assertGreater(max(angles), 135 + cam_main.GESTURE_SWING_DEGREES - 1)
        self.assertLess(min(angles), 135 - cam_main.GESTURE_SWING_DEGREES + 1)
        self.assertEqual(self.swings(0), [True, False, True, False])
        self.assertEqual((angles[-1], cam_main.PAN_ANGLE), (135, 135))

    def test_no_shakes_the_pan_servo_twice_and_ends_at_center(self):
        self.gesture("no")
        self.assertEqual(self.servo.angles[0], [])
        self.assertEqual(self.swings(1), [True, False, True, False])
        self.assertEqual((self.servo.angles[1][-1], cam_main.TILT_ANGLE), (110, 110))

    def test_a_second_gesture_is_ignored_while_one_runs(self):
        hold = threading.Event()
        with patch.object(cam_main.time, "sleep", lambda seconds: hold.wait(5)):
            cam_main.execute_command("yes")
            first = cam_main.gesture_thread
            cam_main.execute_command("no")
            self.assertIs(cam_main.gesture_thread, first)
            hold.set()
            first.join(5)
        self.assertEqual(self.servo.angles[1], [])
        self.assertEqual(self.servo.angles[0][-1], 135)

    def test_without_a_servo_nothing_runs(self):
        self.set(rasp_servokit=None)
        cam_main.execute_command("yes")
        cam_main.execute_command("no")
        self.assertIsNone(cam_main.gesture_thread)


class RecoveryTests(CamTestCase):
    def setUp(self):
        super().setUp()
        self.exit = Mock(side_effect=StopLoop)
        p = patch.object(cam_main.os, "_exit", self.exit)
        p.start()
        self.addCleanup(p.stop)

    def test_stalled_camera_restarts_a_service_install(self):
        self.set(last_capture_ok=time.monotonic() - cam_main.CAMERA_STALL_SECONDS - 1)
        with self.assertRaises(StopLoop):
            cam_main.restart_if_camera_stalled()

    def test_no_restart_when_healthy_updating_or_manual(self):
        cam_main.restart_if_camera_stalled()
        self.set(last_capture_ok=time.monotonic() - 9999, update_running=True)
        cam_main.restart_if_camera_stalled()
        self.set(update_running=False, DEVICE_MODE="manual")
        cam_main.restart_if_camera_stalled()
        self.exit.assert_not_called()

    def test_old_version_stays_until_this_one_is_proven(self):
        def prove(count, _seconds):
            cleanup.assert_not_called()
            if count == 3:
                cam_main.server_reached.set()
                cam_main.camera_working.set()
        passes = iter(range(1, 99))
        with patch.object(cam_main.version_manager, "cleanup_older_siblings") as cleanup:
            with patch.object(cam_main.time, "sleep", side_effect=lambda seconds: prove(next(passes), seconds)):
                cam_main.retire_old_versions()
        cleanup.assert_called_once_with()

    def test_unproven_version_gives_way_only_to_a_waiting_fallback(self):
        self.set(UPDATE_PROOF_SECONDS=-1)
        with patch.object(cam_main.version_manager, "cleanup_older_siblings") as cleanup:
            with patch.object(cam_main.version_manager, "fallback_waiting", return_value=False):
                self.run_loop(cam_main.retire_old_versions, 4)
            self.exit.assert_not_called()
            with patch.object(cam_main.version_manager, "fallback_waiting", return_value=True):
                self.set(DEVICE_MODE="manual")
                self.run_loop(cam_main.retire_old_versions, 4)
                self.exit.assert_not_called()
                self.set(DEVICE_MODE="service")
                self.run_loop(cam_main.retire_old_versions, 4)
            self.exit.assert_called_once_with(1)
        cleanup.assert_not_called()

    def test_a_failed_update_turns_the_camera_check_back_on(self):
        with patch.object(cam_main, "handle_update_command", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                cam_main.run_update("url")
        self.assertFalse(cam_main.update_running)


class FallbackTests(unittest.TestCase):
    def test_fallback_is_an_older_version_holding_the_delay_marker(self):
        manager = cam_main.version_manager
        with tempfile.TemporaryDirectory() as parent:
            for name, version in (("rasp_cam", "1.4.5"), ("rasp_cam_1.4.6", "1.4.6"), ("rasp_cam_1.5.0", "1.5.0")):
                Path(parent, name).mkdir()
                Path(parent, name, "VERSION").write_text(version)
            with patch.object(manager, "install_dir", return_value=os.path.join(parent, "rasp_cam_1.4.6")):
                Path(parent, "rasp_cam_1.5.0", manager.DELAY_STARTUP_MARKER).touch()
                self.assertEqual([s["version"] for s in manager.older_siblings()], ["1.4.5"])
                self.assertFalse(manager.fallback_waiting())
                Path(parent, "rasp_cam", manager.DELAY_STARTUP_MARKER).touch()
                self.assertTrue(manager.fallback_waiting())


if __name__ == "__main__":
    unittest.main()
