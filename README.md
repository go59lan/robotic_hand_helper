# Robotic Hand Learning Platform

A voice tutor for young children that talks in Hebrew (Gemini Live) and shows
every number on a five-finger robotic hand and on a screen. It is built as a
**platform**: separate layers with small, documented interfaces, so a new
project can replace or extend one layer without touching the others.

```
 Child  ──voice──►  Python app  ◄──WebSocket──►  Gemini Live (cloud)
                    │        │
         screen events      serial "01111\n"
                    ▼        ▼
            Browser screen   Arduino Uno ──I²C + power──► Robotic hand
                                                         (Nano, servo driver,
                                                          5 servos, own supply)
```

| Layer | Interface | Change it to… |
|---|---|---|
| Hardware | Serial protocol (below) | drive the hand from any language, or plug in another hand |
| Hand control | `HandControl.send_fingers(fingers)` | use the hand from any Python program, no AI needed |
| AI and tools | Gemini Live function declarations | add tools, or swap the model |
| Content | `prompts/<name>.txt` | teach a different subject or play a game |
| Screen | WebSocket events | build another UI, a dashboard or a logger |

## Hardware

- **Arduino Uno** (outside the hand): connected to the computer by USB, runs
  [`handy_helper.ino`](handy_helper.ino). Upload it with the Arduino IDE (needs
  the *Adafruit PWM Servo Driver* library).
- **The hand**: an Arduino Nano and a servo driver at I²C address `0x40`, five
  servos, and its own power supply plugged into mains.
- **Data connector** between the Uno and the hand: `A4` (SDA), `A5` (SCL),
  `5V`, `GND`.
- Servo channels: `0` thumb, `1` index, `2` middle, `3` ring, `4` pinky.

## Setup and run

Needs Python 3.10 or newer and an internet connection (Gemini Live runs in the
cloud). Works on Windows and Linux.

1. **Arduino:** install the [Arduino IDE](https://www.arduino.cc/en/software),
   add the *Adafruit PWM Servo Driver* library (Library Manager), open
   `handy_helper.ino` (let the IDE move it into a `handy_helper` folder) and
   upload it to the Uno.
2. **Python libraries:** open a terminal in the project folder and run
   `pip install -r requirements.txt`.
3. **Settings:** copy `.env.example` to `.env` and put your Gemini API key in
   `MY_API_KEY`. Keep `.env` private; never share or commit it.
4. **Run:** `python handy_helper.py` (on Linux, `python3`).

Each session is written to `logs/session-<date>_<time>.txt` (UTF-8, opens in
Notepad with Hebrew intact): the child's and the tutor's words, every gesture
and caption, hint offers and muted turns. Useful for checking the tutor, and
because Windows terminals often can't show Hebrew.

The child's words come from a separate speech-to-text that is less accurate
than what Gemini itself understands, so a wrong line on the screen does not
mean Gemini misheard. Hide it with `HANDY_SHOW_CHILD_TEXT=0`.

The child's screen opens at `http://localhost:8080`. Stop with Ctrl+C or by
saying goodbye; the hand always closes on exit. To check the hand alone, with
no AI and no key: `python examples/count_to_five.py`.

### Without the hand (debug mode)

`python handy_helper.py --no-hand` runs everything except the Arduino and the
hand: microphone, speaker, Gemini, the screen (which draws the hand for every
gesture), the hint timer and the session log. Each hand command is printed
instead of sent, e.g. `Hand (simulated): 01111`. `HANDY_SIMULATE_HAND=1` in
`.env` does the same. It never switches on by itself, so a missing Arduino is
still reported as an error.

### If the tutor hears itself

The mic is muted while the tutor speaks. It reopens after the speaker's latency
(printed at startup as `Speaker latency: …`) plus `HANDY_ECHO_TAIL_SECONDS`,
and only once the room is quiet: the muted mic still measures the level, and
while the speakers can be heard (above `HANDY_ECHO_QUIET_RMS`) it waits, up to
2 seconds. This covers external and Bluetooth speakers, which keep playing
after the computer is done. The log notes each wait
(`waited 1.0s for the speakers to go quiet`).

Signs of echo in the log: "the tutor spoke again without the child speaking in
between", or the tutor reacting to an answer nobody gave. With speakers (e.g.
for filming): point them away from the mic, keep the volume moderate, put the
mic close to the child, or use a headset. If the speakers are quiet but still
trigger it, raise `HANDY_ECHO_QUIET_RMS`; if a noisy room keeps delaying the
mic, raise it too.

