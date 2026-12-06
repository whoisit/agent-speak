"""Glowing outline on the window of the session that is speaking, pulsing with the tray LED.

An overlay (see overlay.py) covers the target window's visible frame, plus a margin when the glow
reaches outside it. Two layers are drawn in it:
- the soft glow: the LED's bright blue at the window edge, fading to fully transparent outside it
  (/speak glow outside) or toward the middle (/speak glow inside), at state["glow_opacity"];
- the line (/speak glow line): a thin bright stroke on the window edge, fading to transparent
  on both sides, inward and outward. Its center is a hot core in state["glow_line_color"], turning
  to the glow's blue as it fades, at state["glow_line_opacity"].
Both follow the window's rounded corners; the middle is fully transparent. The whole overlay's
opacity follows the LED. Runs on the UI's Tk thread.

The ring is only rendered when the overlay's size changes; every other frame just moves it and
sets its opacity, so the animation stays cheap.
"""
import re
import sys
import time

import numpy as np

import speak
import windows
from overlay import Overlay, fill

COLOR = (80, 170, 255)                # the LED's bright blue
INSIDE = 3                            # outline width inside the window edge, at 96 dpi
# The glow's width comes from state["glow_size"] and the window's corner radius from
# state["glow_corner"] (/speak glow size|corner). For "auto": Windows 11 rounds window corners,
# Windows 10 doesn't. The glow's outer corners are always rounded, since it fades by true distance.
AUTO_CORNER = 8 if sys.getwindowsversion().build >= 22000 else 0
MIN_ALPHA, MAX_ALPHA = 70, 255        # overlay opacity at LED level 0 / 1
FADE = 0.25                           # seconds to fade out after the reply ends
FPS = 25
SETTINGS_EVERY = 1.0                  # seconds between re-reading the glow on/off setting


def ring_alpha(dist, outside, inside):
    """Opacity by signed distance to the window's edge (negative inside): transparent at `outside`
    beyond it, brightening quickly toward it, then opaque for `inside` pixels in, with an
    anti-aliased inner edge."""
    fade = np.clip((outside - dist) / outside, 0.0, 1.0) ** 2
    return fade * np.clip(dist + inside + 0.5, 0.0, 1.0)


def line_alpha(dist, width):
    """Opacity of the line by signed distance to the window's edge: full on the edge, falling
    steeply at first (the hot core) and reaching transparent `width` pixels away on either side."""
    return np.clip(1 - np.abs(dist) / width, 0.0, 1.0) ** 2


def hex_color(value, default):
    """'#e0f0ff' -> (224, 240, 255); the default if it isn't a 6-digit hex color."""
    value = str(value or "").lstrip("#")
    return tuple(int(value[i:i + 2], 16) for i in (0, 2, 4)) if re.fullmatch(r"[0-9a-fA-F]{6}", value) else default


def inner_alpha(dx, dy, size):
    """Opacity for a glow inside the window, by distance to the nearest side and to the nearest top
    or bottom edge: opaque at the edge, fading to transparent `size` pixels in. The two fades are
    combined like two layers of tint, so corners are smooth (a distance to the whole rectangle
    would leave sharp diagonal seams there)."""
    fade = lambda d: np.clip((size - d) / size, 0.0, 1.0) ** 2
    return 1 - (1 - fade(dx)) * (1 - fade(dy))


