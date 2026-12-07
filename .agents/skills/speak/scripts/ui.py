"""Tray flyout panel and clipboard reader window, on their own Tk thread.

Panel: play/pause, next paragraph, next reply (the next queued one),
stop and clear, speed, window glow on/off, read clipboard, quit. The status line names the session speaking.
It also pops open by itself, by the tray and without taking focus, when a queued reply is about to
start (the player's handoff pause), so one click pauses it; it closes again a few seconds later.
Reader: shows the clipboard text and highlights the chunk being spoken; closing it stops that reading.
"""
import ctypes
import queue
import threading
import time
import tkinter as tk
from ctypes import wintypes

import speak
from glow import Glow
from highlight import Highlight
from textclean import clean

BG, HOVER, FG, DIM_FG = "#202020", "#383838", "#f2f2f2", "#8a8a8a"
CURRENT_BG = "#1f4a80"
ICONS = ("Segoe MDL2 Assets", 15)
TEXT = ("Segoe UI", 10)
CAPTION = ("Segoe UI", 8)
PLAY, PAUSE, PARAGRAPH, NEXT, STOP = "", "", "", "", ""
PASTE, POWER, MINUS, PLUS, GLOW = "", "", "", "", ""
STATUS = {"loading": "Loading voice model", "idle": "Ready", "speaking": "Speaking", "paused": "Paused"}
LINGER = 3.0  # seconds a popped-open panel stays after the next reply starts (or the mouse leaves it)
GWL_EXSTYLE, WS_EX_NOACTIVATE = -20, 0x08000000


def work_area():
    """Screen area not covered by the taskbar: (left, top, right, bottom)."""
    rect = wintypes.RECT()
    ctypes.windll.user32.SystemParametersInfoW(0x30, 0, ctypes.byref(rect), 0)  # SPI_GETWORKAREA
    return rect.left, rect.top, rect.right, rect.bottom


def hex_color(rgb):
    return "#%02x%02x%02x" % rgb


class UI:
    """Owns the Tk thread; other threads hand it work through a queue."""

    def __init__(self, player, tray, on_quit):
        self.player, self.tray, self.on_quit = player, tray, on_quit
        self.calls = queue.Queue()
        threading.Thread(target=self._run, daemon=True).start()

    def toggle_panel(self):
        self.calls.put(lambda: self.panel.toggle())

    def _run(self):
        try:
            self.root = tk.Tk()
            self.root.withdraw()
            self.panel = Panel(self)
            self.glow = Glow(self.root, self.player, self.tray)
            self.highlight = Highlight(self.root, self.player)
            self.root.update()
        finally:
            # The server locked foreground changes while starting, so making these windows didn't take
            # the focus (speak_server.main); now that they exist (or failed to), lift the lock for everyone
            ctypes.windll.user32.LockSetForegroundWindow(2)  # LSFW_UNLOCK
        self._poll()
        self.root.mainloop()

    def _poll(self):
        while not self.calls.empty():
            try:
                self.calls.get()()
            except Exception as e:  # never let one call stop the poll loop
                print(f"Panel error: {e}", flush=True)
        try:
            self.panel.watch_handoff()
        except Exception as e:
            print(f"Panel error: {e}", flush=True)
        self.root.after(100, self._poll)


