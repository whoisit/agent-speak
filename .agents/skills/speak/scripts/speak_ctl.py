"""Backend for the Claude Code and Antigravity /speak slash command.

Usage: speak_ctl.py [on|off|default [--session|--project|--agent|--all]|status|voices|voice <name|default> [--session|--project|--agent]|
       engine <google|kokoro|edge|piper>|speed <1.1>|glow <on|off|inside|outside|size <px>|opacity <1-100>|corner <px|auto>|line <on|off|width <px>|opacity <1-100>|color <#rrggbb>>>|highlight <on|off>|handoff <seconds>|idle <minutes>|model <small|full>|test]
Plain on/off/default and no arguments (toggle) act on this session only; --all sets what every session inherits.
"""
import os
import re
import copy
import difflib
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import speak
from speak import load_state, save_changes, stop_standalone, override_key, voices_for, PIPER_MODELS_DIR
import speak_server

SCOPES = ("--session", "--project", "--agent", "--all")
AGENTS = {"antigravity": "antigravity", "agy": "antigravity", "claude": "claude"}
MAX_SESSION_OVERRIDES = 50  # session overrides outlive their sessions; keep only the newest


def clear_voice_overrides(state):
    """Drop every session / project / agent voice, keeping their on/off settings."""
    overrides = state.get("voice_overrides", {})
    for name in list(overrides):
        for key in ("kokoro_voice", "voice", "edge_voice"):
            overrides[name].pop(key, None)
        if not overrides[name]:
            del overrides[name]


def clear_enabled_overrides(state):
    """Drop every session / project / agent on-off override, keeping their voices."""
    overrides = state.get("voice_overrides", {})
    for name in list(overrides):
        overrides[name].pop("enabled", None)
        if not overrides[name]:
            del overrides[name]


_agent = []


def this_agent():
    """The agent running this command: the nearest agent process above us, else the environment.

    The environment alone misleads: agy started from a Claude Code terminal inherits CLAUDECODE."""
    if not _agent:
        import windows
        _agent.append(windows.agent_process()[0] or ("claude" if os.environ.get("CLAUDECODE") else "antigravity"))
    return _agent[0]


def scope_target(scope, explicit_agent=None):
    """(scope, value) for the session, project or agent running this command; value is None if unknown."""
    if scope == "session":
        # Only this agent's own ID: agy started from a Claude Code terminal inherits Claude's session ID
        if this_agent() == "claude":
            return scope, os.environ.get("CLAUDE_CODE_SESSION_ID")
        from speak import antigravity_session_here
        return scope, os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or antigravity_session_here()
    if scope == "project":
        return scope, os.getcwd()
    return scope, explicit_agent or this_agent()


def set_override(state, scope, value, key, val):
    """Set (or with val=None clear) one scope's voice or enabled override; returns a sentence describing it."""
    overrides = state.setdefault("voice_overrides", {})
    name = override_key(scope, value)
    where = {"session": "this session", "project": f"project {os.path.basename(value) or value}",
             "agent": value.capitalize()}[scope]
    entry = dict(overrides.pop(name, {}))  # re-insert so the newest sessions are kept when pruning
    if val is None:
        if key == "enabled":
            entry.pop("enabled", None)
            msg = f"Speech for {where} reset to the default."
        else:
            for k in ("kokoro_voice", "voice", "edge_voice"):
                entry.pop(k, None)
            msg = f"Voice for {where} reset to the default."
        if entry:
            overrides[name] = entry
        return msg
    entry[key] = val
    overrides[name] = entry
    sessions = [k for k in overrides if k.startswith("session:")]
    for old in sessions[:-MAX_SESSION_OVERRIDES]:
        del overrides[old]
    if key == "enabled":
        return f"Speech for {where} turned {'ON' if val else 'OFF'}."
    return f"Voice for {where} set to {val}."


