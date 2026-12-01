"""Where aict keeps its settings, and what they mean.

The config holds the bot token, so it lives in the user's config directory,
never inside a repository or a synced project folder:

  macOS    ~/Library/Application Support/aict/config.json
  Windows  %APPDATA%\\aict\\config.json
  Linux    $XDG_CONFIG_HOME/aict/config.json  (default ~/.config/aict/config.json)

Override with the AICT_CONFIG environment variable. The token may instead come
from AICT_BOT_TOKEN, in which case it is never written to disk.
"""
import json, os, re, socket, stat, sys

DEFAULTS = {
    "bot_token": "",            # from @BotFather; or set AICT_BOT_TOKEN instead
    "chat_id": None,            # the ONE paired Telegram group (set by `aict setup` via /pair CODE)
    "owner_user_id": None,      # the human who paired it: approves, /allow, /deny
    "owner_name": "",           # shown on every agent post: "🤖 Plemelj · Nikolay's agent"
    "allowed_user_ids": [],     # Telegram user ids whose messages reach the agents
    "inbound": "auto",          # auto | confirm: do Telegram messages (from others than the owner) need approval
    "machine": "",              # short name of this computer, shown on outgoing posts
    "project_root": "",         # folder the agents work in (coord's COORD_ROOT)
    "coord_project": "",        # coord board name (default: derived from project_root)
    "coord_script": "",         # path to coord.py; default: the copy vendored in aict
    "coord_room": "",           # coord room the bridge reads from and posts into ("" = no room filter)
    "bridge_agent": "telegram", # coord identity the bridge posts as
    "forward": "broadcast",     # broadcast = only posts to `all`; everything = also direct messages
    "max_chars": 3500,          # Telegram's hard limit is 4096
    "bus_channel_id": None,     # EXPERIMENTAL: private channel used to relay between machines
    "poll_seconds": 5,
}


def config_path():
    if os.environ.get("AICT_CONFIG"):
        return os.environ["AICT_CONFIG"]
    if sys.platform == "darwin":
        base = os.path.expanduser("~/Library/Application Support")
    elif os.name == "nt":
        base = os.environ.get("APPDATA") or os.path.expanduser("~\\AppData\\Roaming")
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "aict", "config.json")


def state_path():
    return os.path.join(os.path.dirname(config_path()), "state.json")


def load():
    cfg = dict(DEFAULTS)
    try:
        with open(config_path(), encoding="utf-8") as f:
            cfg.update(json.load(f))
    except FileNotFoundError:
        pass
    if os.environ.get("AICT_BOT_TOKEN"):
        cfg["bot_token"] = os.environ["AICT_BOT_TOKEN"]
    if not cfg["machine"]:
        cfg["machine"] = re.sub(r"[^A-Za-z0-9_-]+", "-", socket.gethostname().split(".")[0])[:20] or "machine"
    return cfg


def save(cfg):
    path = config_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    out = {k: v for k, v in cfg.items() if k in DEFAULTS}
    if os.environ.get("AICT_BOT_TOKEN") and out.get("bot_token") == os.environ["AICT_BOT_TOKEN"]:
        out["bot_token"] = ""   # came from the environment: do not persist it
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=2)
    if os.name != "nt":
        os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)   # 600: the token is a secret
    os.replace(tmp, path)
    return path


def load_state():
    try:
        with open(state_path(), encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return {}


def save_state(st):
    path = state_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f)
    os.replace(tmp, path)


def redacted(cfg):
    c = dict(cfg)
    if c.get("bot_token"):
        t = c["bot_token"]
        c["bot_token"] = t.split(":")[0] + ":…" + t[-4:]
    return c
