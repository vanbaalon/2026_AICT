"""`aict guard`: confine the agents that Telegram can reach to their own folder.

aict cannot stop an agent from deleting files: what an agent may do is decided by
its own tool (Claude Code, Codex, ...). So the real guard is that tool's sandbox.
This writes a Claude Code project settings file into the agents' folder:

- shell commands run in the OS sandbox and may write only inside the folder (plus
  the coord board, so the agent can still talk), and may not switch the sandbox off;
- the file tools refuse writes outside the folder;
- ~/.ssh and the bot token are unreadable; aict's own settings (modes, trust, token)
  and Claude Code's settings cannot be edited by the agent;
- bypass-permissions mode is disabled.

Keys follow code.claude.com/docs (sandboxing, permissions). The sandbox needs macOS,
Linux or WSL2; on native Windows Claude Code cannot sandbox, and with
failIfUnavailable it refuses to start instead of running unconfined.
"""
import json, os, shutil

from . import config as C


def claude_settings(cfg, coord_data_dir):
    cfgdir = os.path.dirname(os.path.abspath(C.config_path()))
    token = C.token_path()
    ssh = os.path.expanduser("~/.ssh")
    rule = lambda p: "/" + os.path.abspath(p)            # permission rules: //absolute/path
    return {
        "permissions": {
            "deny": [
                "Read(~/.ssh/**)", "Edit(~/.ssh/**)", "Write(~/.ssh/**)",
                f"Read({rule(token)})",
                f"Edit({rule(cfgdir)}/**)", f"Write({rule(cfgdir)}/**)",
                "Edit(.claude/**)", "Write(.claude/**)", "Edit(~/.claude/**)", "Write(~/.claude/**)",
            ],
            "blockWritesOutsideWorkingDirectories": True,
            "disableBypassPermissionsMode": "disable",
        },
        "sandbox": {
            "enabled": True,
            "failIfUnavailable": True,
            "allowUnsandboxedCommands": False,
            "filesystem": {
                "allowWrite": [os.path.abspath(coord_data_dir)],
                "denyWrite": [cfgdir],
                "denyRead": [ssh, token],
            },
        },
    }


def merge(base, add):
    """Deep merge: dicts recursively, lists as an ordered union, scalars from `add`."""
    out = dict(base)
    for k, v in add.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = merge(out[k], v)
        elif isinstance(v, list) and isinstance(out.get(k), list):
            out[k] = out[k] + [x for x in v if x not in out[k]]
        else:
            out[k] = v
    return out


def install(folder, settings):
    path = os.path.join(folder, ".claude", "settings.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            current = json.load(f)
        shutil.copy2(path, path + ".bak-before-aict-guard")
        settings = merge(current, settings)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(settings, f, indent=2)
    return path


def installed(folder):
    try:
        with open(os.path.join(folder, ".claude", "settings.json"), encoding="utf-8") as f:
            s = json.load(f)
        return bool(s.get("sandbox", {}).get("enabled")) and bool(s.get("permissions", {}).get("blockWritesOutsideWorkingDirectories"))
    except (OSError, ValueError):
        return False
