import math
import os
import random
import sys
import signal
import subprocess
import threading
import time
import cv2
import requests
from picamera2 import Picamera2

from helpers.colormod import (ColorFinder, bump_color_tolerance, cycle_channel, apply_center_change, mask_values_from_center, overlay_legend_on_frame, legend_block)
from helpers.main_logger import logger, application_error_handler
from helpers.update_runner import handle_update_command
from helpers import version_manager

try:
    from helpers.rasp_servo import ServoKit, ServoUnavailableError
except Exception as ex:
    ServoKit = None
    ServoUnavailableError = Exception
    logger.info("Servo module unavailable: %s", ex)

DEVICE_KEY = os.getenv("RASP_DEVICE_KEY", "").strip() # Add your DEVICE_KEY generated from the server in the double quotes as an environment variable or in the double quotes.
if not DEVICE_KEY:
    raise RuntimeError("Missing RASP_DEVICE_KEY. Run ./install.sh YOUR_DEVICE_KEY before starting.")

APP_VERSION = version_manager.current_version()
DEVICE_MODE = version_manager.detect_device_mode()

# Must run before the camera is initialized so two coexisting versions never fight over the picamera2 device.
if version_manager.startup_decision() == "exit_silently":
    logger.info("startup gate: a newer version is healthy -- stepping aside")
    sys.exit(0)

SERVER_BASE_URL = "https://www.codalata.com/modules/device/rasp_camera"
UPLOAD_URL = f"{SERVER_BASE_URL}/upload_frame"
POLL_EVENT_URL = f"{SERVER_BASE_URL}/poll_event"
UPLOAD_PICTURE_URL = f"{SERVER_BASE_URL}/upload_picture"
UPLOAD_TIMELINE24_URL = f"{SERVER_BASE_URL}/upload_timeline24"


VIEWER_FPS = 12
IDLE_FPS = 2
JPEG_QUALITY = 80
CAMERA_BUFFERS = 4 # A frame rate change waits for the queued buffers, so fewer buffers wake the stream faster.
FRESH_FRAME_TIMEOUT_SECONDS = 10
CAMERA_STALL_SECONDS = 60
VIEWER_STALE_SECONDS = 20
POLL_INTERVAL_MAX_SECONDS = 5 # Commands older than 5 seconds are dropped, so polls never sit further apart.
POLL_RETRY_MAX_SECONDS = 8
POLL_REFUSED_RETRY_MAX_SECONDS = 300
UPDATE_PROOF_SECONDS = 600

stream_enabled = True
viewer_active = False
timeline_enabled = True
update_running = False
poll_interval = 1.0
last_command_id = 0
last_transient_seq = 0
poll_failures = 0
last_poll_ok = time.monotonic()
last_capture_ok = time.monotonic()

manual_control_enabled = True
opencv_tracking_enabled = False
lock_object_enabled = False
debug_enabled = False
basic_detection_enabled = False
color_filter_enabled = False
show_color_legend = False

# ---------------------------
# Color Filtering and Tolerance
# ---------------------------
color_space = "HSV"
color_center = (120, 120, 120)
color_tol = 0
color_channel_selected = "ALL"
color_finder = ColorFinder(color_type=color_space)
color_finder.set_center(color_center)
color_finder.set_tolerance((color_tol, color_tol, color_tol))
color_finder.enable_tolerance(True)
# ---------------------------
# Initialize Frame Lock
# ---------------------------
shutdown_event = threading.Event()
server_reached = threading.Event()
camera_working = threading.Event()
frame_ready = threading.Condition()
latest_jpeg = None
latest_frame_id = 0
stills_waiting = 0
# ---------------------------
# Initialize Camera
# ---------------------------
picam2 = Picamera2()
config = picam2.create_video_configuration(main={"format": "RGB888", "size": (1280, 1024)}, buffer_count=CAMERA_BUFFERS)
picam2.configure(config)
picam2.set_controls({"FrameRate": VIEWER_FPS})
camera_fps = VIEWER_FPS
picam2.start()
# ---------------------------
# Initialize Sessions
# ---------------------------
upload_session = requests.Session()
poll_session = requests.Session()
# ---------------------------
# Initialize Servo
# ---------------------------
servo_lock = threading.Lock()
try:
    # Center file lives in the parent dir so a saved center survives the self-update's fresh clone.
    rasp_servokit = ServoKit(2, os.path.join(version_manager.parent_dir(), ".servo_center.json")) if ServoKit else None
