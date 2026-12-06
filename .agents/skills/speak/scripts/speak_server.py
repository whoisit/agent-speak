"""Background speech server: keeps Kokoro loaded and shows a tray LED with playback controls.

Started by `/speak on` or by the Stop hook when it isn't running; stopped by `/speak off`, the
tray panel's Quit, or after `idle_minutes` without speech (the next reply starts it again). Listens on localhost only. Protocol: one JSON line
per connection, e.g.
    {"cmd": "speak", "text": "...", "session": "...", "label": "...", "project": "...", "agent": "...",
     "window": 123} | {"cmd": "stop"} | {"cmd": "pause"} | {"cmd": "ping"} | {"cmd": "shutdown"}
Everything but "text" is optional (see player.SOURCE_KEYS). Every reply queues up behind what is already playing or
waiting, whichever session sent it (see Player.say).
"""
import os
import ctypes
import sys
import json
import socket
import tempfile
import threading
import subprocess
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import speak

HOST, PORT = "127.0.0.1", 47811
IDLE_CHECK = 30  # seconds between idle checks
LOG_FILE = os.path.join(speak.SKILL_DIR, "server.log")


class SpeechServer:
    def __init__(self, sock, first=None):
        self.sock = sock
        self.lock = threading.Lock()
        self.player = None    # set once the player exists; requests before that wait in pending
        self.pending = [first] if first else []
        self.closing = False  # once set, requests are refused so their senders start a new server
        # Answer at once, even while the player, tray and panel load (a few seconds): a sender
        # that got no answer would start another server and its reply would play twice
        threading.Thread(target=self.accept_loop, daemon=True).start()
        try:
            from player import Player
            from tray import Tray
            from ui import UI
            player = Player()  # raises with no audio output device, for one
            self.tray = Tray(player, self.quit)
            self.tray.icon.on_click = UI(player, self.tray, self.quit).toggle_panel
        except BaseException:
            with self.lock:  # refuse from now on, so senders don't count on a server that isn't coming
                self.closing = True
            self.sock.close()
            raise
        with self.lock:
            self.player = player
            if not self.closing:  # else a shutdown came in while starting: serve() ends it
                for request in self.pending:  # in arrival order, ahead of anything newer
                    self._act(request)
            self.pending = []

    def quit(self):
        with self.lock:
            if self.closing:
                return
            self.closing = True
        self._close()

    def _close(self):
        """Stop taking requests, then stop the player and the tray (self.closing already set)."""
        try:
            self.sock.close()  # first, so the next reply's hook starts a new server
        except OSError:
            pass
        if self.player:
            self.player.shutdown()
        if getattr(self, "tray", None):
            self.tray.stop()

    def handle(self, conn):
        with conn:
            try:
                request = json.loads(conn.makefile("r", encoding="utf-8").readline())
            except ValueError:
                return
            if not isinstance(request, dict):
                return
            shutdown = request.get("cmd") == "shutdown"
            with self.lock:
                accepted = not self.closing
                if accepted and shutdown:
                    self.closing = True  # in the same step: no reply can be taken, then dropped
                elif accepted and self.player is None:
                    self.pending.append(request)
                elif accepted:
                    accepted = self._act(request)
            if accepted and shutdown:
                try:
                    self.sock.close()  # before answering: the sender may start a new server at once
                except OSError:
                    pass
            try:
                conn.sendall(b"ok\n" if accepted else b"no\n")
            except OSError:  # the sender gave up waiting
                pass
            finally:
                if accepted and shutdown:
                    self._close()  # whatever happened to the answer: never left half shut

    def _act(self, request):
        """Carry out a request (self.lock held); False if the player refused it."""
        cmd = request.get("cmd")
        if cmd == "speak" and request.get("text"):
            return self.player.say(request["text"], request) is not None or self.player.running
        if cmd == "stop":
            self.player.stop()
        elif cmd == "pause":
            self.player.toggle_pause()
        return True

    def accept_loop(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self.handle, args=(conn,), daemon=True).start()

    def load_models(self):
        try:
            speak.load_kokoro()
        except Exception as e:
            print(f"Kokoro preload failed (other engines still work): {e}", flush=True)
        self.player.loaded.set()

    def idle_watch(self):
        """Quit after idle_minutes (state, default 20, 0 = never) with nothing playing, paused or
        queued, so the voice model doesn't hold RAM all day; the next reply restarts the server."""
        last_busy = time.monotonic()
        while True:
            time.sleep(IDLE_CHECK)
            state, queued, _ = self.player.status()
            now = time.monotonic()
            if state != "idle" or queued:
                last_busy = now
                continue
            limit = speak.load_state().get("idle_minutes", 20)
            if limit and now - last_busy > limit * 60:
                with self.lock:  # decided together with incoming requests: none is taken, then dropped
                    state, queued, _ = self.player.status()
                    if state != "idle" or queued or self.closing:
                        continue
                    self.closing = True
                print(f"Idle for {limit} min, shutting down", flush=True)
                self._close()
                return

    def serve(self):
        if self.closing:  # a shutdown came in while starting
            self.player.shutdown()
            return
        threading.Thread(target=self.idle_watch, daemon=True).start()
        threading.Thread(target=self.load_models, daemon=True).start()
        self.tray.run()  # main thread; returns after Quit or a shutdown command
        try:
            self.sock.close()
        except OSError:
            pass


