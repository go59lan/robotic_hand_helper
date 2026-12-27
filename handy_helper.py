import array
import asyncio
import math
import os
import re
import sys
import traceback
from datetime import datetime
from pathlib import Path

import sounddevice as sd
import websockets
from dotenv import load_dotenv
from google import genai
from google.genai import types
from bidi.algorithm import get_display

from hand_control import HandControl, SimulatedHand
from screen import Screen


# Settings come from .env next to this file (see .env.example), so they are
# read before the constants below.
load_dotenv(Path(__file__).parent / ".env")

# Some Windows terminals can't print Hebrew; print a placeholder instead of crashing.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(errors="replace")

MODEL = os.getenv("HANDY_MODEL", "gemini-3.8-live")
VOICE = os.getenv("HANDY_VOICE", "Aoede")  # Aoede, Puck and Charon have good energy
# The tutor's behaviour lives in prompts/<name>.txt; HANDY_PROMPT picks one,
# so a new subject is a new text file, not a code change.
PROMPTS_DIR = Path(__file__).parent / "prompts"
DEFAULT_PROMPT = "math_he"
INPUT_SAMPLE_RATE = 16_000
OUTPUT_SAMPLE_RATE = 24_000
INPUT_BLOCK_SIZE = 320  # 20 ms of 16 kHz mono audio
# Extra quiet time after the tutor's audio before the mic reopens, on top of the
# speaker's own latency. Raise it if the app hears itself (e.g. loud speakers).
ECHO_TAIL_SECONDS = float(os.getenv("HANDY_ECHO_TAIL_SECONDS", "0.5"))
# How long the child must be quiet before Gemini decides they finished speaking.
# Longer avoids answering half a sentence (and then answering again); shorter
# answers sooner.
TURN_SILENCE_MS = int(os.getenv("HANDY_TURN_SILENCE_MS", "800"))
# A dropped connection is resumed this many times in a row before giving up.
MAX_RECONNECT_ATTEMPTS = 4
RECONNECTABLE = (websockets.exceptions.ConnectionClosed, OSError, asyncio.TimeoutError, TimeoutError)
# If Gemini stops sending audio but never sends turn_complete, reopen the mic
# after this much quiet so the child isn't locked out.
MISSING_TURN_END_SECONDS = 3
PLAYBACK_STALL_SECONDS = 5  # give up waiting if playback makes no progress
SPEECH_RMS = 600  # mic loudness (int16 RMS) that counts as the child talking
LEVEL_INTERVAL_SECONDS = 0.1  # how often the screen's mic meter updates
THINKING_SILENCE_SECONDS = 0.7  # quiet time after the child spoke = "thinking"
MAX_CAPTION_LENGTH = 24
# Debug without the hardware: everything runs except the Arduino and the hand.
SIMULATE_HAND = "--no-hand" in sys.argv or os.getenv("HANDY_SIMULATE_HAND", "0") == "1"
STEP_SECONDS = float(os.getenv("HANDY_STEP_SECONDS", "2.5"))  # how long each gesture step is held
# The hand closes into a fist for this long before every gesture, so two numbers
# in a row (e.g. 2 then 2) are seen as two separate gestures. 0 turns it off.
RESET_SECONDS = float(os.getenv("HANDY_RESET_SECONDS", "1"))
# After the tutor finishes speaking, this much silence from the child makes the
# app ask the tutor to offer a hint (once per question). 0 turns it off.
HINT_SILENCE_SECONDS = float(os.getenv("HANDY_HINT_SECONDS", "20"))
HINT_NOTE = (
    "SYSTEM NOTE (not from the child; never read it aloud or mention it): the child has been "
    f"silent for {HINT_SILENCE_SECONDS:g} seconds. If your last message was a math question, gently "
    "ask in Hebrew whether they would like a hint. Otherwise say nothing."
)
# The child's words come from a separate speech-to-text that is less accurate
# than what Gemini understands; HANDY_SHOW_CHILD_TEXT=0 hides them on the screen.
SHOW_CHILD_TEXT = os.getenv("HANDY_SHOW_CHILD_TEXT", "1") != "0"
LOGS_DIR = Path(__file__).parent / "logs"
# The model sometimes voices its own reasoning in English ("no input, no
# response needed"). A turn whose transcript reaches this many Latin letters
# without a single Hebrew letter is muted. HANDY_HEBREW_ONLY=0 turns this off,
# e.g. for a prompt that teaches English.
OFF_LANGUAGE_LATIN_LETTERS = 12
HEBREW_LETTER = re.compile(r"[\u05d0-\u05ea]")
LATIN_LETTER = re.compile(r"[A-Za-z]")
# Transcripts sometimes contain markup like "<no speech>" or "{pause}". The
# last alternative hides a tag that is still arriving ("<no").
TRANSCRIPT_MARKUP = re.compile(r"<[^<>]*>|\{[^{}]*\}|[<{][^<>{}]*$")