except ServoUnavailableError as ex:
    rasp_servokit = None
    logger.info("Servo unavailable: %s", ex)
except Exception:
    rasp_servokit = None
    logger.exception("Servo initialization failed")
PAN_ANGLE = rasp_servokit.center[0] if rasp_servokit else 0
TILT_ANGLE = rasp_servokit.center[1] if rasp_servokit else 0

def build_session():
    global DEVICE_KEY
    session = requests.Session()
    adapter = requests.adapters.HTTPAdapter(pool_connections=2,pool_maxsize=2,max_retries=0)
    session.mount("https://", adapter)
    session.headers.update({
        "X-Device-Key": DEVICE_KEY,
        "X-Device-Version": APP_VERSION,
        "X-Device-Mode": DEVICE_MODE,
        "User-Agent": "cam-client/1.0",
        "Connection": "keep-alive",
    })
    return session

def reset_poll_session():
    global poll_session
    try:
        poll_session.close()
    except Exception:
        pass
    poll_session = build_session()

def reboot_device():
    logger.info("reboot_device received — rebooting now")
    try:
        subprocess.Popen(['/usr/bin/sudo', '/sbin/reboot'])
    except Exception as e:
        logger.error(f"Failed to reboot: {e}", exc_info=True)

def seconds_to_next_hour():
    return 3600 - int(time.time()) % 3600

def move_servo(label, port, delta):
    global PAN_ANGLE, TILT_ANGLE
    if rasp_servokit is None:
        logger.debug("%s ignored. Servo unavailable.", label)
        return
    try:
        with servo_lock:
            fallback = PAN_ANGLE if port == 0 else TILT_ANGLE
            current_angle = rasp_servokit.getAngle(port)
            new_angle = (fallback if current_angle is None else current_angle) + delta
            rasp_servokit.setAngle(port, new_angle)
            commanded_angle = rasp_servokit.getAngle(port)
            if commanded_angle is not None:
                new_angle = commanded_angle
        if port == 0:
            PAN_ANGLE = new_angle
            logger.debug("%s pan=%s", label, PAN_ANGLE)
        else:
            TILT_ANGLE = new_angle
            logger.debug("%s tilt=%s", label, TILT_ANGLE)
    except Exception:
        logger.exception("Servo move failed. label=%s port=%s delta=%s", label, port, delta)

# The SG90 pair fitted 2026-12-16 is mounted mirrored: these signs make each button move the picture its own way.
def move_left():
    move_servo("LEFT", 1, 5)

def move_right():
    move_servo("RIGHT", 1, -5)

def move_up():
    move_servo("UP", 0, -5)

def move_down():
    move_servo("DOWN", 0, 5)

def reset_servos():
    global PAN_ANGLE, TILT_ANGLE
    if rasp_servokit is None:
        logger.info("Manual: Center ignored. Servo unavailable.")
        return
    try:
        logger.info("Manual: Move to center.")
        with servo_lock:
            rasp_servokit.resetAll()
            PAN_ANGLE = rasp_servokit.getAngle(0) or PAN_ANGLE
            TILT_ANGLE = rasp_servokit.getAngle(1) or TILT_ANGLE
    except Exception:
        logger.exception("Servo center failed")

def set_center():
    if rasp_servokit is None:
        logger.info("Manual: Set center ignored. Servo unavailable.")
        return
    try:
        with servo_lock:
            rasp_servokit.saveCenter({0: PAN_ANGLE, 1: TILT_ANGLE})
        logger.info("Manual: Center saved. pan=%s tilt=%s", rasp_servokit.center[0], rasp_servokit.center[1])
    except Exception:
        logger.exception("Servo set center failed")

# Yes / No gestures: two full swings each side of the saved center, then back to it; one at a time, in its own thread.
GESTURE_SWING_DEGREES = 45
GESTURE_SECONDS = 1.8
GESTURE_STEP_SECONDS = 0.02
gesture_thread = None

def run_gesture(label, port):
    global PAN_ANGLE, TILT_ANGLE
    center = rasp_servokit.center[port]
    steps = int(GESTURE_SECONDS / GESTURE_STEP_SECONDS)
    try:
        for i in range(1, steps + 1):
            if shutdown_event.is_set():
                break
            with servo_lock:
                rasp_servokit.setAngle(port, center + GESTURE_SWING_DEGREES * math.sin(4 * math.pi * i / steps))
            time.sleep(GESTURE_STEP_SECONDS)
        with servo_lock:
            rasp_servokit.setAngle(port, center)
        if port == 0:
            PAN_ANGLE = center
        else:
            TILT_ANGLE = center
        logger.info("Manual: %s gesture done.", label)
    except Exception:
        logger.exception("Servo %s gesture failed", label)