KOKORO_VOICES = [
    "af_alloy", "af_aoede", "af_bella", "af_heart", "af_jessica", "af_kore", "af_nicole", "af_nova",
    "af_river", "af_sarah", "af_sky", "am_adam", "am_echo", "am_eric", "am_fenrir", "am_liam",
    "am_michael", "am_onyx", "am_puck", "am_santa", "bf_alice", "bf_emma", "bf_isabella", "bf_lily",
    "bm_daniel", "bm_fable", "bm_george", "bm_lewis",
]
CHIRP_VOICES = [
    "Achernar", "Achird", "Algenib", "Algieba", "Alnilam", "Aoede", "Autonoe", "Callirrhoe", "Charon",
    "Despina", "Enceladus", "Erinome", "Fenrir", "Gacrux", "Iapetus", "Kore", "Laomedeia", "Leda", "Orus",
    "Puck", "Pulcherrima", "Rasalgethi", "Sadachbia", "Sadaltager", "Schedar", "Sulafat", "Umbriel",
    "Vindemiatrix", "Zephyr", "Zubenelgenubi",
]
EDGE_VOICES = [
    "en-US-AndrewNeural", "en-US-AvaNeural", "en-US-BrianNeural", "en-US-EmmaNeural", "en-US-AriaNeural",
    "en-US-ChristopherNeural", "en-US-EricNeural", "en-US-GuyNeural", "en-US-JennyNeural", "en-US-MichelleNeural",
    "en-US-RogerNeural", "en-US-SteffanNeural", "en-GB-LibbyNeural", "en-GB-MaisieNeural", "en-GB-RyanNeural",
    "en-GB-SoniaNeural", "en-GB-ThomasNeural",
]


def list_voices(state):
    """Voices for the active engine, with the current one marked by *."""
    engine = state["engine"]
    mark = lambda name, current: f"*{name}*" if name == current else name
    if engine == "kokoro":
        groups = {"American female": "af_", "American male": "am_", "British female": "bf_", "British male": "bm_"}
        lines = [f"{label}: " + ", ".join(mark(n.split("_")[1], state["kokoro_voice"].split("_")[1])
                                          for n in KOKORO_VOICES if n.startswith(prefix))
                 for label, prefix in groups.items()]
    elif engine == "google":
        current = state["voice"].split("-")[-1]
        lines = ["Chirp 3 HD: " + ", ".join(mark(n, current) for n in CHIRP_VOICES),
                 "WaveNet (fallback family): Wavenet-A to Wavenet-J, e.g. /speak voice Wavenet-D"]
    elif engine == "edge":
        current = state["edge_voice"]
        short = lambda n: n.split("-")[-1].removesuffix("Neural")
        lines = [f"Edge {region}: " + ", ".join(mark(short(n), short(current)) for n in EDGE_VOICES if f"-{region}-" in n)
                 for region in ("US", "GB")]
    else:
        files = os.listdir(PIPER_MODELS_DIR) if os.path.isdir(PIPER_MODELS_DIR) else []
        models = sorted(f.removesuffix(".onnx") for f in files if f.endswith(".onnx")) or ["none downloaded"]
        lines = ["Piper models: " + ", ".join(models) + " (uses en_US-joe-medium)"]
    return f"Voices for engine {engine} (current marked with *):\n" + "\n".join(lines)


