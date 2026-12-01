"""Check the speaker and the microphone with the same settings as the app.

Run from the project root:

    python examples/audio_check.py                  # check speaker and microphone
    python examples/audio_check.py --find-speaker   # find which output you can hear

The check lists the audio devices, plays a short tone (24 kHz, like the tutor's
voice), records 3 seconds from the microphone (16 kHz, like the app) and plays
the recording back.

--find-speaker plays the tone on each output device in turn and asks whether
you heard it; it then prints the HANDY_OUTPUT_DEVICE line to put in .env.
"""
import array
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import sounddevice as sd  # noqa: E402

from handy_helper import (INPUT_SAMPLE_RATE, OUTPUT_SAMPLE_RATE, SPEECH_RMS,  # noqa: E402
                          audio_device)


def describe(device, kind):
    info = sd.query_devices(device, kind)
    host = sd.query_hostapis(info["hostapi"])["name"]
    return f"{info['name']} ({host})"


def tone(rate, seconds=1.0):
    samples = int(rate * seconds)
    return array.array("h", (int(8000 * math.sin(2 * math.pi * 440 * i / rate))
                             for i in range(samples))).tobytes()


def play(device, rate, data):
    with sd.RawOutputStream(device=device, samplerate=rate, channels=1, dtype="int16") as out:
        out.write(data)


def find_speaker():
    """Play a tone on every output device until the user hears one."""
    devices = [(i, d) for i, d in enumerate(sd.query_devices()) if d["max_output_channels"] > 0]
    print("Playing a short tone on each output device. Answer y when you hear it.\n")
    for native in (False, True):
        if native:
            print("\nNone was heard at the app's rate (24000 Hz). Trying each device's own rate...\n")
        for index, info in devices:
            rate = int(info["default_samplerate"]) if native else OUTPUT_SAMPLE_RATE
            if native and rate == OUTPUT_SAMPLE_RATE:
                continue
            label = f"{index}: {info['name']} ({sd.query_hostapis(info['hostapi'])['name']})"
            try:
                play(index, rate, tone(rate, 0.8))
            except Exception as error:
                print(f"  {label}: can't play at {rate} Hz ({error})")
                continue
            if input(f"  {label} at {rate} Hz: heard it? [y/N] ").strip().lower() in ("y", "yes"):
                if native:
                    print(f"\nDevice {index} only plays at {rate} Hz, not at the app's 24000 Hz.")
                    print("The app needs resampling for this device; report this result.")
                else:
                    print(f"\nFound it. Add this line to .env:\n\n    HANDY_OUTPUT_DEVICE={index}\n")
                return
    print("\nNo output device was heard. Check that the speakers are connected, not muted,")
    print("and that the volume is up (Windows: the speaker icon in the taskbar).")


def check():
    mic, speaker = audio_device("HANDY_INPUT_DEVICE"), audio_device("HANDY_OUTPUT_DEVICE")
    print(sd.query_devices())
    print()
    print("Microphone:", describe(mic, "input"))
    print("Speaker:   ", describe(speaker, "output"))

    print("\n1) Playing a tone for 1 second...")
    play(speaker, OUTPUT_SAMPLE_RATE, tone(OUTPUT_SAMPLE_RATE))
    print("   Did you hear it? If not, run:  python examples/audio_check.py --find-speaker")

    print("\n2) Recording 3 seconds: say something now...")
    with sd.RawInputStream(device=mic, samplerate=INPUT_SAMPLE_RATE, channels=1, dtype="int16") as inp:
        data, _overflowed = inp.read(3 * INPUT_SAMPLE_RATE)
    samples = array.array("h", bytes(data))
    rms = math.sqrt(sum(s * s for s in samples) / len(samples))
    peak = max(abs(s) for s in samples)
    print(f"   Level: RMS {rms:.0f}, peak {peak} (the app treats RMS above {SPEECH_RMS} as speech)")
    if peak == 0:
        print("   Complete silence: the microphone is blocked or the wrong device.")
        print("   On Windows: Settings > Privacy & security > Microphone >")
        print("   turn on 'Let desktop apps access your microphone'.")
    elif rms < SPEECH_RMS:
        print("   Very quiet: speak closer, raise the mic level, or pick another device.")

    print("\n3) Playing the recording back...")
    play(speaker, INPUT_SAMPLE_RATE, bytes(data))
    print("\nDone. To use other devices, set HANDY_INPUT_DEVICE / HANDY_OUTPUT_DEVICE in .env")
    print("to a number from the list above or part of the device name.")


if __name__ == "__main__":
    find_speaker() if "--find-speaker" in sys.argv else check()