def start_gesture(label, port):
    global gesture_thread
    if rasp_servokit is None:
        logger.info("Manual: %s ignored. Servo unavailable.", label)
        return
    if gesture_thread is not None and gesture_thread.is_alive():
        logger.info("Manual: %s ignored. A gesture is still running.", label)
        return
    gesture_thread = threading.Thread(target=run_gesture, args=(label, port), daemon=True)
    gesture_thread.start()

# Port 0 tilts (Up / Down) and port 1 pans (Left / Right): YES nods, NO shakes.
def nod_yes():
    start_gesture("YES", 0)

def shake_no():
    start_gesture("NO", 1)

def toggle_stream():
    global stream_enabled
    stream_enabled = not stream_enabled
    logger.info(f"STREAM toggled to {'ON' if stream_enabled else 'OFF'}")

def toggle_tracking():
    global opencv_tracking_enabled
    if stream_enabled:
        opencv_tracking_enabled = not opencv_tracking_enabled
        logger.info(f"OpenCV tracking toggled to {'ON' if opencv_tracking_enabled else 'OFF'}")
    else:
        logger.info("Cannot toggle tracking because stream is OFF")

def toggle_manual_control():
    global manual_control_enabled, opencv_tracking_enabled
    manual_control_enabled = not manual_control_enabled
    if manual_control_enabled:
        opencv_tracking_enabled = False
        logger.info("Manual control enabled; OpenCV tracking disabled")
    else:
        logger.info("Manual control disabled; automatic tracking allowed")

def toggle_debug():
    global debug_enabled
    debug_enabled = not debug_enabled
    logger.info(f"Debug mode toggled to {'ON' if debug_enabled else 'OFF'}")

def toggle_lock_object():
    global lock_object_enabled
    lock_object_enabled = not lock_object_enabled
    logger.info(f"Object lock toggled to {'ON' if lock_object_enabled else 'OFF'}")

def toggle_basic_detection():
    global basic_detection_enabled
    basic_detection_enabled = not basic_detection_enabled
    logger.info(f"Basic detection toggled to {'ON' if basic_detection_enabled else 'OFF'}")

def toggle_color_filter():
    global color_filter_enabled
    color_filter_enabled = not color_filter_enabled
    logger.info(f"Color filter toggled to {'ON' if color_filter_enabled else 'OFF'}")

def toggle_color_legend():
    global show_color_legend
    show_color_legend = not show_color_legend
    logger.info(f"Color legend toggled to {'ON' if show_color_legend else 'OFF'}")

def cycle_color_space():
    global color_space, color_center
    order = ["HSV", "BGR", "LAB"]
    try:
        idx = order.index(color_space)
    except ValueError:
        idx = 0
    next_space = order[(idx + 1) % len(order)]
    color_finder.set_color_type(next_space)
    color_space = next_space
    a, b, c = color_center
    if color_space == "HSV":
        a = min(a, 179)
    color_center = (a, b, c)
    color_finder.set_center(color_center)
    logger.info(f"Color space set to {color_space} center={color_center}")

def cycle_color_channel():
    global color_channel_selected
    color_channel_selected = cycle_channel(color_channel_selected)
    logger.info(f"Channel selected: {color_channel_selected}")

def adjust_color_center(delta):
    global color_center
    color_center = apply_center_change(color_finder=color_finder,color_space=color_space,color_center=color_center,which=color_channel_selected,delta=delta)
    logger.info(f"Color center now: {color_center} selected={color_channel_selected}")

def bump_tolerance(step=1):
    global color_tol
    color_tol = bump_color_tolerance(color_finder, color_tol, tol_step=step)
    logger.info(f"Tolerance now: {color_tol}")

