"""Is the user typing or talking? The player holds the next queued reply while they are.

Typing: Windows only reports when the last keyboard or mouse input happened (GetLastInputInfo), so a
background thread samples it with the mouse position: input while the pointer stayed put is a key,
a click or the scroll wheel, and counts as typing; moving the mouse doesn't.
Talking: an app is using the microphone right now (dictation, a voice prompt, a call), as recorded
in Windows' privacy settings, the same record behind the microphone icon in the taskbar.
"""
import ctypes
import threading
import time
import winreg
from ctypes import wintypes

SAMPLE = 0.05      # seconds between input samples
MIC_EVERY = 0.5    # seconds between microphone checks
MICROPHONE = r"Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\microphone"


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]


user32 = ctypes.windll.user32
_typed = 0.0                   # time.monotonic() of the last typing
_mic = (0.0, False)            # (checked at, in use)
_started = threading.Lock()
_running = False


def last_typed():
    """time.monotonic() of the last key, click or scroll (0 if none seen yet)."""
    start()
    return _typed


def microphone_in_use():
    global _mic
    now = time.monotonic()
    if now - _mic[0] > MIC_EVERY:
        _mic = (now, _any_app_recording())
    return _mic[1]


def start():
    """Start watching the input (idempotent); typing before this isn't known."""
    global _running
    with _started:
        if not _running:
            _running = True
            threading.Thread(target=_watch, daemon=True).start()


def _watch():
    global _typed
    info, point = LASTINPUTINFO(ctypes.sizeof(LASTINPUTINFO)), wintypes.POINT()
    last_input, last_point = None, None
    while True:
        user32.GetLastInputInfo(ctypes.byref(info))
        user32.GetCursorPos(ctypes.byref(point))
        where = (point.x, point.y)
        if last_input is not None and info.dwTime != last_input and where == last_point:
            _typed = time.monotonic()
        last_input, last_point = info.dwTime, where
        time.sleep(SAMPLE)


def _any_app_recording():
    """True if any app has the microphone open: its LastUsedTimeStop is 0 while recording."""
    for path in (MICROPHONE, MICROPHONE + r"\NonPackaged"):
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as apps:
                for i in range(winreg.QueryInfoKey(apps)[0]):
                    try:
                        with winreg.OpenKey(apps, winreg.EnumKey(apps, i)) as app:
                            if (winreg.QueryValueEx(app, "LastUsedTimeStop")[0] == 0
                                    and winreg.QueryValueEx(app, "LastUsedTimeStart")[0] != 0):
                                return True
                    except OSError:  # an app key without usage values (e.g. NonPackaged itself)
                        continue
        except OSError:
            continue
    return False
