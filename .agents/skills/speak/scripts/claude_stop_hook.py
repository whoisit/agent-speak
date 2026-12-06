"""Claude Code Stop hook: speaks a cleaned-up version of Claude's final reply.

Does nothing unless /speak is on. Synthesis and playback run in the background
speech server so the hook returns immediately.
"""
import os
import sys
import json

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def last_reply_from_transcript(path):
    """Return the text of the last assistant message that contains text."""
    if not path or not os.path.exists(path):
        return ""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            for chunk_size in (262144, size):
                f.seek(max(0, size - chunk_size))
                lines = f.read().decode("utf-8", errors="replace").splitlines()
                for line in reversed(lines):
                    if '"assistant"' not in line:
                        continue
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        continue
                    if entry.get("type") != "assistant":
                        continue
                    content = entry.get("message", {}).get("content", [])
                    text = content if isinstance(content, str) else "\n".join(
                        b.get("text", "") for b in content if b.get("type") == "text"
                    )
                    if text.strip():
                        return text
                if chunk_size >= size:
                    break
    except Exception:
        pass
    return ""


def main():
    try:
        run()
    except (Exception, SystemExit) as e:  # a hook must never fail the agent's turn
        print(f"speak: {ascii(e)}", file=sys.stderr)  # ascii(): never fails to print


def run():
    try:
        data = json.load(sys.stdin.buffer)  # raw bytes: Windows would decode stdin as cp1252, mangling – into â€“
    except Exception:
        data = {}
    if not isinstance(data, dict):
        return
    cwd = data.get("cwd") or ""
    from speak import is_enabled
    if not is_enabled(session=data.get("session_id"), project=cwd or None, agent="claude"):
        return
    # The transcript only stands in when Claude Code doesn't send the reply at all; an empty one
    # (a turn that ended without text) must not bring back an older reply
    if "last_assistant_message" in data:
        reply = data.get("last_assistant_message") or ""
    else:
        reply = last_reply_from_transcript(data.get("transcript_path", ""))
    if not reply:
        return
    from textclean import clean
    text = clean(reply)
    if not text:
        return
    import speak_server
    import windows
    # Tagged with the session so parallel sessions take turns instead of cutting each other off,
    # and can each have their own voice and glow around their own window
    cwd = data.get("cwd") or ""
    source = {"session": data.get("session_id"), "project": cwd or None, "agent": "claude",
              "label": (os.path.basename(os.path.normpath(cwd)) or cwd) if cwd else "Claude",  # C:\ has no basename
              "window": windows.session_window()}
    # Server not running (after a reboot or the tray's Quit): start it with this reply
    if not speak_server.request({"cmd": "speak", "text": text, **source}):
        speak_server.start_detached(text, source)


if __name__ == "__main__":
    main()