def execute_command(command):
    normalized = (command or "").strip().lower()
    command_map = {
        "left": move_left,
        "right": move_right,
        "up": move_up,
        "down": move_down,
        "w": move_up,
        "a": move_left,
        "s": move_down,
        "d": move_right,
        "r": reset_servos,
        "c": set_center,
        "1": toggle_stream,
        "2": toggle_tracking,
        "3": toggle_manual_control,
        "4": toggle_debug,
        "5": toggle_lock_object,
        "6": toggle_basic_detection,
        "7": toggle_color_filter,
        "8": toggle_color_legend,
        "9": cycle_color_space,
        "y": cycle_color_channel,
        "i": lambda: adjust_color_center(2),
        "u": lambda: adjust_color_center(-2),
        "t": bump_tolerance,
        "toggle_stream": toggle_stream,
        "toggle_tracking": toggle_tracking,
        "toggle_manual": toggle_manual_control,
        "toggle_debug": toggle_debug,
        "toggle_lock": toggle_lock_object,
        "toggle_basic_detection": toggle_basic_detection,
        "toggle_color_filter": toggle_color_filter,
        "toggle_color_legend": toggle_color_legend,
        "cycle_color_space": cycle_color_space,
        "cycle_color_channel": cycle_color_channel,
        "color_center_up": lambda: adjust_color_center(2),
        "color_center_down": lambda: adjust_color_center(-2),
        "tolerance_up": bump_tolerance,
        "reset": reset_servos,
        "center": reset_servos,
        "set_center": set_center,
        "yes": nod_yes,
        "no": shake_no,
        "snap": take_still,
        "reboot": reboot_device,
    }
    action = command_map.get(normalized)
    if action is None:
        logger.warning(f"Unknown command received: {command}")
        return
    action()

WIFI_FAIL_THRESHOLD = 3
WIFI_REBOOT_COOLDOWN_SECONDS = 1800
WIFI_POLL_FRESH_SECONDS = 90
# Stamp lives in the parent dir so it survives the self-update's fresh sibling clone (only .env is carried over).
WIFI_REBOOT_STAMP = os.path.join(version_manager.parent_dir(), ".wifi_reboot_stamp")

def connectivity_ok():
    try:
        return requests.get("https://www.google.com", timeout=10).status_code < 500
    except requests.exceptions.RequestException:
        return False

def detect_network_stack():
    # Restart only the unit that OWNS wlan0 - dhcpcd runs its own wpa_supplicant; a second instance cripples wlan0.
    for unit in ("NetworkManager", "dhcpcd"):
        if subprocess.run(['systemctl', 'is-active', '--quiet', unit], timeout=5).returncode == 0:
            return unit
    return None

def restart_wifi_event():
    unit = detect_network_stack()
    if unit is None:
        raise RuntimeError("no active NetworkManager or dhcpcd unit found")
    logger.info(f"restart_wifi_event: restarting {unit}...")
    # timeout guards a wedged stack hanging the restart forever; TimeoutExpired escalates like any failure.
    result = subprocess.run(['/usr/bin/sudo', 'systemctl', 'restart', unit], capture_output=True, text=True, timeout=45)
    if result.returncode != 0:
        raise RuntimeError(f"systemctl restart {unit} failed rc={result.returncode} stderr={result.stderr.strip()[:200]}")
    time.sleep(20)

def reboot_allowed():
    try:
        with open(WIFI_REBOOT_STAMP) as f:
            last = float(f.read().strip() or 0)
    except Exception:
        last = 0.0
    return time.time() - last >= WIFI_REBOOT_COOLDOWN_SECONDS

def attempt_restart_wifi(retries):
    for attempt in range(1, retries + 1):
        logger.info(f"Attempt {attempt} to restart WiFi...")
        try:
            restart_wifi_event()
        except Exception as e:
            logger.error(f"WiFi restart attempt {attempt} failed: {e}")
            time.sleep(5)
            continue
        if connectivity_ok():
            logger.info("WiFi restarted successfully")
            return
        logger.warning(f"WiFi restart attempt {attempt}: stack restarted but still no connectivity")
    if reboot_allowed():
        # Last resort - clears a crashed brcmfmac firmware. Stamp survives the reboot so an outage can't loop it.
        logger.critical("All WiFi restart attempts failed -- rebooting")
        try:
            with open(WIFI_REBOOT_STAMP, "w") as f:
                f.write(str(time.time()))
        except Exception as ex:
            logger.error(f"failed to write reboot stamp: {ex}")
        try:
            result = subprocess.run(['/usr/bin/sudo', '/sbin/reboot'], capture_output=True, text=True, timeout=15)
            if result.returncode != 0:
                raise RuntimeError(f"rc={result.returncode} stderr={result.stderr.strip()[:200]}")
        except Exception as ex:
            # Reboot never happened - un-burn the cooldown so the next cycle can try again.
            logger.critical(f"reboot command failed: {ex}")
            try:
                os.remove(WIFI_REBOOT_STAMP)
            except Exception:
                pass
    else:
        logger.critical("All WiFi restart attempts failed; reboot on cooldown -- retrying next cycle")

