import json
import os

class ServoUnavailableError(Exception):
    pass

class ServoKit(object):
    default_up_down = 135
    default_left_right = 110

    def __init__(self, num_ports, center_file=None):
        print("Initializing the servo...")
        try:
            from adafruit_servokit import ServoKit as AdafruitServoKit
        except Exception as ex:
            raise ServoUnavailableError("adafruit_servokit is not installed or cannot be imported") from ex
        try:
            self.kit = AdafruitServoKit(channels=16, frequency=50)
        except Exception as ex:
            raise ServoUnavailableError("Servo controller was not detected or could not be initialized") from ex
        self.num_ports = num_ports
        self.center_file = center_file
        self.center = {0: self.default_up_down, 1: self.default_left_right}
        self._load_center()
        for port in range(min(self.num_ports, 2)):
            self.kit.servo[port].set_pulse_width_range(1000, 2000)
        print("Initializing complete.")

    def _load_center(self):
        if not self.center_file or not os.path.isfile(self.center_file):
            return
        try:
            with open(self.center_file, "r") as f:
                saved = json.load(f)
            for port in (0, 1):
                min_angle, max_angle = self._limits_for_port(port) if port < self.num_ports else (0, 180)
                value = saved.get(str(port))
                if isinstance(value, (int, float)):
                    self.center[port] = max(min_angle, min(max_angle, value))
        except Exception as ex:
            print(f"Servo center file unreadable, using defaults: {ex}")

    def _validate_port(self, port):
        if port not in (0, 1):
            raise ValueError(f"Invalid servo port: {port}")
        if port >= self.num_ports:
            raise ValueError(f"Servo port {port} is outside configured port count {self.num_ports}")

    def _limits_for_port(self, port):
        self._validate_port(port)
        if port == 0:
            return 20, 180
        return 20, 170

    def setAngle(self, port, angle):
        min_angle, max_angle = self._limits_for_port(port)
        angle = max(min_angle, min(max_angle, angle))
        self.kit.servo[port].angle = angle

    def getAngle(self, port):
        self._validate_port(port)
        return self.kit.servo[port].angle

    def reset(self, port):
        self.setAngle(port, self.center[port])

    def resetAll(self):
        for port in range(min(self.num_ports, 2)):
            self.reset(port)

    # Saves the given angles as the new center; written to a temp file first so a power cut never leaves half a file.
    def saveCenter(self, angles):
        for port, angle in angles.items():
            if angle is not None:
                min_angle, max_angle = self._limits_for_port(port)
                self.center[port] = max(min_angle, min(max_angle, round(angle)))
        if not self.center_file:
            return
        tmp = self.center_file + ".tmp"
        with open(tmp, "w") as f:
            json.dump({str(p): a for p, a in self.center.items()}, f)
        os.replace(tmp, self.center_file)

def start():
    servoKit = ServoKit(2)

if __name__ == "__main__":
    start()