def audio_device(variable):
    """None (the system default), a device number, or part of a device name."""
    value = os.getenv(variable, "").strip()
    if not value:
        return None
    return int(value) if value.isdigit() else value


def describe_audio_device(variable, kind):
    """The name and host API of the device the app will use, for the startup log."""
    try:
        info = sd.query_devices(audio_device(variable), kind)
        return f"{info['name']} ({sd.query_hostapis(info['hostapi'])['name']})"
    except Exception as error:  # a bad device setting is reported when the stream opens
        return f"unavailable ({error})"


def load_prompt(name):
    path = PROMPTS_DIR / f"{name}.txt"
    if not path.is_file():
        available = ", ".join(sorted(p.stem for p in PROMPTS_DIR.glob("*.txt")))
        raise RuntimeError(f"Prompt {name!r} not found in {PROMPTS_DIR} (available: {available})")
    return path.read_text(encoding="utf-8")


class Helper:
    """A real-time voice assistant that can safely trigger hand gestures."""

    def __init__(self):
        api_key = os.getenv("MY_API_KEY")
        if not api_key:
            env_path = Path(__file__).parent / ".env"
            hint = ""
            if env_path.with_name(".env.txt").exists():
                hint = " Found .env.txt instead: rename it to .env (Notepad adds .txt)."
            raise RuntimeError(f"MY_API_KEY is not set. Put it in {env_path} (copy .env.example).{hint}")

        self.client = genai.Client(api_key=api_key)
        self.controller = SimulatedHand() if SIMULATE_HAND else HandControl()
        self.input_audio = asyncio.Queue(maxsize=100)
        # Unbounded: the model sends speech faster than real time, and dropping
        # chunks would skip words in the middle of an answer.
        self.output_audio = asyncio.Queue()
        self.gesture_lock = asyncio.Lock()
        self.audio_loop = None
        self.gesture_tasks = set()
        self.hand_shut_down = False
        self.model_is_speaking = asyncio.Event()
        self.output_write_in_progress = False
        self.last_playback_progress = 0.0
        self.resume_microphone_task = None
        self.session = None
        self.resume_handle = None      # lets a dropped session continue the same conversation
        self.output_latency = 0.0      # seconds of audio still in the speaker after a write
        self.hint_task = None
        self.hint_quiet_since = 0.0   # silence is measured from here
        self.hint_offered = False     # one offer per question; reset when the child speaks
        self.log_file = None
        self.child_logged = True
        self.handy_logged = True
        self.last_speaker = None       # "child" or "tutor": spots the tutor speaking twice in a row

        self.screen = Screen()
        self.screen_state = None
        self.child_text = ""
        self.handy_text = ""
        self.hebrew_only = os.getenv("HANDY_HEBREW_ONLY", "1") != "0"
        self.turn_text = ""          # everything the model said in this turn
        self.turn_has_hebrew = False
        self.turn_muted = False
        self.new_child_line = True
        self.new_handy_line = True
        self.heard_child = False
        self.last_level_time = 0.0
        self.last_loud_time = 0.0

        self.instructions = load_prompt(os.getenv("HANDY_PROMPT", DEFAULT_PROMPT))

    def _live_config(self):
        return types.LiveConnectConfig(
            response_modalities=["AUDIO"],
            system_instruction=self.instructions,
            tools=[types.Tool(function_declarations=[self._gesture_tool(), self._end_session_tool()])],
            input_audio_transcription=types.AudioTranscriptionConfig(language_codes=["he-IL"]),
            output_audio_transcription=types.AudioTranscriptionConfig(),
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=VOICE)
                )
            ),
            # Resume the same conversation after a dropped connection, and let
            # long sessions continue past the server's context limit.
            realtime_input_config=types.RealtimeInputConfig(
                automatic_activity_detection=types.AutomaticActivityDetection(
                    end_of_speech_sensitivity=types.EndSensitivity.END_SENSITIVITY_LOW,
                    silence_duration_ms=TURN_SILENCE_MS,
                )
            ),
            session_resumption=types.SessionResumptionConfig(handle=self.resume_handle),
            context_window_compression=types.ContextWindowCompressionConfig(
                sliding_window=types.SlidingWindow()
            ),
        )

    async def run(self):
        """Keep a low-latency audio session open until goodbye or Ctrl+C, reconnecting if it drops."""
        self.audio_loop = asyncio.get_running_loop()
        print(f"Audio: microphone = {describe_audio_device('HANDY_INPUT_DEVICE', 'input')}, "
              f"speaker = {describe_audio_device('HANDY_OUTPUT_DEVICE', 'output')}")
        print("Connecting to Gemini Live. Start speaking; press Ctrl+C to stop.")
        self._open_log()
        if SIMULATE_HAND:
            self._log("event", "simulated hand (no Arduino)")
        try:
            await self.screen.start()
            failures = 0
            while True:
                self._set_screen_state("connecting")
                started = self.audio_loop.time()
                try:
                    ended = await self._connect_and_talk()
                    reason = "the server asked to reconnect"
                except RECONNECTABLE as error:
                    ended, reason = False, f"{type(error).__name__}: {error}"
                if ended:
                    break
                # A session that ran for a while resets the count of failures in a row.
                failures = 1 if self.audio_loop.time() - started > 60 else failures + 1
                if failures > MAX_RECONNECT_ATTEMPTS:
                    raise RuntimeError(f"Could not reconnect to Gemini Live after {MAX_RECONNECT_ATTEMPTS} "
                                       f"attempts ({reason}). Check the internet connection.")
                if failures >= 2:
                    self.resume_handle = None   # an old resume handle may be the problem
                print(f"Connection to Gemini Live lost ({reason}). Reconnecting...")
                self._log("event", f"connection lost ({reason}); reconnecting")
                self._reset_conversation_audio()
                await asyncio.sleep(min(2 * failures, 10))
        except Exception as error:
            self._log("error", traceback.format_exc())
            if "HTTP 404" in str(error):
                raise RuntimeError(
                    f"Gemini Live rejected the connection (HTTP 404): model {MODEL!r} is not available "
                    "to this API key or library version. Check HANDY_MODEL in .env, and that google-genai "
                    "is a 2.x version (pip install -r requirements.txt)."
                ) from None
            raise
        except asyncio.CancelledError:
            # asyncio.run() turns Ctrl+C into cancellation of this task. Close
            # the physical hand before allowing the program to exit.
            print("Stopping: closing the hand.")
            await self._shutdown_hand()
            raise
        finally:
            self._cancel_microphone_resume()
            self._cancel_hint_timer()
            self.session = None
            self._set_screen_state("bye")
            await self._shutdown_hand()
            await self.screen.close()
            self._log_pending_lines()
            self._close_log()

    async def _connect_and_talk(self):
        """One connection to Gemini Live. True if the conversation ended (goodbye)."""
        async with self.client.aio.live.connect(model=MODEL, config=self._live_config()) as session:
            self.session = session
            try:
                with self._input_stream(), self._output_stream() as output_stream:
                    self.output_latency = float(output_stream.latency)
                    print(f"Speaker latency: {self.output_latency * 1000:.0f} ms "
                          f"(the mic reopens {ECHO_TAIL_SECONDS + self.output_latency:.2f} s after speech)")
                    self._set_screen_state("listening")
                    return await self._run_session(session, output_stream)
            finally:
                self.session = None

    def _reset_conversation_audio(self):
        """Forget half-played audio and mic state before reconnecting."""
        self._discard_queued_audio()
        self._discard_queued_microphone_audio()
        self.model_is_speaking.clear()
        self.output_write_in_progress = False
        self.new_handy_line = True
        self._start_model_turn()

    def _set_screen_state(self, state):
        """Show the child whose turn it is: connecting, listening, thinking, speaking or bye."""
        if state != self.screen_state:
            self.screen_state = state
            self.screen.send("state", state)

    async def _run_session(self, session, output_stream):
        sender = asyncio.create_task(self._send_microphone_audio(session))
        player = asyncio.create_task(self._play_model_audio(output_stream))
        receiver = asyncio.create_task(self._receive_model_events(session))

        done, pending = await asyncio.wait(
            {sender, player, receiver},
            return_when=asyncio.FIRST_COMPLETED,
        )
        
        # Stop the pending mic-resume task first so it can't drain the queues
        # while we shut down.
        self._cancel_microphone_resume()
        self._cancel_hint_timer()

        # Cancelling the sender is safe; it only waits on the queue or the
        # websocket, never on an audio device.
        if sender in pending:
            sender.cancel()

        # Unblock the audio player gracefully
        if player in pending:
            self.output_audio.put_nowait(None)

        # Cancel only the receiver (websocket) if it didn't finish on its own
        if receiver in pending:
            receiver.cancel()

        await asyncio.gather(*pending, return_exceptions=True)

        for task in done:

            if not task.cancelled():
                exception = task.exception()
                if exception:
                    raise exception

        # The receiver returns True after goodbye, False when the server asks to reconnect.
        return bool(receiver in done and not receiver.cancelled() and receiver.result())


    def _input_stream(self):
        return sd.RawInputStream(
            device=audio_device("HANDY_INPUT_DEVICE"),
            samplerate=INPUT_SAMPLE_RATE,
            blocksize=INPUT_BLOCK_SIZE,
            channels=1,
            dtype="int16",
            callback=self._on_microphone_audio,
        )

    @staticmethod
    def _output_stream():
        return sd.RawOutputStream(
            device=audio_device("HANDY_OUTPUT_DEVICE"),
            samplerate=OUTPUT_SAMPLE_RATE,
            channels=1,
            dtype="int16",
        )

    def _on_microphone_audio(self, indata, _frames, _time, status):
        if status:
            print(f"Microphone status: {status}")
        audio = bytes(indata)
        try:
            self.audio_loop.call_soon_threadsafe(self._queue_microphone_audio, audio)
        except RuntimeError:
            pass  # the event loop already closed while shutting down

    def _queue_microphone_audio(self, audio):
        if self.model_is_speaking.is_set():
            # This is speaker audio picked up by the microphone. Do not send it
            # back to Gemini as though it were another user request.
            return
        self._update_microphone_level(audio)
        if self.input_audio.full():
            # Prefer recent audio rather than building up a delayed conversation.
            self.input_audio.get_nowait()
        self.input_audio.put_nowait(audio)

    def _update_microphone_level(self, audio):
        now = self.audio_loop.time()
        samples = array.array("h", audio)
        rms = math.sqrt(sum(sample * sample for sample in samples) / len(samples)) if samples else 0
        if rms > SPEECH_RMS:
            self.last_loud_time = now
            self.hint_quiet_since = now
            if self.screen_state == "thinking":
                self._set_screen_state("listening")
        elif (self.heard_child and self.screen_state == "listening"
              and now - self.last_loud_time > THINKING_SILENCE_SECONDS):
            # The child spoke and then went quiet: Gemini is working on a reply.
            self._set_screen_state("thinking")

        if now - self.last_level_time >= LEVEL_INTERVAL_SECONDS:
            self.last_level_time = now
            self.screen.send("level", round(min(1.0, rms / (SPEECH_RMS * 4)), 2))

    async def _send_microphone_audio(self, session):
        while True:
            audio = await self.input_audio.get()
            if self.model_is_speaking.is_set():
                continue
            await session.send_realtime_input(
                audio=types.Blob(
                    data=audio,
                    mime_type=f"audio/pcm;rate={INPUT_SAMPLE_RATE}",
                )
            )


    async def _play_model_audio(self, output_stream):
        while True:
            audio = await self.output_audio.get()
            if audio is None:  # Stop signal received
                break
            self.output_write_in_progress = True
            try:
                await asyncio.to_thread(output_stream.write, audio)
            finally:
                self.output_write_in_progress = False
                self.last_playback_progress = asyncio.get_running_loop().time()


    async def _receive_model_events(self, session):
        while True:
            async for message in session.receive():
                update = message.session_resumption_update
                if update and update.resumable and update.new_handle:
                    self.resume_handle = update.new_handle
                if message.go_away:
                    print(f"Gemini Live will close the connection soon ({message.go_away.time_left}); reconnecting.")
                    return False
                if message.server_content:
                    should_stop = await self._handle_server_content(message.server_content)
                    if should_stop:
                        return True    # the conversation ended (goodbye)
                if message.tool_call:
                    # Capture the return value to know if we should stop
                    should_stop = await self._handle_tool_calls(session, message.tool_call.function_calls)
                    if should_stop:
                        return True    # the conversation ended (goodbye)

    async def _handle_server_content(self, content):
        if content.input_transcription and content.input_transcription.text:
            transcript = content.input_transcription.text
            print(get_display(f"You: {transcript}"))
            self._show_child_words(transcript)
        if content.output_transcription and content.output_transcription.text:
            self._on_model_words(content.output_transcription.text)

        if content.interrupted:
            self._discard_queued_audio()
            self._cancel_microphone_resume()
            self._cancel_hint_timer()
            self.model_is_speaking.clear()
            self._set_screen_state("listening")
            self._start_model_turn()

        if content.turn_complete:
            self._log_pending_lines()
            self.new_handy_line = True
            self._schedule_microphone_resume(ECHO_TAIL_SECONDS)
            self._start_model_turn()

        if not content.model_turn:
            return False

        for part in content.model_turn.parts:
            if part.inline_data and part.inline_data.data:
                if self.turn_muted:
                    continue
                audio = part.inline_data.data
                self.model_is_speaking.set()
                self._cancel_hint_timer()
                self.heard_child = False
                self._set_screen_state("speaking")
                # turn_complete normally reopens the mic; this is the fallback
                # in case it never arrives. Each new chunk restarts the wait.
                self._schedule_microphone_resume(MISSING_TURN_END_SECONDS)
                self.output_audio.put_nowait(audio)

        return False

    def _start_model_turn(self):
        self.turn_text = ""
        self.turn_has_hebrew = False
        self.turn_muted = False

    def _on_model_words(self, text):
        """Show the model's words, unless the turn is reasoning voiced in English."""
        if self.turn_muted:
            return
        self.turn_text += text
        if not self.hebrew_only or self.turn_has_hebrew:
            print(get_display(f"Gemini: {text}"))
            self._show_handy_words(text)
            return
        if HEBREW_LETTER.search(self.turn_text):
            # Hebrew arrived: show everything held back so far in this turn.
            self.turn_has_hebrew = True
            print(get_display(f"Gemini: {self.turn_text}"))
            self._show_handy_words(self.turn_text)
        elif len(LATIN_LETTER.findall(self.turn_text)) >= OFF_LANGUAGE_LATIN_LETTERS:
            print(f"Muted an English-only model turn: {self.turn_text.strip()!r}")
            self._log("muted", self.turn_text.strip())
            self.turn_muted = True
            self._discard_queued_audio()

    def _show_child_words(self, text):
        # Transcripts arrive in small pieces; join them into one line per turn.
        if self.new_child_line:
            self.child_text = ""
            self.new_child_line = False
            self.child_logged = False
            self.last_speaker = "child"
        self.child_text += text
        self.heard_child = True
        self.hint_offered = False      # the child answered: the next question may get a hint
        self._cancel_hint_timer()      # the tutor is about to reply; no hint note on top of it
        self.new_handy_line = True
        if SHOW_CHILD_TEXT:
            self.screen.send("you", self._clean_transcript(self.child_text))

    def _show_handy_words(self, text):
        if self.new_handy_line:
            self._log_pending_lines()      # the child's line is complete
            if self.last_speaker == "tutor" and not self.hint_offered:
                print("Note: the tutor spoke again without the child speaking in between.")
                self._log("event", "tutor spoke again without the child speaking in between")
            self.last_speaker = "tutor"
            self.handy_text = ""
            self.new_handy_line = False
            self.handy_logged = False
        self.handy_text += text
        self.new_child_line = True
        self.screen.send("handy", self._clean_transcript(self.handy_text))

    @staticmethod
    def _clean_transcript(text):
        return " ".join(TRANSCRIPT_MARKUP.sub(" ", text).split())

    def _schedule_microphone_resume(self, quiet_seconds):
        self._cancel_microphone_resume()
        self.resume_microphone_task = asyncio.create_task(
            self._resume_microphone_after_playback(quiet_seconds)
        )

    def _cancel_microphone_resume(self):
        if self.resume_microphone_task and not self.resume_microphone_task.done():
            self.resume_microphone_task.cancel()
        self.resume_microphone_task = None

    async def _resume_microphone_after_playback(self, quiet_seconds):

        loop = asyncio.get_running_loop()
        # Long answers are fine; only give up if playback stops progressing.
        self.last_playback_progress = loop.time()
        try:
            while not self.output_audio.empty() or self.output_write_in_progress:
                if loop.time() - self.last_playback_progress > PLAYBACK_STALL_SECONDS:
                    print("WARNING: Audio playback stalled")
                    break

                await asyncio.sleep(0.02)
    
            # The last write is still in the speaker's buffer for output_latency seconds.
            await asyncio.sleep(quiet_seconds + self.output_latency)
            if quiet_seconds == MISSING_TURN_END_SECONDS:
                print("No turn_complete from Gemini; reopening the mic.")
            self.model_is_speaking.clear()
            self._set_screen_state("listening")
            self._discard_queued_microphone_audio()
            self._start_hint_timer()
        except asyncio.CancelledError:
            # Expected behavior when a task is cancelled by _cancel_microphone_resume
            pass
        except Exception as e:
            print(f"Unexpected error: {e}")

    def _start_hint_timer(self):
        """Offer a hint if the child stays silent after the tutor spoke (once per question)."""
        self._cancel_hint_timer()
        if HINT_SILENCE_SECONDS <= 0 or self.session is None or self.hint_offered:
            return
        self.hint_quiet_since = asyncio.get_running_loop().time()
        self.hint_task = asyncio.create_task(self._offer_hint_after_silence(self.session))

    def _cancel_hint_timer(self):
        if self.hint_task and not self.hint_task.done():
            self.hint_task.cancel()
        self.hint_task = None

    async def _offer_hint_after_silence(self, session):
        # Never raises: a failure here must not disturb the audio tasks.
        loop = asyncio.get_running_loop()
        try:
            while True:
                left = self.hint_quiet_since + HINT_SILENCE_SECONDS - loop.time()
                if left <= 0:
                    break
                await asyncio.sleep(left)   # a loud sound moves hint_quiet_since forward
            if self.model_is_speaking.is_set() or self.hint_offered or self.heard_child:
                return   # the tutor is talking, already offered, or the child just answered
            self.hint_offered = True
            print(f"The child was silent for {HINT_SILENCE_SECONDS:g}s: asking the tutor to offer a hint.")
            self._log("event", "silence: asked the tutor to offer a hint")
            await session.send_realtime_input(text=HINT_NOTE)
        except asyncio.CancelledError:
            pass
        except Exception as error:
            print(f"WARNING: could not send the hint note: {error}")

    def _open_log(self):
        """A UTF-8 transcript of the session, readable in Notepad (Hebrew included)."""
        try:
            LOGS_DIR.mkdir(exist_ok=True)
            path = LOGS_DIR / f"session-{datetime.now():%Y-%m-%d_%H-%M-%S}.txt"
            self.log_file = open(path, "a", encoding="utf-8")
            print(f"Log: {path}")
        except OSError as error:
            print(f"WARNING: no session log ({error})")
            self.log_file = None

    def _log(self, who, text):
        if not self.log_file or not text.strip():
            return
        try:
            self.log_file.write(f"{datetime.now():%H:%M:%S} {who}: {text}\n")
            self.log_file.flush()
        except (OSError, ValueError):
            pass

    def _log_pending_lines(self):
        if not self.child_logged:
            self._log("child", self._clean_transcript(self.child_text))
            self.child_logged = True
        if not self.handy_logged:
            self._log("tutor", self._clean_transcript(self.handy_text))
            self.handy_logged = True

    def _close_log(self):
        if self.log_file:
            try:
                self.log_file.close()
            except OSError:
                pass
            self.log_file = None

    def _discard_queued_audio(self):
        while not self.output_audio.empty():
            self.output_audio.get_nowait()

    def _discard_queued_microphone_audio(self):
        while not self.input_audio.empty():
            self.input_audio.get_nowait()

    async def _handle_tool_calls(self, session, function_calls):
        responses = []
        should_stop = False

        for call in function_calls:
            try:
                if call.name == "end_session":
                    print("LLM initiated shutdown sequence based on intent.")
                    await self._shutdown_hand()
                    should_stop = True
                    result = {"result": "Session ended.", "scheduling": "SILENT"}
                    
                elif call.name == "perform_hand_sequence":
                    arguments = call.args if isinstance(call.args, dict) else {}
                    steps = self._validate_steps(arguments.get("steps"))
                    # The newest gesture wins, so the hand doesn't fall
                    # behind the speech when the model gestures often.
                    for old_task in self.gesture_tasks:
                        old_task.cancel()
                    task = asyncio.create_task(self._perform_gesture_sequence(steps))
                    self.gesture_tasks.add(task)
                    task.add_done_callback(self.gesture_tasks.discard)
                    result = {"result": "Gesture sequence started.", "scheduling": "SILENT"}
                else:
                    raise ValueError(f"Unknown tool: {call.name}")
            except (TypeError, ValueError) as error:
                result = {"error": str(error), "scheduling": "SILENT"}

            responses.append(
                types.FunctionResponse(
                    id=call.id,
                    name=call.name,
                    response=result,
                )
            )

        if responses and not should_stop:
            await session.send_tool_response(function_responses=responses)
            
        return should_stop


    async def _perform_gesture_sequence(self, steps):
        try:
            await self._run_gesture_steps(steps)
        except Exception as error:   # never let a hand problem end the conversation
            print(f"WARNING: gesture failed: {error}")
            self._log("error", f"gesture failed: {error}")

    async def _run_gesture_steps(self, steps):
        async with self.gesture_lock:
            # Each call starts with a clean caption; steps without one keep
            # the caption of the step before (e.g. the second digit of "42").
            caption = ""
            for fingers, step_caption in steps:
                if step_caption is not None:
                    caption = step_caption
                if RESET_SECONDS > 0 and fingers:      # a fist (0) needs no reset
                    self.screen.send("hand", {"fingers": [], "caption": caption})
                    await asyncio.to_thread(self.controller.send_fingers, [])
                    await asyncio.sleep(RESET_SECONDS)
                self.screen.send("hand", {"fingers": fingers, "caption": caption})
                self._log("hand", f"{fingers} {caption}".strip())
                await asyncio.to_thread(self.controller.send_fingers, fingers)
                await asyncio.sleep(STEP_SECONDS)

    async def _shutdown_hand(self):
        """Cancel active gestures, close the hand and release the serial port."""
        if self.hand_shut_down:
            return

        tasks = tuple(self.gesture_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        async with self.gesture_lock:
            self.screen.send("hand", {"fingers": [], "caption": ""})
            await asyncio.to_thread(self.controller.send_fingers, [])
            
        # Give the physical servos 1.5 seconds to finish moving before 
        # the program exits and the Arduino loses its serial connection.
        await asyncio.sleep(1.5)

        self.controller.close()
        self.hand_shut_down = True

    @staticmethod
    def _validate_steps(steps):
        if not isinstance(steps, list) or not steps:
            raise ValueError("steps must be a non-empty list")
        if len(steps) > 10:
            raise ValueError("at most 10 gesture steps are allowed")

        validated_steps = []
        for step in steps:
            if not isinstance(step, dict):
                raise ValueError("each step must be a dictionary")
            
            # A missing "fingers" means a closed hand (the API may strip an
            # empty list).
            fingers = step.get("fingers", [])
            if not isinstance(fingers, list):
                raise ValueError("fingers must be a list")

            clean_fingers = set()
            for finger in fingers:
                # JSON numbers may arrive as floats (1.0); bools are not fingers.
                if isinstance(finger, bool) or not isinstance(finger, (int, float)):
                    raise ValueError(f"invalid finger: {finger!r}")
                if finger != int(finger) or not 0 <= finger <= 4:
                    raise ValueError(f"finger must be a whole number 0-4, got {finger!r}")
                clean_fingers.add(int(finger))
            validated_steps.append((sorted(clean_fingers), Helper._clean_caption(step.get("caption"))))
            
        return validated_steps

    @staticmethod
    def _clean_caption(caption):
        """Return the caption as short text, or None when the step has none."""
        if caption is None or isinstance(caption, bool):
            return None
        if isinstance(caption, float) and caption == int(caption):
            caption = int(caption)  # the model may send the number 4 as 4.0
        caption = str(caption).strip()
        return caption[:MAX_CAPTION_LENGTH] or None

    @staticmethod
    def _gesture_tool():
        declaration = types.FunctionDeclaration(
            name="perform_hand_sequence",
            description=(
                "Move the robotic hand through one or more positions. "
                "Call it whenever a number is spoken, and to act out emotions. "
                "A new call cancels a sequence that is still running."
            ),
            parameters={
                "type": "OBJECT",
                "properties": {
                    "steps": {
                        "type": "ARRAY",
                        "description": "One to ten hand positions in order.",
                        "items": {
                            "type": "OBJECT",
                            "properties": {
                                "fingers": {
                                    "type": "ARRAY",
                                    "description": "The raised finger numbers. Pass an empty list to close the hand (lower all fingers).",
                                    "items": {"type": "INTEGER", "minimum": 0, "maximum": 4},
                                },
                                "caption": {
                                    "type": "STRING",
                                    "description": "Optional short text shown big on the screen for this step, e.g. \"4\" or \"2 + 2 = ?\". Use it whenever the step shows a number.",
                                },
                            },
                            # Make "fingers" optional so validation doesn't fail if the API strips it
                        },
                    }
                },
                "required": ["steps"],
            },
        )
        declaration.behavior = types.Behavior.NON_BLOCKING
        return declaration

    
    @staticmethod
    def _end_session_tool():
        declaration = types.FunctionDeclaration(
            name="end_session",
            description="Call this when the user says goodbye, wants to end the conversation, or wants to shut down the robotic hand. Say goodbye out loud before calling it.",
            parameters={"type": "OBJECT", "properties": {}}
        )
        return declaration

if __name__ == "__main__":
    try:
        asyncio.run(Helper().run())
    except KeyboardInterrupt:
        # Ctrl+C: the hand was already closed during shutdown.
        print("Stopped.")