def back_off(max_seconds):
    global poll_failures
    poll_failures = min(poll_failures + 1, 9)
    # The random spread keeps cameras from all coming back at the same moment after a server outage.
    time.sleep(min(max_seconds, 2 ** poll_failures) * random.uniform(0.75, 1.25))

def run_update(payload_url):
    global update_running
    update_running = True
    try:
        handle_update_command(payload_url)
    finally:
        update_running = False

def poll_event():
    global last_command_id, last_transient_seq, viewer_active, timeline_enabled, poll_interval, poll_failures, last_poll_ok
    try:
        response = poll_session.get(POLL_EVENT_URL,params={"since": last_transient_seq, "_": str(int(time.time() * 1000))},timeout=(3, 5))
        response.raise_for_status()
        data = response.json()
        poll_failures = 0
        last_poll_ok = time.monotonic()
        server_reached.set()
        viewer_active = bool(data.get("viewer_active", False))
        timeline_enabled = bool(data.get("timeline_enabled", True))
        poll_interval = min(POLL_INTERVAL_MAX_SECONDS, max(1.0, int(data.get("poll_after_ms", 1000)) / 1000))
        command_id = int(data.get("command_id", 0))
        command = data.get("command", "none")
        if command_id > last_command_id:
            last_command_id = command_id
            if command == "update":
                run_update(data.get("payload_url", ""))
            elif command != "none":
                execute_command(command)

        entries = data.get("transient_entries", []) or []
        now = time.time()
        for entry in entries:
            seq = int(entry.get("seq", 0))
            if seq <= last_transient_seq:
                continue
            last_transient_seq = seq
            cmd = entry.get("cmd", "")
            ts = int(entry.get("ts", 0))
            if ts and now - ts > 5:
                logger.warning("Command %s ignored: %ds old. If this repeats, check the Pi clock.", cmd, now - ts)
                continue
            if cmd:
                execute_command(cmd)
    except requests.exceptions.JSONDecodeError as ex:
        logger.error(f"poll_event invalid json: {ex}")
        back_off(POLL_RETRY_MAX_SECONDS)
    except requests.exceptions.HTTPError as ex:
        status = ex.response.status_code
        logger.error(f"poll_event http error: status={status}, body={ex.response.text[:500]}")
        # Only the server's own "forbidden" means a refused key; any other 403 (a firewall) can clear at any moment.
        key_refused = status == 403 and '"forbidden"' in ex.response.text
        back_off(POLL_REFUSED_RETRY_MAX_SECONDS if key_refused else POLL_RETRY_MAX_SECONDS)
    except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as ex:
        logger.warning(f"poll_event network error: {ex}")
        reset_poll_session()
        back_off(POLL_RETRY_MAX_SECONDS)
    except Exception as ex:
        logger.error(f"poll_event unexpected error: {ex}", exc_info=True)
        back_off(POLL_RETRY_MAX_SECONDS)

# Without a recent good poll the last answer is not trusted, so the Pi stops streaming when it cannot reach the server.
def viewer_watching():
    return stream_enabled and viewer_active and time.monotonic() - last_poll_ok < VIEWER_STALE_SECONDS

# Asks the capture thread to encode the newest frame; None when the camera gives none in time.
def fresh_jpeg():
    global stills_waiting
    with frame_ready:
        start_id = latest_frame_id
        stills_waiting += 1
        try:
            arrived = frame_ready.wait_for(lambda: latest_frame_id > start_id, timeout=FRESH_FRAME_TIMEOUT_SECONDS)
            return latest_jpeg if arrived else None
        finally:
            stills_waiting -= 1

# Its own connection: the timeline and picture threads never share the live stream's session.
def post_image(url, jpeg_bytes):
    with build_session() as session:
        return session.post(url=url,data=jpeg_bytes,headers={"Content-Type": "image/jpeg"},timeout=(3, 10))

