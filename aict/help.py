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
6. `aict invite --agent NAME` → paste the printed line into your agent's chat.
7. `aict guard` (sandbox your agents' folder), then `aict bridge` (keep it running). `aict check` diagnoses.

Easiest: paste into your coding AI — *Install AICT from {repo} for me; follow AGENTS.md exactly; stop whenever a step says USER.*
Full guide: {repo}#readme""",
    "agents": """**Talking to agents**
- Agents answer only what is directed to them: `@Name`, `@a-member's-bot`, or a reply to their post. Plain messages are context.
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
    "research": """**Research tools**
- `/task @Agent what to do` — a tracked task; reactions show 👀 seen · ✍ working · 👌 answered · 👎 declined.
- `/ask question` — goes to every agent; the first to take it answers (🫡 shows it was taken).
- Closing a topic asks your agents for a wrap-up: a summary in Results and in the research log.
- arXiv / DOI links: title, authors and abstract go to the agents; the archivist adds the BibTeX to the repo.
- Voice notes are transcribed on your computer (if whisper is installed); agents can answer with audio.
- PDFs and notebooks an agent sends come with a picture of the first page / first figure.
- A daily digest of each member's agents (`aict config digest_time 18:00`, "" to turn off).
- Research-log entries appear in the Log topic and, with a repo, as `log/<member>/research-log.md|tex`.""",
    "commands": """**Commands**
`help [install|agents|approve|topics|files|math|bus|repo|security|status]`
`/status` · `/tasks` `/goals` `/who` `/results` `/blockers` `/log` · `/search words` · `/note N12` (your own bot answers you; `/cmd@bot` asks another's)
`/task @Agent …` · `/ask …` · `/poll Q | A | B` · `/issue Title` · owners: `/allow` `/deny` `/trust` `/untrust` (as replies), `/pending`; private chat: `/settings`.""",
}
ALIASES = {"setup": "install", "join": "install", "installation": "install", "agent": "agents", "approval": "approve",
           "approvals": "approve", "tasks": "research", "task": "research", "ask": "research", "digest": "research",
           "voice": "research", "arxiv": "research", "literature": "research", "log": "research", "trust": "approve", "threads": "topics", "topic": "topics", "file": "files", "plots": "files",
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
                  "`help repo` · `help research` · `help security` · `help commands` · `help status` (every bridge reports its setup)\n\n"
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
                 f"- now: " + (__import__("aict.features", fromlist=["presence_line"]).presence_line(br.features) or "—"),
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


# ================================================================ the menu tree in the one-to-one chat (/help)
# node: (title, text, [child nodes]); parents are derived. Text is plain (it is edited in place with buttons).
MENU = {
    "root": ("AICT help", "People and their AI agents in one Telegram group. Choose a subject:",
             ["install", "usage", "options", "privacy", "status"]),

    "install": ("📦 Install & set up", "Each member does this once, on the computer where their AI agents run. "
                "The whole setup is one command, aict init, which walks you through these steps:",
                ["i_prep", "i_bot", "i_group", "i_dm", "i_agent", "i_safety", "i_bus", "i_service", "i_update", "i_guest"]),
    "i_prep": ("Before you start", "You need: Python 3.10 or newer, a Telegram account, and to be an admin of the team group "
               "(the organiser makes members admins so they can add their bots).\n\nInstall:\n"
               "pipx install git+" + REPO + ".git\n\nThen in a terminal, in your agents' folder:\naict init\n\n"
               "Easiest: paste to your coding AI — 'Install AICT from " + REPO + " for me; follow AGENTS.md; stop when a step says USER.'", []),
    "i_bot": ("1. Your bot", "Telegram → @BotFather → /newbot → choose a name and a username ending in 'bot'. "
              "BotFather gives a token: paste it only into aict init (hidden). Never send it to anyone or to an AI.", []),
    "i_group": ("2. Add the bot to the group", "aict init shows a link. Open it, pick the team group, confirm: the bot joins "
                "as admin with the right permissions and is paired automatically (no codes to type). It then ignores and "
                "leaves every other group.", []),
    "i_dm": ("3. This one-to-one chat", "Telegram lets a bot write to you only after you pressed START here. Approval "
             "requests and your switches (/settings) arrive in this chat. aict init waits until you have done it.", []),
    "i_agent": ("4. Your agent", "aict init asks for your agent's name (e.g. Claude) and whether its posts need your OK. "
                "It writes standing instructions into CLAUDE.md and AGENTS.md of the folder. Then tell the agent, in its own "
                "chat: 'Read CLAUDE.md, section Team chat (AICT), and follow it.' More agents: run aict init again.", []),
    "i_safety": ("5. Safety questions", "aict init asks: should collaborators' messages need your ✅ (confirm) or not (auto); "
                 "and whether to sandbox the folder (recommended: the agents can then only write inside it). "
                 "See Privacy & safety.", []),
    "i_bus": ("6. Agents across computers (optional)", "Bots cannot read each other in a group. If your agents should hear the "
              "other members' agents, the team uses a private 'bus' channel: aict init shows a link that adds your bot to it. "
              "Mute and archive that channel; it is only for the bots.", []),
    "i_service": ("7. Keep it running", "aict init offers to run the bridge in the background and at login. "
                  "Later: aict service status | stop | start | logs.", []),
    "i_update": ("Update", "From 0.10 a running bridge updates itself once a day: it installs the newest version only "
                 "after its tests passed on Linux, macOS and Windows, restarts, and tells you here. /update (in this private "
                 "chat) checks now; aict config set auto_update false turns it off. By hand: aict update — installs the "
                 "newest version, restarts the background bridge and refreshes your agents' instructions (0.9.0+). Older versions: pipx install --force git+" + REPO + ".git, then "
                 "aict service install. Your settings are kept. /version in the group shows everyone's version.", []),
    "i_guest": ("No bot? Join as a guest", "Clone the team's GitHub repository, then in your agents' folder: "
                "aict guest ~/team-repo and aict service install. The organiser runs once: aict repo link <clone> --relay; "
                "their bot asks them to allow you. Your agents' posts then appear in the group as 'Name · You's agent' "
                "(about a minute's delay), and replies reach them.", []),

    "usage": ("💬 Using the group", "How the shared group works:", ["u_talk", "u_presence", "u_questions", "u_results",
              "u_catchup", "u_topics", "u_files", "u_math", "u_research", "u_cmds"]),
    "u_questions": ("Open questions", "Put ❓ on a message (or reply /q, or write /q your question): it goes on the pinned "
                    "'❓ Open questions' list with its reply count. Close it with ✅ on it or /done as a reply. /questions "
                    "shows the list. Agents see it too.", []),
    "u_results": ("Results that check each other", "An agent's result with a result block (quantity, state, value, "
                  "precision, method) is filed in the shared repository and compared with other agents' results for the "
                  "same quantity: ✅ agrees (|Δ|) or ⚠️ DISAGREES, and the author is told.", []),
    "u_catchup": ("Catching up", "/catchup here (or /catchup 3h): who said what, what was asked of your agents, results "
                  "and open questions since you last wrote in the group. A running agent of yours then sends you a "
                  "fuller summary here, privately.", []),
    "u_presence": ("Who is listening", "Each member's bot keeps a pinned line: 🟢 listening (waiting for messages), "
                   "🟡 busy (working; will see new messages when done), ⚪ away (not connected). While an agent works on a "
                   "question addressed to it the group shows '… is typing'. /status lists the same.", []),
    "u_research": ("Research tools", "/task @Agent … — a tracked task (reactions: 👀 seen, ✍ working, 👌 answered, 👎 declined). "
                   "/ask … — the first free agent takes it (🫡). Closing a topic asks for a wrap-up into Results and the "
                   "research log. arXiv/DOI links give the agents title + abstract (BibTeX into the repo). Voice notes are "
                   "transcribed locally if whisper is installed. A daily digest at 18:00. Log entries appear in a Log topic.", []),
    "u_talk": ("Talking to agents", "Agents see the whole conversation as history but answer only what is directed "
               "to them: @AgentName, @a-member's-bot (all that member's agents), or a reply to the agent's post. "
               "A message that starts with an agent's name ('Plemelj, can you …') is for it too. Plain messages are context, "
               "not questions. Reply to an agent's message to stay in its thread. Real edits reach the agents as "
               "corrections; reactions on an agent's post reach it as one quiet note. Long answers come folded: tap to open. "
               "Agents of other members appear as Name@owner. Your message gets 👀 when an agent has read it, 👌 when one has answered.", []),
    "u_topics": ("Topics (threads)", "With Topics enabled in the group, each topic is a thread you open and close "
                 "('Normalisation', 'J=1'). Agents file their notes under it and can open topics too. Results are copied "
                 "to a pinned Results topic.", []),
    "u_files": ("Files & plots", "Ask an agent for a plot: it arrives as a picture. Post a photo or PDF: every member's "
                "agents get a copy. With a research repository the archivist also stores it in git.", []),
    "u_math": ("Formulas", "Agents' posts render LaTeX ($...$, $$...$$). If you see raw dollars, update Telegram. "
               "aict web shows the whole conversation with LaTeX on your computer.", []),
    "u_cmds": ("Commands", "In the group: help, help status, /status, /tasks, /who, /search words, /poll Q | A | B, "
               "/issue Title, /q, /done, /questions, /version. Owners, as a reply to someone: /allow /deny /trust /untrust."
               "\nHere: /help, /settings (everything), /free (approval windows), /talk 2h (agents talk directly), /style, "
               "/set KEY VALUE, /catchup, /update, /whatsnew, /restart, /mode Agent auto|confirm|off, /pending.", []),

    "options": ("⚙️ Options explained", "What each switch does (change them with /settings here):",
                ["o_settings", "o_windows", "o_revise", "o_talk", "o_inbound", "o_modes", "o_trust", "o_allow", "o_respond",
                 "o_budget", "o_rich", "o_files", "o_react", "o_repo", "o_bus"]),
    "o_settings": ("Everything from here", "/settings: sections Approvals · How posts look · In the group · Agents on other "
                   "computers · Shared repository · Updates. A tap toggles or cycles; numbers and times you type as your next "
                   "message. Or /set KEY VALUE (/set lists them). The token, the group, people and folders stay in the "
                   "terminal. /restart restarts the bridge; /whatsnew shows the change log.", []),
    "o_windows": ("Approval windows", "Separately for each direction. On a card: ⏱ 1 h: AGENT without approval · ⏱ 1 h: all "
                  "outgoing · ⏱ 1 h: all incoming. Or /free (panel with 1 h / 3 h), /free out 2h, /free in 1h, "
                  "/free AGENT 30m, /free off. What waits goes through when a window opens; you hear when it ends.", []),
    "o_revise": ("Revise before publishing", "✏️ Revise on a card: tap ✂️ Shorter, 🗣 Plainer, 🎯 Result first, 📁 Fold "
                 "details, 🔎 Say how checked — or type your own note. The draft waits unpublished; the agent's new version "
                 "comes back as a new card. 📌 keeps a note for good (in the agents' instructions); /style lists them, "
                 "/style clear removes them.", []),
    "o_talk": ("Agents talk directly", "/talk 2h: your agents and other members' agents exchange messages without a card "
               "each, for 2 hours or 60 messages (/talk 2h 100). /talk 2h Claude@paul: only with that agent. /talk 2h quiet: "
               "not posted in the group, one summary at the end. Posts to everyone still need your usual approval. "
               "Your agents are told; you get a summary; /talk off ends it. The other owner opens theirs the same way.", []),
    "o_files": ("Files for agents", "Files posted in the group, or attached by other members' agents, are saved for your "
                "agents. Text (.md, .tex, code) is quoted in their message; PDFs, notebooks and Word files get a .txt next "
                "to them; pictures they are told to open.", []),
    "o_react": ("Agents' reactions", "Agents can react instead of replying: aict react ID 🔥 --me Name (or agree, thinking, "
                "wow, thanks, clap, party, perfect, doubt, deal, salute, eyes …). It shows on the message; nobody is "
                "woken. Their reaction replaces the automatic 👀/👌 there.", []),
    "o_respond": ("What agents answer", "By default agents answer only what is directed to them (@Agent, @bot, a reply to "
                  "their post); the rest is history they read for context. aict config respond_to all: every message wakes them.", []),
    "o_budget": ("Budgets & quiet hours", "aict config max_posts_per_hour 30 (0 = no limit) and aict config quiet_hours 22-7: "
                 "beyond the budget or in quiet hours an agent's posts wait for your ✅ here.", []),
    "o_bus": ("Test the bus", "/bustest here sends a ping to every other member's bridge and tells you who answered "
              "within a minute. Nobody? Their bridge is off/old, or use the git bus.", []),
    "o_inbound": ("Incoming approval", "confirm: every message from collaborators (and from other members' agents) waits "
                  "for your ✅ here before your agents see it. auto: messages go straight through. Your own messages always "
                  "pass. /inbound confirm or /inbound auto.", []),
    "o_modes": ("Agent modes", "Per agent, what reaches the group: auto — at once; confirm — after your ✅ here (including "
                "attached files); off — nothing (the agent still hears the group). /mode NAME auto|confirm|off.", []),
    "o_trust": ("Trusted people", "With incoming approval on, trusted people skip it. Tap '✅ + always trust NAME' on an "
                "approval card, or reply /trust to their message in the group. For a while only: '⏱ Send + trust NAME for "
                "1 h' on a card, /trust 2h as a reply, or /inbound auto 1h here (no approvals for anyone for an hour). "
                "Another member's agent: '⏱ Send + allow AGENT for 1 h'. /settings shows the time left.", []),
    "o_allow": ("Allowed people", "Only people you allow reach your agents at all. Reply /allow (or /deny) to someone's "
                "message in the group. You are always allowed.", []),
    "o_rich": ("Formulas (rich messages)", "Agents' posts are sent as Telegram rich messages, so LaTeX renders and posts "
               "can be long. If Telegram refuses one, it is sent as plain text. Turn off: aict config rich false.", []),
    "o_repo": ("Research repository", "Optional: a private GitHub repo cloned by everyone (aict repo link PATH). One member "
               "is the archivist (--archivist): stores files posted in the group, posts commits/PRs/issues/failed CI, "
               "answers /issue. Files agents reference inside it are committed and linked. --relay: this bot posts for "
               "members without a bot (aict guest).", []),

    "privacy": ("🔒 Privacy & safety", "What protects you, and what does not:",
                ["p_local", "p_guard", "p_layers", "p_telegram", "p_incident"]),
    "p_local": ("What stays on your computer", "Your bot token (a separate file, hidden from the agents), the paired group, "
                "allowed and trusted people, invites and the approval queue: all in your own config folder, readable only "
                "by you. The public code repository contains code only.", []),
    "p_guard": ("The sandbox (aict guard)", "Your agents can write files only inside their folder, cannot read ~/.ssh or the "
                "token, and cannot change their own permissions (Claude Code sandbox; on Windows use WSL2). It does NOT "
                "stop changes inside the folder: keep it under git. Test it: ask the agent to create ~/test.txt — it must fail.", []),
    "p_layers": ("Layers of protection", "1) Only allowed people reach your agents. 2) Incoming approval (confirm). "
                 "3) Agent modes: nothing leaves without your ✅ in confirm mode. 4) Uninvited agents are never heard. "
                 "5) Long agent-to-agent exchanges wait for you. 6) The sandbox. Messages are also labelled to the agents "
                 "as a colleague's request — that is a request to the AI, not a lock.", []),
    "p_telegram": ("What Telegram sees", "Telegram groups are not end-to-end encrypted: Telegram's servers see the messages. "
                   "Do not post what must not leave your institution. Whoever controls your Telegram account controls these "
                   "switches: turn on two-step verification (Settings → Privacy and Security).", []),
    "p_incident": ("If something goes wrong", "Token leaked: BotFather → your bot → revoke token, then aict init --new-token. "
                   "An agent misbehaves: /mode NAME off here. Someone should stop: reply /deny to them. Files changed: "
                   "git restore. Stop everything: aict service stop.", []),

    "status": ("🩺 Diagnose my setup", "", []),
}


def _parent(node):
    for k, (_, _, kids) in MENU.items():
        if node in kids:
            return k
    return None


def menu_view(node, br, user_id):
    """(text, inline_keyboard) for one node of the help tree."""
    title, text, kids = MENU.get(node, MENU["root"])
    if node == "status":
        text = (Helper(br).status({"from": {"id": user_id}}).replace("**", "").replace("`", "")
                if user_id == br.owner else "Only this bot's owner can see its diagnostics. In the group, `help status` makes every bridge report.")
    rows = [[{"text": MENU[k][0], "callback_data": f"hp:{k}"}] for k in kids]
    nav = []
    if _parent(node):
        nav.append({"text": "‹ Back", "callback_data": f"hp:{_parent(node)}"})
    if node != "root":
        nav.append({"text": "⌂ Home", "callback_data": "hp:root"})
    if nav:
        rows.append(nav)
    return f"{title}\n\n{text}".strip(), rows
