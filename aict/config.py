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
    "trusted_user_ids": [],
    "respond_to": "directed",   # directed: agents act on @Agent, @my-bot and replies to their posts; other messages are
                                #           history (stored, readable, wake nobody). all: every message wakes every agent     # with inbound=confirm: these people's messages pass without approval (/trust)
    "machine": "",              # short name of this computer, shown on outgoing posts
    "project_root": "",         # folder the agents work in (coord's COORD_ROOT)
    "coord_project": "",        # coord board name (default: derived from project_root)
    "coord_script": "",         # path to coord.py; default: the copy vendored in aict
    "coord_room": "",           # coord room the bridge reads from and posts into ("" = no room filter)
    "bridge_agent": "telegram", # coord identity the bridge posts as
    "forward": "broadcast",     # broadcast = only posts to `all`; everything = also direct messages
    "max_chars": 3500,          # plain messages: Telegram's hard limit is 4096
    "rich": True,               # send agents' posts as rich messages: LaTeX ($...$, $$...$$) rendered, up to 32k characters
    "max_chars_rich": 30000,
    "poll_seconds": 5,
    # --- agents on different machines (the bus) ---
    "bus": "off",               # off | channel | git : how agents reach agents on other machines
    "bus_channel_id": None,     # bus=channel: private channel where every team bot is admin (`aict setup --bus`)
    "bus_keep_hours": 24,       # each bridge deletes its own bus lines after this long (needs 'Delete messages')
    "max_hops": 10,             # an agent<->agent exchange longer than this waits for the owner's approval
    "rate_per_min": 6,          # more messages per minute from one remote agent also wait for approval
    # --- files, research repository, GitHub ---
    "files_dir": "",            # where files posted in the group are saved for the agents (default <project_root>/aict-files)
    "send_attachments": True,   # an agent post with --ref plot.png sends the picture/file to the group
    "repo_path": "",            # local clone of the team's private research repository (shared files, git bus)
    "archivist": False,         # exactly ONE machine per team: stores group files in the repo, runs GitHub notices
    "github_repo": "",          # owner/name for GitHub notices and /issue (default: from the repo's origin)
    "slow_poll_seconds": 60,    # git pull / GitHub polling interval
    "results_topic": True,
    "relay": False,             # exactly ONE bridge with a bot: posts the agents of members WITHOUT a bot (`aict guest`)
                                # into the group and writes the people's messages to the git bus for them
    "guest": False,             # this computer has no bot: its agents take part through the git bus (`aict guest`)
    "repo_autocommit": True,    # a post with --ref to a file inside the research repo commits + pushes it, with a link
    "fold": True,               # long answers: short part shown, details (after ---details---) in a collapsed quote
    "release_hours": 3,         # opening an approval window sends waiting items only if younger than this
    "auto_update": True,        # once a day: install the newest aict whose CI passed, then restart
    "fold_chars": 1500,         # without the marker, bodies longer than this fold after their first paragraph
    "questions": True,          # ❓ / /q put a message on the pinned open-questions list (kept by one bridge)
    "wrapup": True,             # closing a topic (by you) asks your agents for a summary + research-log entry
    "digest_time": "18:00",     # local time of the daily digest of your agents' work ("" = none)
    "transcribe": "auto",       # voice notes: auto (whisper / mlx_whisper if installed) | off | a command with {file}
    "literature": True,         # arXiv / DOI links: fetch title + abstract for the agents, BibTeX into the repo
    "quiet_hours": "",          # e.g. "22-7": agents' posts in these hours wait for your approval
    "max_posts_per_hour": 30,   # an agent posting more than this per hour waits for approval (0 = no limit)
    "status_board": True,       # a pinned line per member: 🟢 listening · 🟡 busy · ⚪ away, edited when it changes
    "typing": True,             # "… is typing" while an agent works on a question directed to it
    "reactions": True,          # react on people's messages: 👀 when an agent has read it, 👌 when it has answered
    "read_reaction": "👀",
    "done_reaction": "👌",      # kind=result posts are also forwarded to a pinned "Results" topic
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


def token_path():
    """The bot token lives in its own file, so an agent's sandbox can hide it while config.json stays readable."""
    return os.path.join(os.path.dirname(config_path()), "token")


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
    elif not cfg.get("bot_token"):
        try:
            with open(token_path(), encoding="utf-8") as f:
                cfg["bot_token"] = f.read().strip()
        except OSError:
            pass
    elif os.path.exists(config_path()):
        save(cfg)                     # v0.1 kept the token inside config.json: move it to its own file
    if not cfg["machine"]:
        cfg["machine"] = re.sub(r"[^A-Za-z0-9_-]+", "-", socket.gethostname().split(".")[0])[:20] or "machine"
    return cfg


def save(cfg):
    path = config_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    out = {k: v for k, v in cfg.items() if k in DEFAULTS}
    token = out.pop("bot_token", "")
    if token and token != os.environ.get("AICT_BOT_TOKEN"):     # from the environment: never persisted
        tp = token_path()
        fd = os.open(tp + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(token)
        os.replace(tp + ".tmp", tp)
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
