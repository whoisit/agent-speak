"""Queued speech player for the background server: pause/resume, skip, and a live output level.

Each reply is split into chunks (speak.split_chunks) that grow from one sentence to a few short
paragraphs. A producer thread synthesizes a few chunks ahead of playback; audio goes through one
sounddevice stream so pausing keeps the exact position.

When a reply ends on its own and another is queued, the next one waits state["handoff"] seconds
first (the handoff), while the panel pops open so it can be paused before it starts. Any reply,
the first one too, waits while the user types (until TYPING_GAP seconds after the last key) or an
app is using the microphone, so it doesn't talk over someone writing or dictating, with the panel
open meanwhile. A reply the user asked for just now (the clipboard, /speak test) starts at once.
"""
import os
import shutil
import tempfile
import threading
import time
from collections import deque

import numpy as np
import sounddevice as sd
import soundfile as sf

import activity
import speak

RATE = 24000      # Kokoro's native rate; other engines are resampled to it
LOOKAHEAD = 3     # chunks synthesized ahead of the one playing
MIC_HOLD = 60     # most seconds a reply waits for the microphone to be free
TYPING_GAP = 3.0  # seconds without a key, click or scroll before typing counts as finished


def load_audio(path):
    """Read a WAV/MP3 as mono float32 at RATE."""
    data, sr = sf.read(path, dtype="float32", always_2d=True)
    data = data.mean(axis=1)
    if sr != RATE:
        data = np.interp(np.arange(0, len(data), sr / RATE), np.arange(len(data)), data).astype(np.float32)
    return data


SOURCE_KEYS = ("session", "label", "project", "agent", "window", "engine", "voice", "immediate")


class Reply:
    def __init__(self, text, source=None):
        source = source or {}
        self.session = source.get("session")   # which agent session it came from; None = one-off
        self.label = source.get("label") or ""  # shown in the tray and panel, e.g. the project folder
        self.project = source.get("project")   # session's folder, for per-project voices
        self.agent = source.get("agent")       # "claude" or "antigravity", for per-agent voices
        self.window = source.get("window")     # handle of the session's window, for the glow
        self.engine = source.get("engine")     # speak.py --engine / --voice; None = from state
        self.voice = source.get("voice")
        self.immediate = bool(source.get("immediate"))  # asked for just now: never held for typing
        self.paragraphs = speak.paragraphs(text)
        # (first paragraph index, text with one line per paragraph, pause after) per chunk
        self.chunks = speak.split_chunks(self.paragraphs)
        self.audio = [None] * len(self.chunks)
        self.ready = [threading.Event() for _ in self.chunks]
        self.index = 0             # chunk being played
        self.making = None         # chunk the producer is synthesizing, None between chunks
        self.cancelled = False
        self.skip_paragraph = False

    def restart_at(self, i):
        """Split the text again from chunk i, which starts a paragraph, so a skip that lands on a
        chunk not made yet opens with one short sentence, as a new reply does, instead of waiting for
        a whole full-size chunk. New lists, not changed in place: a producer still making an earlier,
        skipped chunk writes into the ones it took."""
        p = self.chunks[i][0]
        tail = [(p + q, text, pause) for q, text, pause in speak.split_chunks(self.paragraphs[p:])]
        self.chunks = self.chunks[:i] + tail
        self.audio = self.audio[:i] + [None] * len(tail)
        self.ready = self.ready[:i] + [threading.Event() for _ in tail]