class Panel:
    def __init__(self, ui):
        self.ui = ui
        player = ui.player
        self.hidden_at = 0.0
        self.popped = False      # opened by a handoff, not by the user
        self.popped_for = None   # the waiting reply it was last popped open for
        self.tick_id = None      # the pending refresh, so showing again doesn't start a second loop
        self.notice = ("", 0.0)  # a short message shown over the status until its time
        self.close_at = 0.0
        self.win = win = tk.Toplevel(ui.root, bg=BG, padx=14, pady=12,
                                     highlightthickness=1, highlightbackground="#3a3a3a")
        win.withdraw()
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        win.bind("<FocusOut>", lambda e: self.hide())
        win.bind("<Escape>", lambda e: self.hide())

        header = tk.Frame(win, bg=BG)
        header.pack(fill="x")
        size = round(12 * win.winfo_fpixels("1i") / 96)
        self.led = tk.Canvas(header, width=size, height=size, bg=BG, highlightthickness=0)
        self.dot = self.led.create_oval(0, 0, size - 1, size - 1, outline="")
        self.led.pack(side="left")
        self.status = tk.Label(header, bg=BG, fg=FG, font=TEXT)
        self.status.pack(side="left", padx=8)

        controls = tk.Frame(win, bg=BG)
        controls.pack(pady=(12, 8))
        self.play = self.button(controls, PLAY, "Play", self.play_pressed)
        self.button(controls, PARAGRAPH, "Paragraph", player.skip_paragraph)
        self.button(controls, NEXT, "Reply", player.next_reply)
        self.button(controls, STOP, "Stop all", player.stop)

        bottom = tk.Frame(win, bg=BG)
        bottom.pack(fill="x", pady=(4, 0))
        tk.Label(bottom, text="Speed", bg=BG, fg=DIM_FG, font=TEXT).pack(side="left")
        self.small_button(bottom, MINUS, lambda: self.change_speed(-0.1))
        self.speed = tk.Label(bottom, bg=BG, fg=FG, font=TEXT, width=5)
        self.speed.pack(side="left")
        self.small_button(bottom, PLUS, lambda: self.change_speed(0.1))
        self.small_button(bottom, POWER, self.quit, side="right")
        self.small_button(bottom, PASTE, self.read_clipboard, side="right", caption="Read clipboard")
        self.glow_label = self.small_button(bottom, GLOW, self.toggle_glow, side="right", caption="Glow")

    # --- widgets ---

    def button(self, parent, glyph, caption, action):
        frame = tk.Frame(parent, bg=BG, padx=10, pady=6, cursor="hand2")
        frame.pack(side="left", padx=2)
        icon = tk.Label(frame, text=glyph, bg=BG, fg=FG, font=ICONS)
        icon.pack()
        label = tk.Label(frame, text=caption, bg=BG, fg=DIM_FG, font=CAPTION)
        label.pack()
        self.clickable(frame, action)
        return icon, label

    def small_button(self, parent, glyph, action, side="left", caption=None):
        frame = tk.Frame(parent, bg=BG, padx=6, pady=4, cursor="hand2")
        frame.pack(side=side, padx=2)
        tk.Label(frame, text=glyph, bg=BG, fg=FG, font=("Segoe MDL2 Assets", 11)).pack(side="left")
        label = None
        if caption:
            label = tk.Label(frame, text=caption, bg=BG, fg=FG, font=CAPTION)
            label.pack(side="left", padx=(6, 0))
        self.clickable(frame, action)
        return label

    def clickable(self, frame, action):
        widgets = [frame, *frame.winfo_children()]
        paint = lambda color: [w.configure(bg=color) for w in widgets]
        for w in widgets:
            w.bind("<Button-1>", lambda e: (action(), self.refresh()))
            w.bind("<Enter>", lambda e: paint(HOVER))
            w.bind("<Leave>", lambda e: paint(BG))

    # --- behavior ---

    def toggle(self):
        if self.win.winfo_viewable():
            self.hide()
        elif time.monotonic() - self.hidden_at > 0.3:  # the tray click that just closed it by focus loss
            self.show()

    def show(self, popped=False):
        """Open by the mouse pointer, focused; or popped=True: by the tray, leaving the focus where it is."""
        state = speak.load_state()
        self.speed.configure(text=f"{state['speed']:.1f}×")
        self.show_glow(state.get("glow", True))
        self.refresh()
        self.win.update_idletasks()
        w, h = self.win.winfo_reqwidth(), self.win.winfo_reqheight()
        px, py = self.win.winfo_pointerxy()
        left, top, right, bottom = work_area()
        if popped:  # by the tray: the corner of the work area next to the taskbar
            x = left + 8 if left > 0 else right - w - 8   # taskbar on the left
            y = top + 8 if top > 0 else bottom - h - 8    # taskbar at the top
        else:
            x = min(max(px - w // 2, left + 8), right - w - 8)
            y = bottom - h - 8 if py > (top + bottom) / 2 else top + 8  # taskbar at the bottom or top
        self.win.geometry(f"+{x}+{y}")
        self._set_no_activate(popped)
        self.popped, self.close_at = popped, time.monotonic() + LINGER
        self.win.deiconify()
        self._set_no_activate(popped)  # again, in case mapping the window reset its styles
        self.win.lift()
        if not popped:
            self.win.focus_force()
        if self.tick_id is None:  # on the next turn of the loop: a first show maps the window only then
            self.tick_id = self.win.after(80, self._tick)

    def hide(self):
        self.popped = False
        if self.win.winfo_viewable():
            self.win.withdraw()
            self.hidden_at = time.monotonic()

    def watch_handoff(self):
        """Pop open when the next queued reply is about to start; once it plays, close again after
        LINGER seconds, unless paused or the mouse is over the panel."""
        player = self.ui.player
        waiting = player.waiting
        if waiting is not None and waiting is not self.popped_for:
            if not self.win.winfo_viewable():
                self.show(popped=True)
            self.popped_for = waiting  # after show(): if it failed, the next call tries again
        if not self.popped or not self.win.winfo_viewable():
            return
        if player.waiting is not None or player.status()[0] == "paused" or self._pointer_inside():
            self.close_at = time.monotonic() + LINGER
        elif time.monotonic() > self.close_at:
            self.hide()

    def _pointer_inside(self):
        px, py = self.win.winfo_pointerxy()
        x, y = self.win.winfo_rootx(), self.win.winfo_rooty()
        return x <= px < x + self.win.winfo_width() and y <= py < y + self.win.winfo_height()

    def _set_no_activate(self, on):
        """A no-activate window takes clicks but never the focus, so typing stays in the terminal."""
        user32 = ctypes.windll.user32
        hwnd = int(self.win.wm_frame(), 16)
        style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        style = style | WS_EX_NOACTIVATE if on else style & ~WS_EX_NOACTIVATE
        user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style)

    def refresh(self):
        player = self.ui.player
        state, queued, source = player.status()
        waiting = player.waiting
        held = player.held_by
        if time.monotonic() < self.notice[1]:
            self.status.configure(text=self.notice[0])
        elif waiting is not None:  # handoff: the next reply starts in a moment unless paused
            left = max(0.0, player.wait_until - time.monotonic())
            when = {"typing": "after you type", "talking": "after the microphone"}.get(held, f"in {left:.1f} s")
            self.status.configure(text=f"Up next{f' · {waiting.label}' if waiting.label else ''} {when}")
        else:
            self.status.configure(text=STATUS[state] + (f" · {source}" if source else "")
                                  + (f" · {queued} queued" if queued else ""))
        # the button shows what a click does: pause a countdown; play a held or paused reply
        speaking = state == "speaking" or waiting is not None and not held and state != "paused"
        self.play[0].configure(text=PAUSE if speaking else PLAY)
        self.play[1].configure(text="Pause" if speaking else "Play")
        self.led.itemconfigure(self.dot, fill=hex_color(self.ui.tray.color))

    def _tick(self):
        self.tick_id = None
        if self.win.winfo_viewable():
            try:
                self.refresh()
            except Exception as e:  # one bad refresh mustn't freeze the open panel
                print(f"Panel refresh failed: {e}", flush=True)
            self.tick_id = self.win.after(80, self._tick)

    def play_pressed(self):
        """Play / pause, as the button showed when clicked; Play starts a reply held for typing or
        talking."""
        self.ui.player.press("pause" if self.play[1].cget("text") == "Pause" else "play")

    def change_speed(self, delta):
        state = speak.update_state(
            lambda s: s.update(speed=round(min(max(s["speed"] + delta, 0.5), 2.0), 2)))
        self.speed.configure(text=f"{state['speed']:.1f}×")

    def toggle_glow(self):
        state = speak.update_state(lambda s: s.update(glow=not s.get("glow", True)))
        self.show_glow(state["glow"])

    def show_glow(self, on):
        self.glow_label.configure(text="Glow on" if on else "Glow off", fg=FG if on else DIM_FG)

    def read_clipboard(self):
        try:
            text = clean(self.win.clipboard_get())
        except tk.TclError:  # empty, or not text
            text = ""
        reply = self.ui.player.say(text, {"label": "Clipboard", "immediate": True}) if text else None
        if not reply:
            self.notice = ("Clipboard has no text", time.monotonic() + 2.5)
            return
        self.hide()
        Reader(self.ui, reply)

    def quit(self):
        self.hide()
        self.ui.on_quit()


class Reader:
    """Transient window that follows along: spoken chunks grey out, the current one is highlighted."""

    def __init__(self, ui, reply):
        self.ui, self.reply = ui, reply
        self.win = win = tk.Toplevel(ui.root, bg=BG)
        win.title("Speak: clipboard, waiting its turn")  # _tick switches it once this reply plays
        k = win.winfo_fpixels("1i") / 96
        left, top, right, bottom = work_area()
        w, h = round(640 * k), round(460 * k)
        win.geometry(f"{w}x{h}+{(left + right - w) // 2}+{(top + bottom - h) // 2}")
        win.protocol("WM_DELETE_WINDOW", self.close)
        win.bind("<Escape>", lambda e: self.close())

        self.text = text = tk.Text(win, wrap="word", bg=BG, fg=FG, font=("Segoe UI", 12), relief="flat",
                                   padx=24, pady=18, spacing1=2, spacing2=4, highlightthickness=0,
                                   insertwidth=0, cursor="arrow")
        text.pack(fill="both", expand=True)  # no scrollbar (native one is light); wheel scrolls, view follows
        text.tag_configure("done", foreground=DIM_FG)
        text.tag_configure("current", background=CURRENT_BG, foreground="#ffffff")

        shown = "\n\n".join(reply.paragraphs)
        self._find_spans()
        text.insert("1.0", shown)
        text.configure(state="disabled")
        self.shown = None
        win.lift()
        win.focus_force()
        self._tick()

    def _find_spans(self):
        """Character span of each chunk in the displayed text, where its lines (paragraphs) are a
        blank line apart. Found again when a skip splits the rest of the reply anew."""
        shown = "\n\n".join(self.reply.paragraphs)
        self.chunks, self.spans, cursor = self.reply.chunks, [], 0
        for _, chunk, _ in self.chunks:
            chunk = chunk.replace("\n", "\n\n")
            at = shown.find(chunk, cursor)
            self.spans.append((at, at + len(chunk)) if at >= 0 else None)
            cursor = at + len(chunk) if at >= 0 else cursor

    def _tick(self):
        if not self.win.winfo_exists():
            return
        player, reply = self.ui.player, self.reply
        if reply.cancelled and player.current is not reply:  # finished, skipped or stopped
            self._mark(len(self.spans))
            self.ui.root.after(2000, lambda: self.win.winfo_exists() and self.win.destroy())
            return
        title = "Speak: reading clipboard" if player.current is reply else "Speak: clipboard, waiting its turn"
        if self.win.title() != title:
            self.win.title(title)
        if reply.chunks is not self.chunks:  # a skip split the rest of the reply anew
            self._find_spans()
            self.shown = None
        if player.current is reply and reply.index != self.shown:
            self._mark(reply.index)
        self.ui.root.after(100, self._tick)

    def _mark(self, index):
        self.shown = index
        text = self.text
        text.tag_remove("done", "1.0", "end")
        text.tag_remove("current", "1.0", "end")
        pos = lambda n: f"1.0 + {n} chars"
        done_end = next((s[0] for s in self.spans[index:] if s), None)
        text.tag_add("done", "1.0", pos(done_end) if done_end is not None else "end")
        span = self.spans[index] if index < len(self.spans) else None
        if span:
            text.tag_add("current", pos(span[0]), pos(span[1]))
            text.see(pos(span[1]))
            text.see(pos(span[0]))

    def close(self):
        self.ui.player.cancel(self.reply)
        self.win.destroy()
