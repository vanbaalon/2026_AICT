"""Diagnostics shared by `aict init` (step by step, with a gate) and `aict check` (all at once, with next steps).

Every check returns a Check: a level (ok / warn / fail), a one-line finding, and — when it is not ok — the exact
thing to do next, written for a person (where to tap, what to type). `gate()` turns a check into an interactive
step: show the fix, wait for Enter, check again, advance once it passes.
"""
import os, sys, time
from dataclasses import dataclass, field

from .telegram import Bot, TelegramError

OK, WARN, FAIL = "ok", "warn", "fail"
MARK = {OK: "✓", WARN: "⚠", FAIL: "✗"}


@dataclass
class Check:
    level: str
    title: str
    detail: str
    fix: list = field(default_factory=list)      # lines: what to do next

    @property
    def ok(self):
        return self.level == OK


def can_dm(bot, user_id):
    """Can the bot write to this person (have they pressed Start)? A typing indicator is the quietest probe."""
    try:
        bot.call("sendChatAction", chat_id=user_id, action="typing")
        return True
    except TelegramError:
        return False


# ------------------------------------------------------------ the checks
def token(cfg, bot_cls=Bot):
    if not cfg.get("bot_token"):
        return Check(FAIL, "Bot", "no bot token yet",
                     ["In Telegram open @BotFather → /newbot → a name → a username ending in 'bot'.",
                      "Then run `aict init` and paste the token at the hidden prompt (never anywhere else)."])
    try:
        me = bot_cls(cfg["bot_token"]).me()
        return Check(OK, "Bot", f"@{me['username']}")
    except TelegramError as e:
        return Check(FAIL, "Bot", f"the stored token does not work ({e})",
                     ["@BotFather → /mybots → your bot → API Token: copy it, then run `aict init --new-token`."])


def group(cfg, bot):
    if not cfg.get("chat_id"):
        return Check(FAIL, "Group", "not paired with a group", ["Run `aict init` (step 2 gives a one-tap link)."])
    try:
        ch = bot.call("getChat", chat_id=cfg["chat_id"])
    except TelegramError as e:
        return Check(FAIL, "Group", f"the bot cannot see the paired group ({e})",
                     ["Was the bot removed from the group? Run `aict init --repair` to add it again."])
    return Check(OK, "Group", f"{ch.get('title') or 'paired'} ({ch.get('type')})")


def admin(cfg, bot, me):
    """The bot must be a group admin: it then sees every message, and may pin, delete and manage topics."""
    if not cfg.get("chat_id"):
        return Check(FAIL, "Admin rights", "no group yet", [])
    try:
        m = bot.call("getChatMember", chat_id=cfg["chat_id"], user_id=me["id"])
        forum = bool(bot.call("getChat", chat_id=cfg["chat_id"]).get("is_forum"))
    except TelegramError as e:
        return Check(FAIL, "Admin rights", f"could not read the bot's role ({e})", [])
    u = me["username"]
    how = [f"In Telegram: open the group → tap its name → Administrators → Add Admin → @{u}"
           f" (or tap @{u} if it is listed), then switch on:"]
    if m.get("status") not in ("administrator", "creator"):
        if me.get("can_read_all_group_messages"):
            return Check(WARN, "Admin rights", "the bot is a member, not an admin (it reads everything, but cannot pin or "
                                               "manage topics)", how + ["   Pin Messages, Delete Messages, Manage Topics."])
        return Check(FAIL, "Admin rights", "the bot is not an admin, so it does not see ordinary messages",
                     how + ["   Pin Messages, Delete Messages, Manage Topics."])
    need = [("can_pin_messages", "Pin Messages"), ("can_delete_messages", "Delete Messages")]
    if forum:
        need.append(("can_manage_topics", "Manage Topics"))
    missing = [label for k, label in need if k in m and not m.get(k)]
    if missing:
        return Check(WARN, "Admin rights", "admin, but without: " + ", ".join(missing), how + ["   " + ", ".join(missing) + "."])
    return Check(OK, "Admin rights", "admin; sees every message")


def topics(cfg, bot):
    if not cfg.get("chat_id"):
        return Check(WARN, "Topics", "no group yet", [])
    try:
        forum = bool(bot.call("getChat", chat_id=cfg["chat_id"]).get("is_forum"))
    except TelegramError as e:
        return Check(WARN, "Topics", f"unknown ({e})", [])
    if forum:
        return Check(OK, "Topics", "on (each topic is a section of your agents' board)")
    return Check(WARN, "Topics", "off — optional; threads then stay as reply chains",
                 ["Optional. Group → tap its name → Edit (pencil) → Topics → on. Only the group's owner can do this."])


def dm(cfg, bot, me):
    if not cfg.get("owner_user_id"):
        return Check(FAIL, "Private chat", "no owner yet (pair the group first)", [])
    if can_dm(bot, cfg["owner_user_id"]):
        return Check(OK, "Private chat", "the bot can message you (approvals arrive there)")
    return Check(FAIL, "Private chat", "the bot cannot message you yet; approvals would wait",
                 [f"Open https://t.me/{me['username']}?start=approvals and press START (in the private chat, not the group)."])


