"""Install the speak skill and the auto-speak hooks into Google Antigravity (user scope).

Run once from the repo's venv:  venv\\Scripts\\python .agents\\skills\\speak\\scripts\\install_antigravity.py
Re-running is safe (also after moving the repo); hooks.json is backed up to hooks.json.bak-speak first.
"""
import os
import sys
import json
import shutil
import ctypes

SCRIPTS = os.path.dirname(os.path.abspath(__file__)).replace("\\", "/")
SKILL_SRC = os.path.join(os.path.dirname(SCRIPTS), "SKILL.md")
REPO = SCRIPTS.rsplit("/", 4)[0]  # <repo>/.agents/skills/speak/scripts
VENV_PY = f"{REPO}/venv/Scripts/python.exe"
PY = VENV_PY if os.path.exists(VENV_PY) else sys.executable.replace("\\", "/")
CONFIG_DIR = os.path.expanduser("~/.gemini/config")
SKILL_DIR = os.path.join(CONFIG_DIR, "skills", "speak")
HOOKS_PATH = os.path.join(CONFIG_DIR, "hooks.json")


def cmd_path(path):
    """Unquoted path for Antigravity's cmd /c runner (Go escapes quotes as \\", which cmd rejects)."""
    if " " not in path:
        return path
    buf = ctypes.create_unicode_buffer(32768)
    n = ctypes.windll.kernel32.GetShortPathNameW(path, buf, len(buf))
    short = buf.value.replace("\\", "/") if 0 < n < len(buf) else ""
    if not short or " " in short:  # 8.3 names are off on this drive: no space-free form exists
        sys.exit(f"Can't install: {path} has a space, and its drive has no short (8.3) names to avoid "
                 "it. Move the Speak folder (and its venv) to a path without spaces and run this again.")
    return short


HOOKS = {  # event -> script; the prompt hook answers /speak itself so it never costs a model turn
    "Stop": "agy_stop_hook.py",
    "PreInvocation": "agy_prompt_hook.py",
}


def save_json(path, data):
    """Write to a temp file and swap it in: a failure midway never leaves a truncated config."""
    tmp = path + ".speak-tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


# Everything that can fail comes first, so a failed install leaves the old one as it was
commands = {event: f"{cmd_path(PY)} {cmd_path(SCRIPTS + '/' + script)}" for event, script in HOOKS.items()}
hooks = {}
if os.path.exists(HOOKS_PATH):
    try:
        with open(HOOKS_PATH, "r", encoding="utf-8-sig") as f:  # -sig: a file saved with a BOM still reads
            hooks = json.load(f)
    except ValueError as e:
        sys.exit(f"Can't install: {HOOKS_PATH} isn't valid JSON ({e}). Fix or remove it, then run this again.")
    if not isinstance(hooks, dict):
        sys.exit(f"Can't install: {HOOKS_PATH} doesn't hold a JSON object.")

# Global skill: the repo's SKILL.md with its repo-relative paths made absolute
with open(SKILL_SRC, "r", encoding="utf-8") as f:
    skill = f.read()
win = lambda path: path.replace("/", "\\")
skill = (skill.replace('"venv\\Scripts\\python.exe"', f'"{win(PY)}"')
              .replace('".agents\\skills\\speak\\scripts\\', f'"{win(SCRIPTS)}\\')
              .replace("Paths below are relative to\nthe Speak repository root.", f"Installed from `{win(REPO)}`."))
os.makedirs(SKILL_DIR, exist_ok=True)
with open(os.path.join(SKILL_DIR, "SKILL.md"), "w", encoding="utf-8") as f:
    f.write(skill)
print("Wrote ~/.gemini/config/skills/speak/SKILL.md")

# Earlier installs copied the hook and a wrapper next to the skill; they now run from the repo
old_scripts = os.path.join(SKILL_DIR, "scripts")
if os.path.isdir(old_scripts):
    shutil.rmtree(old_scripts)
    print("Removed the old copied scripts from ~/.gemini/config/skills/speak/scripts")

if os.path.exists(HOOKS_PATH):
    if not os.path.exists(HOOKS_PATH + ".bak-speak"):  # keep the copy from before the first install
        shutil.copyfile(HOOKS_PATH, HOOKS_PATH + ".bak-speak")
    shutil.copyfile(HOOKS_PATH, HOOKS_PATH + ".bak-speak-last")  # and the one from just before this run
hooks.pop("speak-stop", None)
hooks["speak"] = {event: [{"type": "command", "command": command, "timeout": 10}]
                  for event, command in commands.items()}
save_json(HOOKS_PATH, hooks)
print("Installed the Stop and PreInvocation hooks in ~/.gemini/config/hooks.json (backup: hooks.json.bak-speak)")

print("Done. Restart Antigravity, then try /speak on and /speak test.")
