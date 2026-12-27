import os
import threading
import time

import serial
from serial.tools import list_ports

# USB vendor ids of the Arduino boards and their common USB-serial chips
# (genuine Arduino, CH340 clones, FTDI, CP210x).
ARDUINO_USB_VENDORS = {0x2341, 0x2A03, 0x1A86, 0x0403, 0x10C4}


def fingers_to_command(fingers):
    """The complete hand position, one character per finger: [0, 2] -> "10100"."""
    return "".join("1" if finger in fingers else "0" for finger in range(5))


def find_arduino_port():
    """Return the serial port to use: HAND_SERIAL_PORT, else the one Arduino found.

    Port names differ per system (/dev/ttyACM0 on Linux, COM3 on Windows), so
    the default is to look for the board instead of guessing a name.
    """
    configured = os.getenv("HAND_SERIAL_PORT")
    if configured:
        return configured
    ports = list(list_ports.comports())
    arduinos = [p for p in ports
                if p.vid in ARDUINO_USB_VENDORS or "arduino" in (p.description or "").lower()]
    if len(arduinos) == 1:
        print(f"Hand: using {arduinos[0].device} ({arduinos[0].description})")
        return arduinos[0].device
    found = ", ".join(f"{p.device} ({p.description})" for p in ports) or "none"
    reason = "No Arduino found" if not arduinos else "More than one possible Arduino"
    raise RuntimeError(f"{reason}. Serial ports: {found}. Set HAND_SERIAL_PORT in .env, e.g. COM3, "
                       "or run with --no-hand to try everything else without the hand.")


class HandControl:

    def __init__(self):

        # Serial access happens from worker threads (asyncio.to_thread), so
        # make sure only one command is on the wire at a time.
        self.lock = threading.Lock()

        self.arduino = serial.Serial(
            find_arduino_port(),
            115200,
            timeout=1
        )
        time.sleep(2)
        response = self.arduino.readline().decode().strip()
        if response != "HAND_READY":
            print(f"WARNING: unexpected Arduino greeting: {response!r}")


    def send_fingers(self, fingers):

        # Send the complete hand position, e.g. [0, 2] -> "10100".
        # The Arduino sets every finger to match, so the two sides can never
        # drift out of sync the way they could with toggle commands.
        command = fingers_to_command(fingers)

        try:
            with self.lock:
                self.arduino.write((command + "\n").encode())
                response = self.arduino.readline().decode(errors="replace").strip()
        except (serial.SerialException, OSError) as error:
            # e.g. a USB hiccup: report it and keep the conversation going
            print(f"WARNING: could not reach the hand ({error})")
            return

        if response != "OK":
            print(f"WARNING: Arduino did not confirm {command!r}: {response!r}")


    def close(self):
        with self.lock:
            try:
                self.arduino.close()
            except (serial.SerialException, OSError):
                pass


class SimulatedHand:
    """Stands in for the hand when there is no Arduino (run with --no-hand).

    Same interface as HandControl, no serial port: each command is printed,
    and the screen still shows the hand drawing for every gesture.
    """

    def __init__(self):
        print("Hand: simulated (no Arduino). Gestures show on the screen and in the log.")

    def send_fingers(self, fingers):
        print(f"Hand (simulated): {fingers_to_command(fingers)}")

    def close(self):
        pass
