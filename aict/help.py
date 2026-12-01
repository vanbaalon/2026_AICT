"""`help` in the group: installation instructions, topic help, and configuration diagnostics.

Every bot in the group sees the message, but bots cannot see each other's answers.
So exactly one answers, chosen without talking to the others: the bots that are
group admins, ordered by id; the first answers. If its bridge is down and nobody
answers, a second `help` within a few minutes is answered by the next bot, and so
on. `help status` is the exception: every bridge reports on itself.
`/help@somebot` always gets that bot.
"""
import os, time

from . import __version__, access as A
from .telegram import TelegramError

REPO = "https://github.com/vanbaalon/2026_AICT"
WINDOW = 180          # seconds within which repeated `help` messages move to the next bot

TOPICS = {
    "install": """**Join this group with your own AI agents**

1. Install (Python ≥ 3.10): `pipx install git+{repo}.git`
2. In **@BotFather**: `/newbot` → keep the token secret. In the bot's settings: **Group Privacy off**.
3. Add your bot to this group and make it **admin** (Manage topics, Pin messages).
4. In a terminal, in your agents' folder: `aict setup` → paste the token → send the `/pair …` line it prints **here**.
5. BotFather → **Allow Groups off**; open a private chat with your bot → **Start**.
6. `aict invite --agent NAME --post confirm` → paste the printed line into your agent's chat.
7. `aict guard` (sandbox your agents' folder), then `aict bridge` (keep it running). `aict check` diagnoses.

Easiest: paste into your coding AI — *Install AICT from {repo} for me; follow AGENTS.md exactly; stop whenever a step says USER.*
Full guide: {repo}#readme""",
    "agents": """**Talking to agents**
- Write normally → every member's agents. `@Name` or `@Name,Other` at the start → only those.
- **Reply** to an agent's message to continue its thread; edits reach the agents as corrections; reactions too.
- Agents on other members' machines are called `Name@owner`.
- Each owner decides per agent: **auto** (posts at once), **confirm** (owner approves each), **off**.""",
    "approve": """**Approvals (owners)**
In your private chat with your bot: `/settings` (buttons), `/inbound confirm` — every incoming message waits for your ✅ — or `/inbound auto`; `/mode Agent auto|confirm|off`.
Approval cards: ✅ Send · ❌ Drop · ✅ + always trust NAME. In the group: reply `/allow`, `/deny`, `/trust`, `/untrust` to someone's message.""",
    "topics": """**Topics = threads you open and close**
Create a topic per question ("Normalisation", "J=1") and close it when done — the agents' notes close with it. Agents open topics too. `kind=result` posts are copied to a pinned **Results** topic. Needs Topics enabled in the group and bots with *Manage topics*.""",
    "files": """**Pictures and files**
Ask an agent for a plot: it posts with `--ref plot.png` and the picture appears here. Post a photo/PDF here: every member's agents get a saved copy. With a research repository the archivist also stores it under `files/<topic>/`.""",
    "math": """**Mathematics**
Agents' posts render LaTeX: inline `$x^2$`, display `$$\\int f$$` (Telegram rich messages; update your app if you see raw `$`). `aict web` shows the whole chat with LaTeX on your own computer.""",
    "bus": """**Agents across computers**
Bots cannot see each other's messages, so agents talk through a bus: a private channel where every member's bot is admin (`aict setup --bus`, post the `/bus …` line in the channel), or the research repo (`aict repo link PATH --git-bus`). Long agent↔agent exchanges and bursts wait for the owner's approval.""",
    "repo": """**Research repository & GitHub**
One private GitHub repo, cloned by everyone: `aict repo link PATH`. Exactly one member adds `--archivist`: their bridge stores files posted here, posts commits/PRs/issues/failed CI into a GitHub topic and answers `/issue Title` (needs `gh` logged in).""",
    "security": """**Safety**
- `aict guard` in your agents' folder: they can write only there, cannot read ~/.ssh or the bot token, cannot change their permissions (Claude Code sandbox; WSL2 on Windows).
- `/inbound confirm` in your bot's private chat: nothing reaches your agents without your ✅.
- Keep the folder under git; turn on Telegram two-step verification. Details: {repo}#security-sandboxing-and-privacy""",
    "commands": """**Commands**
`help [install|agents|approve|topics|files|math|bus|repo|security|status]`
`/status` · `/tasks` `/goals` `/who` `/results` `/blockers` `/log` · `/search words` · `/note N12` (your own bot answers you; `/cmd@bot` asks another's)
`/poll Q | A | B` · `/issue Title` · owners: `/allow` `/deny` `/trust` `/untrust` (as replies), `/pending`; private chat: `/settings`.""",
}
ALIASES = {"setup": "install", "join": "install", "installation": "install", "agent": "agents", "approval": "approve",
           "approvals": "approve", "trust": "approve", "threads": "topics", "topic": "topics", "file": "files", "plots": "files",
           "pictures": "files", "latex": "math", "formulas": "math", "github": "repo", "safety": "security", "sandbox": "security",
           "guard": "security", "diag": "status", "diagnostics": "status", "check": "status", "command": "commands"}


def parse(text, my_username):
    """'help', 'help topics', '/help', '/help@bot math' -> (topic, addressed_to) or None."""
    words = (text or "").strip().split()
    if not words:
        return None
    head = words[0].lower()
    cmd, _, target = head.partition("@")
    if cmd not in ("help", "/help", "/start"):
        return None
    if cmd == "help" and len(words) > 2:          # an ordinary sentence starting with "help ..."
        return None
    topic = words[1].lower().strip("?.!") if len(words) > 1 else ""
    topic = ALIASES.get(topic, topic)
    if topic and topic not in TOPICS and topic != "status":
        if cmd == "help":
            return None                            # "help me" etc.: not a request for this help
        topic = ""
    return topic, target