class Glow:
    def __init__(self, root, player, tray):
        self.player, self.tray = player, tray
        self.overlay = Overlay(root)
        self.scale = self.overlay.scale
        self.inside = round(INSIDE * self.scale)
        self._apply_settings(speak.DEFAULT_STATE)
        self.checked = 0.0
        self._tick()

    def _apply_settings(self, state):
        """Glow and line settings; any change to what the ring looks like re-renders it."""
        default = speak.DEFAULT_STATE

        def number(key, low, high, fallback=None):
            """A setting kept in the range /speak allows, whatever a hand edit put in the file."""
            try:
                return min(max(float(state.get(key, default.get(key, fallback))), low), high)
            except (TypeError, ValueError):
                return fallback if fallback is not None else default[key]
        percent = lambda key: number(key, 1, 100) / 100
        self.enabled = state.get("glow", True)
        self.inner = state.get("glow_side") == "inside"
        size = number("glow_size", 1, 100)
        corner = AUTO_CORNER if state.get("glow_corner", "auto") == "auto" else number("glow_corner", 0, 50, AUTO_CORNER)
        self.outside, self.corner = max(1, round(size * self.scale)), round(corner * self.scale)
        self.line = state.get("glow_line", default["glow_line"])
        self.line_width = max(1, round(number("glow_line_width", 1, 30) * self.scale))
        self.line_color = hex_color(state.get("glow_line_color"), hex_color(default["glow_line_color"], COLOR))
        # The overlay as a whole is as opaque as its brightest layer; each layer is painted at its
        # share of that, so either can be brighter than the other.
        glow, line = percent("glow_opacity"), percent("glow_line_opacity") if self.line else 0.0
        self.opacity = max(glow, line)
        self.glow_share, self.line_share = glow / self.opacity, line / self.opacity

    def _margin(self):
        """How far the overlay reaches outside the window."""
        return max(0 if self.inner else self.outside, self.line_width if self.line else 0)

    def _look(self):
        """Everything the ring's pixels depend on besides its size."""
        return (self.inner, self.outside, self.corner, self.line, self.line_width, self.line_color,
                round(self.glow_share, 3), round(self.line_share, 3))

    def _tick(self):
        try:
            self._update()
            self.last_error = None
        except Exception as e:  # never let a bad frame stop the animation loop
            if str(e) != getattr(self, "last_error", None):  # once, not 25 times a second
                print(f"Glow error: {e}", flush=True)
                self.last_error = str(e)
        self.overlay.win.after(1000 // FPS, self._tick)

    def _update(self):
        reply = self.player.current
        overlay = self.overlay
        if not reply and not overlay.shown:
            return
        now = time.monotonic()
        if now - self.checked > SETTINGS_EVERY:
            self.checked = now  # first, so bad settings are retried once a second, not every frame
            self._apply_settings(speak.load_state())
        state = self.player.status()[0]
        target = reply.window if self.enabled and reply and state in ("speaking", "paused") else None
        rect = windows.frame_rect(target) if target else None
        if rect:
            overlay.alpha = (MIN_ALPHA + (MAX_ALPHA - MIN_ALPHA) * self.tray.brightness) * self.opacity
            left, top, right, bottom = rect
            margin = self._margin()
            overlay.show(target, left - margin, top - margin, right - left + 2 * margin,
                         bottom - top + 2 * margin, self._look(), self._paint_ring)
        elif overlay.shown:  # fade out where it was, then hide
            overlay.alpha -= MAX_ALPHA * self.opacity / (FADE * FPS)
            if overlay.alpha <= 0:
                overlay.hide()
            else:
                overlay.present()

    def _paint_ring(self, pixels):
        """Fill the four edge strips, coloring each pixel by its distance to the window's
        (rounded) rectangle, so the corners curve."""
        height, width = pixels.shape[:2]
        size, corner = self.outside, self.corner
        margin = self._margin()  # the overlay reaches this far outside the window
        reach_in = max(size if self.inner else self.inside, self.line_width if self.line else 0)
        strip = margin + reach_in + corner + 1  # holds a rounded inner corner
        cx, cy = width / 2, height / 2  # window center in overlay pixels
        ys, xs = np.arange(height) + 0.5, np.arange(width) + 0.5
        regions = [(slice(0, strip), slice(None)), (slice(height - strip, None), slice(None)),
                   (slice(strip, height - strip), slice(0, strip)),
                   (slice(strip, height - strip), slice(width - strip, None))]
        for rows, cols in regions:
            if not len(ys[rows]) or not len(xs[cols]):
                continue

            def dist(radius):
                """Signed distance to the window's rectangle with corners rounded by `radius`."""
                qy = (np.abs(ys[rows] - cy) - (cy - margin - radius))[:, None]
                qx = (np.abs(xs[cols] - cx) - (cx - margin - radius))[None, :]
                return (np.hypot(np.maximum(qx, 0), np.maximum(qy, 0))
                        + np.minimum(np.maximum(qx, qy), 0) - radius)

            edge = dist(corner)
            if self.inner:  # faded from each edge, then cut off at the window's rounded corners
                dy = (np.minimum(ys[rows], height - ys[rows]) - margin)[:, None]
                dx = (np.minimum(xs[cols], width - xs[cols]) - margin)[None, :]
                glow = inner_alpha(dx, dy, size) * np.clip(0.5 - edge, 0.0, 1.0)
            else:
                glow = ring_alpha(edge, size, self.inside)
            glow = glow * self.glow_share
            if not self.line:
                fill(pixels[rows, cols], COLOR, glow)
                continue
            core = line_alpha(edge, self.line_width)[..., None]  # 1 on the edge, 0 at the line's ends
            line = core * self.line_share
            color = np.array(COLOR) + (np.array(self.line_color) - np.array(COLOR)) * core ** 2  # core color only at the center
            # the line laid over the glow ("over" compositing, premultiplied)
            rgb = color * line + np.array(COLOR) * glow[..., None] * (1 - line)
            alpha = line[..., 0] + glow * (1 - line[..., 0])
            out = pixels[rows, cols]
            out[..., :3] = np.round(rgb[..., ::-1])
            out[..., 3] = np.round(255 * alpha)