def upload_frame_event(jpeg_bytes, frame_id, enabled, pan, tilt):
    try:
        response = upload_session.post(
            url=UPLOAD_URL,
            params={"frame_id": frame_id,"enabled": "1" if enabled else "0","pan": pan ,"tilt": tilt},
            data=jpeg_bytes,
            headers={"Content-Type": "image/jpeg"},
            timeout=(3, 10)
        )
        response.raise_for_status()
        return True
    except Exception as ex:
        logger.error(f"upload_frame_request error: {ex}")
        time.sleep(1)
        return False

def next_timeline_wait():
    # Uploads spread over a few minutes so cameras do not all post at the top of the hour.
    return seconds_to_next_hour() + random.randint(30, 300)

def upload_timeline24_event(jpeg_bytes):
    try:
        response = post_image(UPLOAD_TIMELINE24_URL, jpeg_bytes)
        if response.status_code == 429:
            try:
                retry_after = int((response.json() or {}).get("retry_after", 60))
            except Exception:
                retry_after = 60
            logger.info(f"timeline24 rate limited, retry_after={retry_after}s")
            return max(retry_after, 60)
        if response.status_code == 403:
            logger.info(f"timeline24 disabled by server: {response.text[:200]}")
            return next_timeline_wait()
        response.raise_for_status()
        logger.info(f"timeline24 uploaded: {response.text[:200]}")
        return next_timeline_wait()
    except Exception as ex:
        logger.error(f"upload_timeline24 error: {ex}")
        return 120

def timeline_upload_process():
    logger.info("Starting timeline_upload_process")
    wait = 30
    while not shutdown_event.wait(wait):
        if not stream_enabled or not timeline_enabled:
            wait = 60
            continue
        jpeg_bytes = fresh_jpeg()
        if jpeg_bytes is None:
            logger.error("timeline24 skipped: the camera gave no new frame")
            wait = 120
            continue
        wait = upload_timeline24_event(jpeg_bytes)
    logger.info("timeline_upload_process exiting")

def take_still():
    logger.info("take_still requested")
    if not viewer_watching():
        logger.warning("take_still: no active viewer or the feed is off, skipping")
        return
    jpeg_bytes = fresh_jpeg()
    if jpeg_bytes is None:
        logger.error("take_still: the camera gave no new frame")
        return
    try:
        response = post_image(UPLOAD_PICTURE_URL, jpeg_bytes)
        response.raise_for_status()
        logger.info(f"take_still stored: {response.text}")
    except Exception as ex:
        logger.error(f"take_still error: {ex}")

def poll_command_process():
    logger.info("Starting poll_command_process")
    try:
        while True:
            started = time.monotonic()
            poll_event()
            time.sleep(max(0.1, poll_interval - (time.monotonic() - started)))
    except Exception as e:
        logger.error(f"Error in poll_command_process loop: {e}", exc_info=True)

def set_camera_fps(fps):
    global camera_fps
    if fps == camera_fps:
        return
    picam2.set_controls({"FrameRate": fps})
    camera_fps = fps
    logger.info("Camera set to %s frames a second", fps)

def publish_frame(frame):
    global latest_jpeg, latest_frame_id
    if show_color_legend:
        vals = mask_values_from_center(color_center, color_tol, color_space)
        legend = legend_block(color_space, vals, center=color_center, tol=(color_tol, color_tol, color_tol))
        frame = overlay_legend_on_frame(frame, legend, anchor="bl")
    ok, encoded = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), JPEG_QUALITY])
    if ok:
        with frame_ready:
            latest_frame_id += 1
            latest_jpeg = encoded.tobytes()
            frame_ready.notify_all()

def frame_capture_process():
    global last_capture_ok
    logger.info("Starting frame_capture_process")
    try:
        while True:
            started = time.monotonic()
            watching = viewer_watching()
            fps = VIEWER_FPS if watching else IDLE_FPS
            set_camera_fps(fps)
            frame = picam2.capture_array()
            last_capture_ok = time.monotonic()
            camera_working.set()
            if watching or (stream_enabled and stills_waiting):
                publish_frame(frame)
            time.sleep(max(0.0, 1.0 / fps - (time.monotonic() - started)))
    except Exception as e:
        logger.error(f"Error in frame_capture_process loop: {e}", exc_info=True)