def join_groups(me):
    if me.get("can_join_groups"):
        return Check(WARN, "Other groups", "anyone can add your bot to other groups (it leaves them, but better to forbid)",
                     ["@BotFather → /setjoingroups → choose your bot → Disable."])
    return Check(OK, "Other groups", "nobody can add the bot elsewhere")


def coord(cfg):
    from . import bridge
    try:
        args = ["post", "--dry-run", "--subject", "aict check", "--summary", "Bridge permission test.", "--body", "x"]
        p = bridge.run_coord(cfg, args + (["--room", cfg["coord_room"]] if cfg.get("coord_room") else []), check=False)
    except RuntimeError as e:
        return Check(FAIL, "Agents' board", str(e), ["Run `aict init` again (step 4: the agents' folder)."])
    if p.returncode == 0:
        return Check(OK, "Agents' board", bridge.coord_db_path(cfg))
    return Check(FAIL, "Agents' board", f"the board refuses the bridge: {(p.stderr or p.stdout).strip()[:200]}",
                 ["Run `aict init` again."])


def agents(cfg):
    from . import access as A
    ag = A.agents()
    if not ag:
        return Check(FAIL, "Agents", "none invited", ["Run `aict init` (step 5) or `aict invite`."])
    return Check(OK, "Agents", ", ".join(f"{n} ({m})" for n, m in sorted(ag.items())))


def sandbox(cfg):
    from . import guard
    folder = cfg.get("project_root") or os.getcwd()
    if guard.installed(folder):
        return Check(OK, "Sandbox", f"{folder} is sandboxed for Claude Code agents")
    return Check(WARN, "Sandbox", f"agents in {folder} are not sandboxed",
                 [f"Run `aict guard` (recommended before collaborators can reach your agents), then restart the agents."])


def service(cfg):
    from . import service as S
    if not S.installed():
        return Check(WARN, "Background bridge", "not installed; the bridge runs only while `aict bridge` is open",
                     ["Run `aict service install` (starts now and at every login)."])
    if S.running():
        return Check(OK, "Background bridge", "running")
    return Check(FAIL, "Background bridge", "installed but not running",
                 [f"Look at the log: {S.paths()['log']}", "Then: aict service start"])


def update(cfg):
    from . import __version__
    if cfg.get("auto_update", True):
        return Check(OK, "Updates", f"aict {__version__}; updates itself daily")
    return Check(WARN, "Updates", f"aict {__version__}; automatic updates are off",
                 ["`aict config set auto_update true`, or update by hand: aict update"])


def all_checks(cfg, bot_cls=Bot):
    """Everything, in setup order. Telegram checks are skipped when the token itself fails."""
    out = [token(cfg, bot_cls)]
    if out[0].ok:
        bot = bot_cls(cfg["bot_token"])
        try:
            me = bot.me()
        except TelegramError:
            me = {"username": "?", "id": 0}
        out += [group(cfg, bot)]
        if out[-1].ok:
            out += [admin(cfg, bot, me), topics(cfg, bot), dm(cfg, bot, me)]
        out += [join_groups(me)]
    out += [coord(cfg), agents(cfg), sandbox(cfg), service(cfg), update(cfg)]
    return out


def report(checks, file=None):
    """Print each finding; then a numbered list of what to do next. Returns True when nothing failed."""
    file = file or sys.stdout
    for c in checks:
        print(f"{MARK[c.level]} {c.title}: {c.detail}", file=file)
    todo = [c for c in checks if not c.ok and c.fix]
    if todo:
        print("\nWhat to do next:", file=file)
        for i, c in enumerate(sorted(todo, key=lambda c: c.level != FAIL), 1):
            print(f" {i}. {c.title} — " + "\n    ".join(c.fix), file=file)
    else:
        print("\nAll set.", file=file)
    return not any(c.level == FAIL for c in checks)


# ------------------------------------------------------------ the interactive step
class Stop(SystemExit):
    pass


def gate(step, check, optional=None, ask=None, sleep=time.sleep, settle=0):
    """Run `check()`; while it does not pass, show what to do and wait for the person: Enter = check again,
    s = skip (only for optional steps or warnings), q = stop (progress is saved; `aict init` resumes).
    Returns the final Check."""
    ask = ask or (lambda prompt: input(prompt))            # looked up at call time (tests replace builtins.input)
    while True:
        if settle:
            sleep(settle)
        c = check()
        if c.ok:
            print(f"   ✓ {c.detail}")
            return c
        skippable = optional if optional is not None else c.level == WARN
        print(f"   {MARK[c.level]} {c.detail}")
        for line in c.fix:
            print(f"     → {line}")
        a = ask(f"   Press Enter when done to check again{', s to skip' if skippable else ''}, q to stop: ").strip().lower()
        if a == "q":
            raise Stop("Stopped. Your progress is saved: run `aict init` again to continue from this step.")
        if a == "s" and skippable:
            print("     skipped (`aict check` will remind you)")
            return c