def request(payload, timeout=1.0):
    """Send one command to the server; returns False if it isn't running or refused it.

    A server that took the request but is slow to answer (busy for a moment) counts as having it:
    the sender would otherwise start a second server and the reply would play twice."""
    sent = False
    try:
        with socket.create_connection((HOST, PORT), timeout=timeout) as conn:
            conn.sendall((json.dumps(payload) + "\n").encode("utf-8"))
            sent = True
            return conn.makefile("r").readline().strip() == "ok"
    except TimeoutError:
        return sent
    except OSError:
        return False


def start_detached(text=None, source=None):
    """Launch the server as a hidden background process that outlives Claude Code.

    `text` is handed over in a temp file (as a speak request) and spoken once the voice model is loaded.
    """
    args = [os.path.join(os.path.dirname(sys.executable), "pythonw.exe"), os.path.abspath(__file__)]
    if text:
        fd, path = tempfile.mkstemp(prefix="speak_", suffix=".json")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"cmd": "speak", "text": text, **(source or {})}, f)
        args.append(path)
    flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    try:
        subprocess.Popen(args, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:  # parent job doesn't allow breakaway
        subprocess.Popen(args, creationflags=flags, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def bind():
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind((HOST, PORT))
        return sock
    except OSError:
        sock.close()
        return None


def main():
    # pythonw has no console; keep errors in a small log instead
    sys.stdout = sys.stderr = open(LOG_FILE, "a", encoding="utf-8", buffering=1)
    first = None
    if len(sys.argv) > 1:
        with open(sys.argv[1], "r", encoding="utf-8") as f:
            first = json.load(f)
        os.remove(sys.argv[1])
    sock = bind()
    if sock is None:  # already running (e.g. two replies raced to start it): hand the text over
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if request(first or {"cmd": "ping"}, timeout=5):
                return
            sock = bind()  # the other one may have been closing, and is gone now
            if sock:
                break
            time.sleep(0.2)  # or it may not be listening yet
        if sock is None:
            return
    sock.listen()
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # crisp panel and icon on scaled displays
    except OSError:
        pass
    # Started from the foreground app, this process may take the focus: the first Tk window it makes,
    # even hidden, would get it, and keys typed meanwhile go nowhere. Locking foreground changes
    # stops that; Windows lifts the lock as soon as the user presses Alt or clicks a window.
    ctypes.windll.user32.LockSetForegroundWindow(1)  # LSFW_LOCK
    SpeechServer(sock, first).serve()


if __name__ == "__main__":
    main()