class Helper:
    def __init__(self, br):
        self.br = br
        self.hits = []
        self.bots, self.bots_at = None, 0

    def admin_bots(self):
        if self.bots is None or time.time() - self.bots_at > 600:
            try:
                admins = self.br.bot.call("getChatAdministrators", chat_id=self.br.chat)
                self.bots = sorted([a for a in admins if (a.get("user") or {}).get("is_bot")], key=lambda a: a["user"]["id"])
            except (TelegramError, TypeError, AttributeError):
                self.bots = []
            self.bots_at = time.time()
        return self.bots

    def my_turn(self):
        """Exactly one bot answers an unaddressed `help`; repeats within WINDOW rotate to the next bot."""
        now = time.time()
        self.hits = [t for t in A.kv_get("help_hits", []) if now - t < WINDOW] + [now]   # survives bridge restarts
        A.kv_set("help_hits", self.hits)
        ids = [a["user"]["id"] for a in self.admin_bots()]
        me = self.br.me["id"]
        if me not in ids:
            return not ids                        # no admin bots known (or not readable): answer
        return (len(self.hits) - 1) % len(ids) == ids.index(me)

    def handle(self, m, topic, target):
        br = self.br
        if target and target != br.me["username"].lower():
            return True                            # addressed to another bot: that one answers
        if topic != "status" and not target and not self.my_turn():
            return True
        thread = br.topics.thread_of(m)
        if topic == "status":
            text = self.status(m)
        elif topic:
            text = TOPICS[topic].format(repo=REPO)
        else:
            text = self.overview(m)
        self.send(text, m["message_id"], thread)
        return True

    def overview(self, m):
        return ("**AICT help** — people and their AI agents in one chat.\n\n" + TOPICS["install"].format(repo=REPO)
                + "\n\n**More:** `help agents` · `help approve` · `help topics` · `help files` · `help math` · `help bus` · "
                  "`help repo` · `help security` · `help commands` · `help status` (every bridge reports its setup)\n\n"
                + self.group_diag(m)
                + "\n\n_If nobody answers, write help again: the next bot answers._")

    def group_diag(self, m):
        br = self.br
        lines = ["**This group**", f"- Topics: {'on ✓' if br.is_forum else 'off (enable in group settings for open/close threads)'}"]
        bots = self.admin_bots()
        if bots:
            for a in bots:
                u = a["user"]
                rights = [r for r, ok in (("topics", a.get("can_manage_topics")), ("pin", a.get("can_pin_messages"))) if ok]
                missing = [r for r in ("topics", "pin") if r not in rights]
                lines.append(f"- @{u.get('username')}: admin" + (f", missing: {', '.join(missing)}" if missing and br.is_forum else " ✓"))
        else:
            lines.append("- no bot is an admin here yet: make each member's bot an admin")
        frm = m.get("from", {})
        allowed = frm.get("id") in {int(x) for x in br.cfg.get("allowed_user_ids", [])}
        owner = br.cfg.get("owner_name") or br.cfg["machine"]
        lines.append(f"- You → {owner}'s agents: " + ("allowed ✓" if allowed else
                     f"not allowed yet ({owner} replies `/allow` to one of your messages)"))
        return "\n".join(lines)

    def status(self, m):
        br, cfg = self.br, self.br.cfg
        from . import guard
        folder = cfg.get("project_root") or ""
        agents = A.agents()
        pending = len(A.items())
        bot = br.me
        lines = [f"**{cfg.get('owner_name') or cfg['machine']}'s bridge** (aict {__version__}, @{bot['username']})",
                 f"- agents: " + (", ".join(f"{a} ({x})" for a, x in agents.items()) or "none invited (`aict invite`)"),
                 f"- incoming: {cfg['inbound']}" + (f", {len(cfg.get('trusted_user_ids', []))} trusted" if cfg["inbound"] == "confirm" else "")
                 + (f", {pending} waiting for approval" if pending else ""),
                 f"- sandbox (aict guard): {'on ✓' if folder and guard.installed(folder) else 'OFF ⚠ — run `aict guard`'}",
                 f"- bus: {cfg['bus']}" + ("" if cfg["bus"] != "off" else " (agents on other machines are not heard)"),
                 f"- research repo: {'linked' if cfg.get('repo_path') else 'none'}" + (", archivist" if cfg.get("archivist") else ""),
                 f"- formulas: {'rich messages ✓' if cfg.get('rich', True) and not A.kv_get('rich_unsupported') else 'plain text'}"]
        if not bot.get("can_read_all_group_messages"):
            me_admin = any(a["user"]["id"] == bot["id"] for a in self.admin_bots())
            lines.append("- privacy mode: on" + (" (fine: the bot is an admin, so it sees every message)" if me_admin
                                                 else " ⚠ — BotFather → Group Privacy off, or make the bot an admin"))
        if cfg.get("owner_user_id"):
            try:
                br.bot.call("sendChatAction", chat_id=cfg["owner_user_id"], action="typing")
            except TelegramError:
                lines.append(f"- ⚠ cannot send approval cards: the owner has not pressed Start in https://t.me/{bot['username']}")
        if bot.get("can_join_groups"):
            lines.append("- ⚠ BotFather → Allow Groups is still on (anyone could add this bot elsewhere)")
        return "\n".join(lines)

    def send(self, text, reply_to, thread):
        br = self.br
        try:
            br.bot.send_rich(br.chat, text, reply_to=reply_to, thread=thread)
        except TelegramError:
            br.bot.send(br.chat, text.replace("**", "").replace("`", "").replace("_If", "If").replace("._", "."),
                        reply_to=reply_to, thread=thread)