class Player:
    def __init__(self):
        self.cond = threading.Condition()
        self.queue = deque()
        self.current = None
        self.paused = False
        self.running = True
        self.waiting = None    # the next reply, during its handoff pause
        self.wait_until = 0.0  # when that pause ends (time.monotonic())
        self.held_by = None    # "typing" or "talking" while the pause is held past its time
        self.start_now = False # Play / Reply pressed during the pause
        activity.start()
        self.loaded = threading.Event()  # set once Kokoro is in memory
        # Playback buffer shared with the audio callback, guarded by its own short-held lock
        self.buf_lock = threading.Lock()
        self.buf = None
        self.pos = 0
        self.buf_done = threading.Event()
        self.peak = 0.0
        self.stream = sd.OutputStream(samplerate=RATE, channels=1, dtype="float32",
                                      blocksize=1024, callback=self._callback)
        threading.Thread(target=self._run, daemon=True).start()

    # --- controls (called from the socket server and the tray) ---

    def say(self, text, source=None):
        """Queue text behind everything already playing or waiting; returns its Reply (None if
        nothing speakable).

        Nothing is ever cut off: replies play in the order they arrive, whatever session, window
        or tab they come from, and so do clipboard and one-off readings. Skip paragraph, next
        reply and stop are how to move on. source holds SOURCE_KEYS (all optional).
        """
        reply = Reply(text, source)
        if not reply.chunks:
            return None
        speak.stop_standalone()  # a standalone speak.py may still be playing
        with self.cond:
            if not self.running:  # shutting down: the caller should hand it to a new server
                return None
            self.queue.append(reply)
            self.cond.notify_all()
        return reply

    def press(self, shown):
        """The panel's play/pause button, acting on what it showed ("play" or "pause") when clicked,
        decided under the lock: a hold or a reply that starts meanwhile can't turn Play into a skip
        or Pause into a start."""
        with self.cond:  # an RLock: toggle_pause takes it again
            if shown == "play" and self.waiting is not None:
                self.start_now = True  # a reply held for typing or talking starts now
                self.cond.notify_all()
            elif self.paused == (shown == "play"):
                self.toggle_pause()

    def toggle_pause(self):
        with self.cond:
            self.paused = not self.paused
            if self.paused:
                if self.stream.active:
                    self.stream.abort()
                    with self.buf_lock:  # replay what was still in the device buffer
                        self.pos = max(0, self.pos - int(self.stream.latency * RATE))
            elif self.current and not self.stream.active:
                self.stream.start()
            self.cond.notify_all()

    def skip_paragraph(self):
        with self.cond:
            if self.current:
                self.current.skip_paragraph = True
                self._interrupt()
                self.cond.notify_all()

    def next_reply(self):
        """Skip to the next reply; during a handoff, start the waiting one now."""
        with self.cond:
            self.start_now = True
            self._cancel_current()
            self.cond.notify_all()

    def cancel(self, reply):
        """Drop one reply, whether playing or still queued."""
        with self.cond:
            if reply is self.current:
                self._cancel_current()
            elif reply in self.queue:
                self.queue.remove(reply)
                reply.cancelled = True
            self.cond.notify_all()

    def stop(self):
        """Stop speaking and drop everything queued."""
        with self.cond:
            self.queue.clear()
            self._cancel_current()
            self.paused = False
            self.cond.notify_all()

    def shutdown(self):
        self.stop()
        with self.cond:
            self.running = False
            self.cond.notify_all()
        self.stream.abort()

    def status(self):
        """(state, queued replies, label of the current reply); state is loading|idle|speaking|paused."""
        with self.cond:
            if not self.loaded.is_set():
                state = "loading"
            elif self.paused:
                state = "paused"
            else:
                state = "speaking" if self.current else "idle"
            return state, len(self.queue), self.current.label if self.current else ""

    def chunk_progress(self):
        """How much of the playing chunk has been heard, 0..1 (what's still in the device buffer isn't)."""
        with self.buf_lock:
            buf, pos = self.buf, self.pos
        if buf is None or not len(buf):
            return 0.0
        latency = int(self.stream.latency * RATE) if self.stream.active else 0
        return max(0, pos - latency) / len(buf)

    def read_level(self):
        """Loudest block RMS since the last call (0..~0.5)."""
        level, self.peak = self.peak, 0.0
        return level

    # --- internals ---

    def _cancel_current(self):
        if self.current:
            self.current.cancelled = True
            self._interrupt()

    def _interrupt(self):
        with self.buf_lock:
            self.buf = None
        self.buf_done.set()

    def _callback(self, outdata, frames, time_info, status):
        with self.buf_lock:
            buf, pos = self.buf, self.pos
            if buf is None:
                outdata.fill(0)
                return
            block = buf[pos:pos + frames]
            self.pos = pos + len(block)
            if self.pos >= len(buf):
                self.buf = None
                self.buf_done.set()
        outdata[:len(block), 0] = block
        outdata[len(block):] = 0
        if len(block):
            self.peak = max(self.peak, float(np.sqrt(np.mean(block * block))))

    def _run(self):
        self.loaded.wait()
        handoff = False  # the last reply ended on its own (not skipped or stopped)
        while True:
            with self.cond:
                while self.running and (not self.queue or self.paused and not self.current):
                    handoff = False  # stopped, emptied or paused since: the next start isn't a handoff
                    if not self.queue:
                        self._stop_stream()  # it was left running for a next reply that's gone
                    self.cond.wait()
                if not self.running:
                    return
                was_handoff, handoff = handoff, False
                if not self._hold(was_handoff):
                    if not self.queue:  # stopped meanwhile: the stream may have been left running
                        self._stop_stream()
                    continue  # paused or emptied meanwhile: wait above
                self.current = reply = self.queue.popleft()
            try:
                self._play_reply(reply)
            except Exception as e:
                print(f"Playback error: {e}", flush=True)
            with self.cond:
                handoff = not reply.cancelled and bool(self.queue)  # ended on its own, another waiting
                reply.cancelled = True
                self.current = None
                if not self.queue:  # else it keeps running for the next reply, without a click
                    self._stop_stream()
                self.cond.notify_all()

    def _stop_stream(self):
        if self.stream.active:
            try:
                self.stream.stop()
            except sd.PortAudioError as e:  # e.g. the output device went away
                print(f"Audio stream error: {e}", flush=True)

    def _hold(self, handoff):
        """Hold the next reply while the user types or talks, and after another reply (a handoff)
        for state["handoff"] seconds first; meanwhile self.waiting is set, so the panel pops open.
        state["handoff"] 0 turns all of it off. Called with self.cond held. False if it shouldn't
        start now: paused, stopped or quitting during the hold."""
        try:
            seconds = min(max(float(speak.load_state().get("handoff", speak.DEFAULT_STATE["handoff"])), 0.0), 10.0)
        except (TypeError, ValueError):
            seconds = 0.0
        busy = lambda: (time.monotonic() < activity.last_typed() + TYPING_GAP or activity.microphone_in_use())
        if seconds and not self.queue[0].immediate and (handoff or busy()):
            self.waiting = self.queue[0]
            self.start_now = False
            now = time.monotonic()
            self.wait_until = base = now + seconds if handoff else now
            self.cond.notify_all()
            while self.running and not self.paused and self.queue and not self.start_now:
                self.waiting = self.queue[0]  # the one waiting may have been cancelled: hold the next
                if self.waiting.immediate:
                    break
                now = time.monotonic()
                typed_until = activity.last_typed() + TYPING_GAP
                # an app may keep the microphone open (a call) or Windows may not have noted that
                # it stopped: hold for it at most MIC_HOLD seconds
                talking = activity.microphone_in_use() and now < base + MIC_HOLD
                self.wait_until = max(self.wait_until, typed_until, now + TYPING_GAP if talking else 0.0)  # and a moment after
                # held: the start now depends on the user, not on the pause's own time
                self.held_by = ("talking" if talking else
                                "typing" if typed_until > base and typed_until >= self.wait_until else None)
                left = self.wait_until - now
                if left <= 0:
                    break
                self.cond.wait(min(left, 0.1))
            self.waiting = self.held_by = None
        return self.running and not self.paused and bool(self.queue)

    def _play_reply(self, reply):
        threading.Thread(target=self._synthesize, args=(reply,), daemon=True).start()
        i = 0
        while i < len(reply.chunks) and not reply.cancelled:
            with self.cond:
                reply.index = i
                self.cond.notify_all()  # let the producer move ahead
            while not reply.ready[i].wait(0.1):
                if reply.cancelled or reply.skip_paragraph:
                    break
            audio = reply.audio[i] if reply.ready[i].is_set() else None
            if isinstance(audio, Exception):  # skip just this chunk; the rest of the reply still plays
                print(f"Error synthesizing speech: {audio}", flush=True)
                audio = None
            if audio is not None:
                self._play_buffer(reply, audio)
            if reply.skip_paragraph:
                with self.cond:
                    reply.skip_paragraph = False
                    i = speak.next_paragraph(reply.chunks, i)
                    # Chunks are made in order, so one not ready and not being made is the
                    # producer's next: start it short (it may still be finishing a skipped one)
                    if (i < len(reply.chunks) and not reply.ready[i].is_set()
                            and (reply.making is None or reply.making < i)):
                        reply.restart_at(i)
            else:
                i += 1

    def _play_buffer(self, reply, audio):
        """Play one chunk to its end, unless the reply is stopped or skipped first. The check and
        the hand-over to the audio callback happen under self.cond, which every stop and skip holds
        while it interrupts, so none can land in between and be lost."""
        with self.cond:
            if reply.cancelled or reply.skip_paragraph:
                return
            with self.buf_lock:
                self.buf, self.pos = audio, 0
                self.buf_done.clear()
            if not self.paused and not self.stream.active:
                self.stream.start()
        self.buf_done.wait()

    def _synthesize(self, reply):
        try:
            state = speak.voices_for(speak.load_state(), reply.session, reply.project, reply.agent)
            synth = speak.Synthesizer(state, reply.engine or state["engine"], reply.voice, speak.VOICE_MODEL)
        except Exception as e:  # e.g. an unknown engine: fail every chunk rather than leave the player waiting
            for i in range(len(reply.chunks)):
                reply.audio[i] = e
                reply.ready[i].set()
            return
        tmp_dir = None

        def chunk_path(i):
            # Kokoro stays in memory; only the engines that write a file get a private temp folder
            nonlocal tmp_dir
            if tmp_dir is None:
                tmp_dir = tempfile.mkdtemp(prefix="speak_")
            return os.path.join(tmp_dir, str(i))

        try:
            i = 0
            while True:
                with self.cond:
                    while not reply.cancelled and i > reply.index + LOOKAHEAD:
                        self.cond.wait()
                    i = max(i, reply.index)  # skipped chunks are never synthesized
                    if reply.cancelled or i >= len(reply.chunks):
                        return
                    # this chunk's text and slots, kept even if a skip splits the rest again meanwhile
                    _, text, pause = reply.chunks[i]
                    audio, ready = reply.audio, reply.ready
                    reply.making = i
                speed = synth.state["speed"] = speak.load_state()["speed"]  # changes apply from the next chunk
                try:
                    out = synth.synth(speak.speakable(text), lambda: chunk_path(i), in_memory=True)
                    if isinstance(out, str):
                        audio[i] = load_audio(out)
                        os.remove(out)
                    else:
                        # Kokoro trims the silence off its audio: put back a pause that fits the break
                        silence = np.zeros(int(pause / speed * RATE), dtype=np.float32)
                        audio[i] = np.concatenate([out, silence])
                except Exception as e:
                    audio[i] = e
                with self.cond:  # together, or a skip landing on it between the two would split it again
                    ready[i].set()
                    reply.making = None
                i += 1
        finally:
            reply.making = None
            if tmp_dir:
                shutil.rmtree(tmp_dir, ignore_errors=True)