def resolve_voice(arg, engine):
    """Map a user-typed voice to (state key, full voice name), tolerating short names and typos."""
    # Full names are taken as typed only in their exact shape; anything else goes to the fuzzy match
    if arg in KOKORO_VOICES:  # full Kokoro name
        return "kokoro_voice", arg
    if re.fullmatch(r"[a-z]{2}-[A-Z]{2}-\w+Neural", arg):  # full Edge name
        return "edge_voice", arg
    if re.fullmatch(r"[a-z]{2}-[A-Z]{2}(-[A-Za-z0-9]+){2,}", arg):  # full Google name
        return "voice", arg
    if re.fullmatch(r"[A-Za-z]+\d?-[A-Z]", arg):  # Google family short name, e.g. Wavenet-D, Neural2-A
        return "voice", f"en-US-{arg}"
    if engine == "edge":
        edge = {n.split("-")[2].removesuffix("Neural").lower(): n for n in EDGE_VOICES}
        close = difflib.get_close_matches(arg.lower(), edge, n=1, cutoff=0.75)
        return ("edge_voice", edge[close[0]]) if close else None
    kokoro = {n.split("_")[1]: n for n in KOKORO_VOICES}
    chirp = {n.lower(): n for n in CHIRP_VOICES}
    # Prefer the current engine's voices when a name exists in both (Kore, Puck, Fenrir, Aoede)
    tables = [("kokoro_voice", kokoro), ("voice", chirp)]
    if engine == "google":
        tables.reverse()
    name = arg.lower()
    for key, table in tables:
        if name in table:
            return key, table[name] if key == "kokoro_voice" else f"en-US-Chirp3-HD-{table[name]}"
    for key, table in tables:
        close = difflib.get_close_matches(name, table, n=1, cutoff=0.75)
        if close:
            return key, table[close[0]] if key == "kokoro_voice" else f"en-US-Chirp3-HD-{table[close[0]]}"
    return None


def status(state):
    # Voice and enabled state as this session would hear it, with its session / project / agent override applied
    global_enabled = state["enabled"]
    state = voices_for(state, scope_target("session")[1], os.getcwd(), this_agent())
    usage = state["usage"]
    voice = {"edge": state["edge_voice"], "kokoro": state["kokoro_voice"],
             "piper": os.path.basename(speak.VOICE_MODEL).removesuffix(".onnx")}.get(
        state["engine"], f"{state['voice']} (then {state['fallback_voice']})")
    google = ", ".join(f"{family} {usage.get(family, 0):,} / {budget:,}"
                       for family, budget in state["budgets"].items())
    idle = state.get("idle_minutes", 20)
    handoff = (f"replies wait while you type or talk, and {state['handoff']:g} s after another reply; panel pops open"
               if state["handoff"]
               else "replies start at once")
    enabled_str = f"{'ON' if state['enabled'] else 'OFF'}"
    if state["enabled"] != global_enabled:
        enabled_str += f" (default {'ON' if global_enabled else 'OFF'})"
    return (
        f"Speech is {enabled_str} | "
        f"server: {'running' if speak_server.request({'cmd': 'ping'}) else 'not running'} | engine: {state['engine']} | "
        f"voice: {voice} | local fallback: Kokoro {state['kokoro_voice']} ({state['kokoro_model']} model) | speed {state['speed']}x | "
        f"glow {'on' if state.get('glow', True) else 'off'} ({state['glow_side']}, {state['glow_size']} px, "
        f"{state['glow_opacity']}% opacity, corners {state['glow_corner']}; line "
        + (f"{state['glow_line_width']} px, {state['glow_line_opacity']}%, core {state['glow_line_color']}"
           if state["glow_line"] else "off") + ") | "
        f"highlight {'on' if state['highlight'] else 'off'} | "
        f"{handoff} | "
        f"{f'unloads after {idle} min idle' if idle else 'stays loaded'} | "
        f"Google free chars used {usage.get('month') or 'this month'}: {google}"
    )