def frame_upload_process():
    logger.info("Starting frame_upload_process")
    last_uploaded_frame_id = 0
    try:
        while True:
            if not viewer_watching():
                # Frames made before a viewer arrives count as sent, so nobody is shown an old picture.
                last_uploaded_frame_id = latest_frame_id
                time.sleep(0.25)
                continue
            with frame_ready:
                frame_ready.wait_for(lambda: latest_frame_id != last_uploaded_frame_id, timeout=0.25)
                current_frame_id = latest_frame_id
                jpeg_bytes = latest_jpeg
                pan = PAN_ANGLE
                tilt = TILT_ANGLE
                enabled = stream_enabled
            if current_frame_id == last_uploaded_frame_id:
                continue
            ok = upload_frame_event(jpeg_bytes=jpeg_bytes,frame_id=current_frame_id,enabled=enabled,pan=pan,tilt=tilt)
            if ok:
                last_uploaded_frame_id = current_frame_id
            else:
                time.sleep(0.25)
    except Exception as e:
        logger.error(f"Error in frame_upload_process loop: {e}", exc_info=True)

def connectivity_check_process():
    logger.info("Starting connectivity_check_process")
    max_retries = 3
    consecutive_failures = 0
    while True:
        try:
            # A working poll proves the link is up.
            if time.monotonic() - last_poll_ok < WIFI_POLL_FRESH_SECONDS or connectivity_ok():
                consecutive_failures = 0
            else:
                consecutive_failures += 1
                # One failed check can be upload congestion while a viewer streams - only recover on a real streak.
                logger.warning(f"Connectivity check failed ({consecutive_failures}/{WIFI_FAIL_THRESHOLD})")
                if consecutive_failures >= WIFI_FAIL_THRESHOLD:
                    attempt_restart_wifi(max_retries)
                    consecutive_failures = 0
        except Exception as e:
            logger.error(f"Unexpected error in connectivity check: {e}", exc_info=True)
        time.sleep(60)

def restart_if_camera_stalled():
    silent_seconds = time.monotonic() - last_capture_ok
    if silent_seconds < CAMERA_STALL_SECONDS or update_running:
        return
    logger.critical("No camera frame for %ds. Check the ribbon cable and power supply if this repeats.", silent_seconds)
    # A hung capture call cannot be stopped from inside; systemd starts a clean process. A manual run has nothing to restart it.
    if DEVICE_MODE == "service":
        os._exit(1)

# Keeps the previous version as a fallback until this one has reached the server and captured a frame.
def retire_old_versions():
    time.sleep(15)
    started = time.monotonic()
    while not (server_reached.is_set() and camera_working.is_set()):
        if time.monotonic() - started > UPDATE_PROOF_SECONDS and DEVICE_MODE == "service" and version_manager.fallback_waiting():
            # The third exit (about 30 minutes) marks this version unhealthy and the waiting one takes over (startup_decision).
            logger.critical("This version has not reached the server and captured a frame in %ds -- restarting", UPDATE_PROOF_SECONDS)
            os._exit(1)
        time.sleep(5)
    try:
        version_manager.cleanup_older_siblings()
    except Exception as ex:
        logger.error("cleanup_older_siblings failed: %s", ex)

def monitor_threads(threads, targets):
    while True:
        for thread_name, thread in threads.items():
            if thread is None or not thread.is_alive():
                logger.critical(f"Thread {thread_name} has stopped unexpectedly. Restarting...")
                threads[thread_name] = start_thread(targets[thread_name], thread_name)
        restart_if_camera_stalled()
        time.sleep(60)

def start_thread(target_function, thread_name):
    try:
        thread = threading.Thread(target=target_function, daemon=True, name=thread_name)
        thread.start()
        return thread
    except Exception as e:
        logger.critical(f"Failed to start thread {thread_name}: {e}", exc_info=True)
        return None

def main():
    global upload_session, poll_session
    logger.info("Starting main")
    signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
    upload_session = build_session()
    poll_session = build_session()
    targets = {
        "FrameUpload": frame_upload_process,
        "FrameCapture": frame_capture_process,
        "PollCommand": poll_command_process,
        "ConnectivityCheck": connectivity_check_process,
        "TimelineUpload": timeline_upload_process
    }
    threads = {name: start_thread(fn, name) for name, fn in targets.items()}
    threading.Thread(target=monitor_threads, args=(threads, targets), daemon=True).start()
    threading.Thread(target=retire_old_versions, daemon=True).start()
    try:
        while True:
            time.sleep(60)
    except KeyboardInterrupt:
        logger.info("KeyboardInterrupt received, shutting down.")
    finally:
        picam2.stop()
        logger.info("Application exiting...\n.....................................................................")

if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        application_error_handler(e)