If the tutor answers twice in a row, the terminal and the log say so ("the
tutor spoke again without the child speaking in between"). Usual causes: the
child paused mid-sentence and Gemini answered each half (raise
`HANDY_TURN_SILENCE_MS`, e.g. to `1200`), or the tutor heard its own voice
(see above).

If the connection to Gemini drops (a weak network, or the server's session time
limit), the app reconnects and continues the same conversation, up to 4 times
in a row. Errors are written to the session log in `logs/`.

### Windows notes

- **Python:** install from [python.org](https://www.python.org/downloads/) and
  tick *Add python.exe to PATH*. Use `python` (or `py`) instead of `python3`.
- **Copying the settings file:** `copy .env.example .env` in Command Prompt,
  or `Copy-Item .env.example .env` in PowerShell. Windows may hide the leading
  dot; edit the file with Notepad.
- **Arduino port:** found automatically. If several boards are connected, or
  none is found, the error lists the ports; set `HAND_SERIAL_PORT=COM3` (your
  number) in `.env`. The number also appears in the Arduino IDE under
  *Tools › Port* and in Device Manager under *Ports (COM & LPT)*.
- **No port at all:** many Uno clones use a CH340 USB chip, which needs its
  driver on Windows. Search for "CH340 driver", install it and reconnect.
- **Close the Arduino IDE's Serial Monitor** before running: only one program
  can use the port at a time.
- **pip warnings:** "scripts … not on PATH" and, with Anaconda, an
  `httpcore`/`h11` conflict are harmless for this project.
- **HTTP 404 when connecting:** `pip show google-genai` must show a 2.x
  version; version 3 fails to connect. `pip install -r requirements.txt`
  installs the right one.
- **No sound:** the tutor only speaks after it hears the child, so silence can
  mean the microphone is blocked. Run `python examples/audio_check.py`: it plays
  a tone, records 3 seconds and plays them back with the app's settings.
  - If the recording is silent: *Settings › Privacy & security › Microphone*,
    turn on *Let desktop apps access your microphone*.
  - If the tone is not heard, the sound is going to another output (e.g. a
    monitor). Run `python examples/audio_check.py --find-speaker`: it plays the
    tone on each output in turn and prints the `HANDY_OUTPUT_DEVICE=…` line for
    the one you hear.
  - The app prints the microphone and speaker it uses at startup. To pick
    others, set `HANDY_INPUT_DEVICE` / `HANDY_OUTPUT_DEVICE` in `.env` to a
    device number or part of its name (the check script lists them).

### Settings

All settings live in `.env` (see `.env.example`):

| Variable | Default | Meaning |
|---|---|---|
| `MY_API_KEY` | (required) | your Gemini API key |
| `HANDY_SIMULATE_HAND` | `0` | `1` runs without the Arduino and the hand (same as `--no-hand`) |
| `HANDY_PROMPT` | `math_he` | which file in `prompts/` defines the tutor |
| `HAND_SERIAL_PORT` | found automatically | the Uno's port, e.g. `COM3` or `/dev/ttyACM0` |
| `HANDY_MODEL` | `gemini-3.8-live` | the Gemini Live model |
| `HANDY_VOICE` | `Aoede` | the tutor's voice (e.g. `Puck`, `Charon`) |
| `HANDY_INPUT_DEVICE` | system default | microphone: number or part of the name |
| `HANDY_OUTPUT_DEVICE` | system default | speaker: number or part of the name |
| `HANDY_STEP_SECONDS` | `2.5` | how long each gesture step is held |
| `HANDY_TURN_SILENCE_MS` | `800` | how long the child must pause before the tutor answers; raise it if the tutor answers half a sentence |
| `HANDY_ECHO_QUIET_RMS` | `300` | mic level that counts as the speakers still playing; the mic waits for quiet (up to 2 s) before reopening |
| `HANDY_ECHO_TAIL_SECONDS` | `0.5` | quiet time after the tutor's speech (on top of the speaker's latency) before the mic reopens |
| `HANDY_RESET_SECONDS` | `1` | the hand closes into a fist for this long before every gesture; `0` turns it off |
| `HANDY_HINT_SECONDS` | `20` | after the tutor speaks, this much silence makes it offer a hint (once per question); `0` turns it off |
| `HANDY_SHOW_CHILD_TEXT` | `1` | set `0` to hide the child's words on the screen (see below) |
| `HANDY_UI_PORT` | `8080` | port of the screen server |
| `HANDY_OPEN_BROWSER` | `1` | set `0` to not open a browser tab |
| `HANDY_HEBREW_ONLY` | `1` | mute model turns with no Hebrew (the model voicing its reasoning in English); set `0` for a prompt in another language |

## Layer interfaces

### 1. Serial protocol (Python ↔ Uno)

115200 baud, one line per message.

| Direction | Message | Meaning |
|---|---|---|
| Uno → PC | `HAND_READY` | sent once after reset, with all fingers closed |
| PC → Uno | `01111\n` | complete hand position, one character per finger from thumb to pinky: `1` up, `0` down |
| Uno → PC | `OK` | position applied |
| Uno → PC | `ERR` | malformed line (wrong length or character); nothing moved |

Because every command is the whole hand, neither side keeps hidden state, and
one good command always puts the hand right.

### 2. Hand control (Python)

```python
from hand_control import HandControl

hand = HandControl()          # opens the port, waits for HAND_READY
hand.send_fingers([1, 2])     # index and middle up, the rest down
hand.send_fingers([])         # closed fist
hand.close()
```

[`examples/count_to_five.py`](examples/count_to_five.py) counts on the hand
with no AI at all.

### 3. AI tools (Gemini Live)

The model gets two tools, declared in `handy_helper.py`:

- `perform_hand_sequence(steps)`: 1–10 steps, each
  `{"fingers": [0-4…], "caption": "optional text for the screen"}`. Validated
  in Python before anything moves; each step held for `HANDY_STEP_SECONDS`. Calls in the same
  tutor turn play in order; when the child speaks, what is left is cancelled.
  A question captioned like `3 + 3 = ?` always shows its two numbers, never
  the answer.
- `end_session()`: called after the tutor says goodbye.

**Adding a tool:** write a `types.FunctionDeclaration` next to `_gesture_tool()`,
add it to the `tools=[…]` list in `run()`, and handle `call.name` in
`_handle_tool_calls()`. Describe when to use it in the prompt.

### 4. Content (prompts)

A prompt is a plain text file in [`prompts/`](prompts). It sets the language,
the teaching style and how to use the hand. Two are included:

- `math_he`: the arithmetic tutor (default)
- `rps_he`: a game of rock, paper, scissors

To switch, set `HANDY_PROMPT=rps_he` in `.env` and run the app again.

### 5. Screen events (WebSocket)

The page at `/` connects to `ws://localhost:8080/ws` and receives JSON
messages `{"type": …, "value": …}`. A page that connects late first receives
the latest value of each type.

| `type` | `value` |
|---|---|
| `state` | `connecting`, `listening`, `thinking`, `speaking` or `bye` |
| `level` | microphone level, `0.0`–`1.0` (about 10 per second) |
| `you` | the child's words so far in this turn |
| `handy` | the tutor's words so far in this turn |
| `hand` | `{"fingers": [...], "caption": "..."}` for each gesture step |

## Ideas for follow-up projects

- **Answer with your fingers**: a camera recognises how many fingers the child
  shows, and the tutor checks the answer.
- **New subjects without code**: a new prompt file, e.g. counting in English or
  a quiz.
- **Feedback from the hand**: position or touch sensors through the Nano, so
  the system knows where each finger really is.
- **Offline**: replace Gemini with a local speech model behind the same tools.
- **Gesture library**: tools like wave, point or slow counting, and servo speed.
- **Progress tracking**: log the screen events into a report for a teacher or
  parent.