def main(args):
    from speak import unattended
    if unattended(this_agent()):  # a headless run's model must not change the user's settings
        print("Speech is off in headless runs; settings unchanged.")
        return
    args = " ".join(args).split()  # the /speak command file may pass all arguments as one
    state = load_state()
    loaded = copy.deepcopy(state)  # only what the command changes is saved (save_changes)
    scope = next((a[2:].lower() for a in args if a.lower() in SCOPES), None)
    args = [a for a in args if a.lower() not in SCOPES]
    explicit_agent = None
    if scope == "agent":
        explicit_agent = next((AGENTS[a.lower()] for a in args if a.lower() in AGENTS), None)
        if explicit_agent:
            args = [a for a in args if a.lower() not in AGENTS]
    cmd = args[0].lower() if args else "toggle"
    arg = " ".join(args[1:]).strip()
    note = ""

    if scope and cmd not in ("toggle", "on", "off", "default", "voice"):
        print(f"/speak {cmd} applies to every session; --{scope} only goes with on, off, default and voice.")
        return
    if cmd in ("toggle", "on", "off", "default") and arg:  # e.g. "/speak off all", or a mistyped --agent name
        print(f"Unexpected '{arg}'. Scopes are --session, --project, --agent [claude|antigravity] and --all.")
        return

    if cmd in ("toggle", "on", "off", "default"):
        # Plain on/off/toggle acts on this session; --all is the global switch every session inherits
        implicit = scope is None and not scope_target("session")[1]
        if implicit and cmd == "default":
            print("This session's ID isn't available here; use --project, --agent or --all instead.")
            return
        if scope is None:
            scope = "all" if implicit else "session"
            if implicit:
                note = ("No session ID here, so this sets the default every session follows "
                        "(one with its own setting keeps it; --all resets those too).")
        if scope == "all":
            if cmd != "default":
                state["enabled"] = not state["enabled"] if cmd == "toggle" else cmd == "on"
            if not implicit:  # only an explicit --all wipes the sessions' own on/off settings
                clear_enabled_overrides(state)
            if not note:
                note = (f"Every session now follows the default (speech {'ON' if state['enabled'] else 'OFF'})."
                        if cmd == "default" else f"Speech turned {'ON' if state['enabled'] else 'OFF'} everywhere.")
        else:
            scope, value = scope_target(scope, explicit_agent)
            if not value:
                print("This session's ID isn't available here; use --project, --agent or --all instead.")
                return
            if cmd == "default":
                val = None
            elif cmd == "toggle":
                # What this scope hears now: its own override, else the broader ones above it
                session = scope_target("session")[1] if scope == "session" else None
                project = os.getcwd() if scope in ("session", "project") else None
                agent = value if scope == "agent" else this_agent()
                val = not voices_for(state, session, project, agent)["enabled"]
            else:
                val = cmd == "on"
            note = set_override(state, scope, value, "enabled", val)
    elif cmd == "voice" and arg and scope and scope != "all":
        scope, value = scope_target(scope, explicit_agent)
        if not value:
            print("This session's ID isn't available here; use --project or --agent instead.")
            return
        if arg.lower() == "default":
            note = set_override(state, scope, value, None, None)
        else:
            match = resolve_voice(arg, state["engine"])
            if not match:
                print(f"Unknown voice '{arg}'. Try /speak voices.")
                return
            note = set_override(state, scope, value, *match)
    elif cmd == "voice" and arg.lower() == "default":
        # every session's shared voice, for the engine in use, back to the one Speak ships with
        for key in {"kokoro": ["kokoro_voice"], "google": ["voice", "fallback_voice"],
                    "edge": ["edge_voice"]}.get(state["engine"], ["kokoro_voice"]):
            state[key] = speak.DEFAULT_STATE[key]
        if scope == "all":  # as with on/off --all: the sessions' own voices go too
            clear_voice_overrides(state)
    elif cmd == "voice" and arg:
        match = resolve_voice(arg, state["engine"])
        if not match:
            print(f"Unknown voice '{arg}'. Kokoro: {', '.join(n.split('_')[1] for n in KOKORO_VOICES)}. "
                  f"Google Chirp 3 HD: {', '.join(CHIRP_VOICES)}.")
            return
        key, value = match
        state[key] = value
        if scope == "all":
            clear_voice_overrides(state)
            note = "Every session now uses this voice."
    elif cmd == "engine" and arg in ("google", "kokoro", "edge", "piper"):
        state["engine"] = arg
    elif cmd == "speed" and re.fullmatch(r"\d+(\.\d+)?%?", arg):
        # "1.1", "110%" -> 1.1; clamped to a range every engine accepts
        value = float(arg.rstrip("%")) / (100 if arg.endswith("%") else 1)
        state["speed"] = round(min(max(value, 0.5), 2.0), 2)
    elif cmd == "glow" and arg in ("on", "off"):
        state["glow"] = arg == "on"
    elif cmd == "glow" and re.fullmatch(r"size \d+", arg):
        state["glow_size"] = min(max(int(arg.split()[1]), 1), 100)
    elif cmd == "glow" and arg in ("inside", "outside"):
        state["glow_side"] = arg
    elif cmd == "glow" and re.fullmatch(r"opacity \d+%?", arg):
        state["glow_opacity"] = min(max(int(arg.split()[1].rstrip("%")), 1), 100)
    elif cmd == "glow" and re.fullmatch(r"corner (\d+|auto)", arg):
        value = arg.split()[1]
        state["glow_corner"] = value if value == "auto" else min(int(value), 50)
    elif cmd == "glow" and arg in ("line on", "line off"):
        state["glow_line"] = arg == "line on"
    elif cmd == "glow" and re.fullmatch(r"line width \d+", arg):
        state["glow_line_width"] = min(max(int(arg.split()[2]), 1), 30)
    elif cmd == "glow" and re.fullmatch(r"line (opacity|intensity) \d+%?", arg):
        state["glow_line_opacity"] = min(max(int(arg.split()[2].rstrip("%")), 1), 100)
    elif cmd == "glow" and re.fullmatch(r"line colou?r #?[0-9a-fA-F]{6}", arg):
        state["glow_line_color"] = "#" + arg.split()[2].lstrip("#").lower()
    elif cmd == "highlight" and arg in ("on", "off"):
        state["highlight"] = arg == "on"
    elif cmd == "model" and arg in ("small", "full"):
        if state["kokoro_model"] != arg:
            state["kokoro_model"] = arg
            # saved before the restart, so a server another session starts meanwhile loads it too
            save_changes(loaded, state)
            loaded = copy.deepcopy(state)
            if speak_server.request({"cmd": "shutdown"}):  # restarted with the new model below
                for _ in range(50):
                    if not speak_server.request({"cmd": "ping"}, timeout=0.2):
                        break
                    time.sleep(0.1)
    elif cmd == "handoff" and re.fullmatch(r"\d+(\.\d+)?s?", arg):
        state["handoff"] = round(min(float(arg.rstrip("s")), 10.0), 1)  # 0: next reply starts at once, no panel
    elif cmd == "idle" and re.fullmatch(r"[0-9]+", arg):
        state["idle_minutes"] = int(arg)  # 0 keeps the server (and its RAM) loaded until /speak off
    elif cmd == "voices":
        print(list_voices(state))
        return
    elif cmd == "test":
        # In the voice this session would get, and queued like one of its replies
        import windows
        source = {"session": scope_target("session")[1], "project": os.getcwd(), "agent": this_agent(),
                  "label": os.path.basename(os.path.normpath(os.getcwd())) or os.getcwd(),
                  "window": windows.session_window(),  # glows the session's own window, as a reply does
                  "immediate": True}  # asked for just now: not held for the typing of the command
        if not speak_server.request({"cmd": "speak", "text": "This is how I sound.", **source}):
            speak_server.start_detached("This is how I sound.", source)
        print(status(state))  # no settings change, and no server start or stop to race the sample
        return
    elif cmd == "status":
        print(status(state))
        return
    else:
        print("Usage: /speak [on|off|default [--session|--project|--agent|--all]|status|voices|voice <name|default> [--session|--project|--agent]|engine <google|kokoro|edge|piper>|speed <1.1>|glow <on|off|inside|outside|size <px>|opacity <1-100>|corner <px|auto>|line <on|off|width <px>|opacity <1-100>|color <#rrggbb>>>|highlight <on|off>|handoff <seconds>|idle <minutes>|model <small|full>|test]")
        return

    state = save_changes(loaded, state)  # over whatever other sessions or the server saved meanwhile
    # The background server (models preloaded) runs while global or any scoped speech is on
    any_enabled = state["enabled"] or any(v.get("enabled") for v in state.get("voice_overrides", {}).values())
    if any_enabled and not speak_server.request({"cmd": "ping"}):
        speak_server.start_detached()
    elif not any_enabled:
        speak_server.request({"cmd": "shutdown"})
        stop_standalone()
    print((note + " " if note else "") + status(state))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # a pipe would be cp1252: a folder name could fail
    main(sys.argv[1:])
