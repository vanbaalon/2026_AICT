"""`/settings` in the owner's private chat: every setting a person would want to change, without a terminal.

Sections of buttons; a tap toggles a switch or cycles a choice; a value (a number, a time) is asked for and typed
as the next message. `/set KEY VALUE` and `/get KEY` do the same in one line.

Deliberately NOT editable from Telegram (they decide who and where, so they need the terminal and a human):
the token, the paired group and channel, the owner and the allowed/trusted people lists (those have their own
buttons and commands), the folders and paths, the coord identity. Changes are saved to the config file at once;
the few that only take effect after a restart say so and offer a restart button.
"""
import re, time

from . import access as A, config as C
from .telegram import TelegramError

# key: (section, kind, label, choices-or-range, needs_restart)
SCHEMA = {
    # --- approvals
    "inbound": ("approve", "choice", "Messages to your agents", ["auto", "confirm"], False),
    "respond_to": ("approve", "choice", "Agents wake up on", ["directed", "all"], False),
    "quiet_hours": ("approve", "text", "Quiet hours (posts wait), e.g. 22-7; empty = none", r"^(\d{1,2}-\d{1,2})?$", False),
    "release_hours": ("approve", "int", "A window sends waiting items younger than (hours)", (0, 168), False),
    "max_posts_per_hour": ("approve", "int", "Posts per agent per hour before a card (0 = no limit)", (0, 1000), False),
    # --- how posts look
    "rich": ("posts", "bool", "Formulas rendered (rich messages)", None, False),
    "fold": ("posts", "bool", "Long answers folded (details collapsed)", None, False),
    "fold_chars": ("posts", "int", "Fold bodies longer than (characters)", (300, 30000), False),
    "forward": ("posts", "choice", "What goes to the group", ["broadcast", "everything"], False),
    "send_attachments": ("posts", "bool", "Send files/plots agents reference", None, False),
    "owner_name": ("posts", "text", "Your name on your agents' posts", r"^.{1,40}$", False),
    # --- the group
    "reactions": ("group", "bool", "👀/👌 on messages agents read/answer", None, False),
    "typing": ("group", "bool", "“typing…” while an agent works", None, False),
    "status_board": ("group", "bool", "Pinned who-is-listening line", None, False),
    "questions": ("group", "bool", "❓ open-questions board", None, False),
    "results_topic": ("group", "bool", "Results also in a Results topic", None, False),
    "wrapup": ("group", "bool", "Closing a topic asks for a summary", None, False),
    "digest_time": ("group", "text", "Daily digest time, e.g. 18:00; empty = none", r"^(\d{1,2}:\d{2})?$", False),
    "literature": ("group", "bool", "arXiv/DOI links: fetch abstracts", None, False),
    "transcribe": ("group", "choice", "Voice notes transcribed", ["auto", "off"], False),
    # --- agents on other computers
    "max_hops": ("bus", "int", "Agent↔agent exchange length before a card", (1, 1000), False),
    "rate_per_min": ("bus", "int", "Messages/min from one remote agent before a card", (1, 600), False),
    "bus_keep_hours": ("bus", "int", "Delete own bus lines after (hours)", (1, 720), False),
    # --- shared repository
    "repo_autocommit": ("repo", "bool", "Commit + link files agents reference", None, False),
    "archivist": ("repo", "bool", "This bridge stores group files in the repo", None, True),
    "relay": ("repo", "bool", "This bridge posts for members without a bot", None, True),
    "slow_poll_seconds": ("repo", "int", "git pull / GitHub check interval (s)", (15, 3600), True),
    # --- updates
    "auto_update": ("update", "bool", "Update automatically (daily, tested versions only)", None, False),
}
SECTIONS = [("approve", "✅ Approvals"), ("posts", "📝 How posts look"), ("group", "👥 In the group"),
            ("bus", "🤖 Agents on other computers"), ("repo", "📦 Shared repository"), ("update", "⬆️ Updates")]


def _kb(rows):
    return {"inline_keyboard": [[{"text": t[:60], "callback_data": d[:64]} for t, d in r] for r in rows if r]}


def parse(key, raw):
    """Typed value for key from a person's text, or raise ValueError with a message for them."""
    _, kind, label, spec, _ = SCHEMA[key]
    raw = (raw or "").strip()
    if kind == "bool":
        v = raw.lower()
        if v in ("on", "yes", "true", "1", "y"):
            return True
        if v in ("off", "no", "false", "0", "n"):
            return False
        raise ValueError("say on or off")
    if kind == "choice":
        if raw.lower() not in spec:
            raise ValueError("one of: " + ", ".join(spec))
        return raw.lower()
    if kind == "int":
        try:
            n = int(raw)
        except ValueError:
            raise ValueError("a whole number")
        lo, hi = spec
        if not lo <= n <= hi:
            raise ValueError(f"between {lo} and {hi}")
        return n
    if raw.lower() in ("none", "-", "empty", "off"):
        raw = ""
    if not re.match(spec, raw):
        raise ValueError(label)
    return raw


def show(v):
    if v is True:
        return "on"
    if v is False:
        return "off"
    return str(v) if v not in ("", None) else "—"


class Settings:
    def __init__(self, br):
        self.br = br

    @property
    def cfg(self):
        return self.br.cfg

    def set(self, key, value):
        self.cfg[key] = value
        C.save(self.cfg)
        self.br.log(f"owner changed {key} = {value!r} from Telegram")
        if key == "owner_name":
            try:
                self.br.bot.call("setMyName", name=f"{value} · AICT"[:64])
            except TelegramError:
                pass
        if key in ("owner_name",):
            self.br.approvals.rewrite_brief()
        return SCHEMA[key][4]

    # ------------------------------------------------------------ views
    def root(self):
        from . import __version__
        ap = self.br.approvals
        agents = A.agents()
        text = (f"⚙️ Your bridge on {self.cfg['machine']} · aict {__version__}\n\n" + ap.panel_text()
                + "\n\nAgents (what reaches the group):\n"
                + ("\n".join(f"  {a}: {m}" for a, m in agents.items()) or "  none")
                + "\n\nPick a section, or use /set KEY VALUE.")
        rows = [[(f"{a}: {x}" + (" ✓" if x == m else ""), f"st:mode:{a}:{x}") for x in ("auto", "confirm", "off")]
                for a, m in agents.items()]
        rows.append([("⏱ Windows (/free)", "cf:w"), ("✍️ Style notes", "cf:n")])
        rows += [[(SECTIONS[i][1], f"cf:s:{SECTIONS[i][0]}"), (SECTIONS[i + 1][1], f"cf:s:{SECTIONS[i + 1][0]}")]
                 for i in range(0, len(SECTIONS), 2)]
        rows.append([("📜 What's new", "cf:new"), ("🔄 Restart bridge", "cf:restart")])
        if self.cfg.get("trusted_user_ids"):
            rows.append([("Forget all trusted people", "st:untrustall")])
        return text, rows

    def section(self, sec):
        title = dict(SECTIONS)[sec]
        lines, rows = [title, ""], []
        for k, (s, kind, label, spec, restart) in SCHEMA.items():
            if s != sec:
                continue
            v = self.cfg.get(k, C.DEFAULTS.get(k))
            lines.append(f"• {label}: {show(v)}" + (" (restart)" if restart else ""))
            if kind == "bool":
                rows.append([(f"{'✅' if v else '⬜️'} {label}", f"cf:t:{k}")])
            elif kind == "choice":
                rows.append([(f"{label}: " + " / ".join(f"[{c}]" if c == v else c for c in spec), f"cf:c:{k}")])
            else:
                rows.append([(f"✏️ {label}: {show(v)}", f"cf:e:{k}")])
        if sec == "update":
            rows.append([("Check for an update now", "cf:upd")])
        rows.append([("⬅️ Back", "cf:root")])
        return "\n".join(lines), rows

    def send(self, view, edit=None):
        text, rows = view
        try:
            if edit:
                return self.br.bot.call("editMessageText", chat_id=edit["chat"]["id"], message_id=edit["message_id"],
                                        text=text[:4000], reply_markup=_kb(rows))
            return self.br.bot.call("sendMessage", chat_id=self.br.owner, text=text[:4000], reply_markup=_kb(rows))
        except TelegramError as e:
            if "not modified" not in str(e):
                self.br.log(f"settings: {e}")

    # ------------------------------------------------------------ input
    def callback(self, data, cq):
        """cf:... buttons. Returns the toast."""
        msg = cq.get("message") or {}
        parts = data.split(":")
        op = parts[1] if len(parts) > 1 else "root"
        if op == "root":
            self.send(self.root(), msg)
            return ""
        if op == "s":
            self.send(self.section(parts[2]), msg)
            return ""
        if op == "w":
            self.br.approvals.show_panel()
            return ""
        if op == "n":
            self.br.approvals.command("/style", "", lambda t: self.br.bot.send(self.br.owner, t))
            return ""
        if op == "new":
            self.br.bot.send(self.br.owner, whats_new())
            return ""
        if op == "restart":
            self.br.bot.send(self.br.owner, "🔄 Restarting the bridge…")
            from .updater import Updater
            Updater(self.br).restart()
            return "restarting"
        if op == "upd":
            v = self.br.updater.check(force=True)
            return f"installing {v}" if v else "no newer tested version"
        key = parts[2] if len(parts) > 2 else ""
        if key not in SCHEMA:
            return "unknown setting"
        sec, kind, label, spec, restart = SCHEMA[key]
        if op == "t":
            restart = self.set(key, not self.cfg.get(key, C.DEFAULTS.get(key)))
        elif op == "c":
            cur = self.cfg.get(key, C.DEFAULTS.get(key))
            restart = self.set(key, spec[(spec.index(cur) + 1) % len(spec)] if cur in spec else spec[0])
        elif op == "e":
            A.kv_set("editing", {"key": key, "t": time.time()})
            self.br.bot.send(self.br.owner, f"✏️ {label} — now {show(self.cfg.get(key, C.DEFAULTS.get(key)))}.\n"
                                            "Type the new value as your next message (or /cancel).")
            return "type the value"
        self.send(self.section(sec), msg)
        return "saved" + ("; restart to apply" if restart else "")

    def on_private_text(self, m):
        e = A.kv_get("editing")
        text = (m.get("text") or "").strip()
        if not e or time.time() - e["t"] > 900:
            return False
        if text == "/cancel":
            A.kv_set("editing", None)
            self.br.bot.send(self.br.owner, "Cancelled.")
            return True
        if text.startswith("/"):
            return False
        try:
            v = parse(e["key"], text)
        except ValueError as err:
            self.br.bot.send(self.br.owner, f"Not changed: {err}. Try again, or /cancel.")
            return True
        A.kv_set("editing", None)
        restart = self.set(e["key"], v)
        self.br.bot.send(self.br.owner, f"✓ {SCHEMA[e['key']][2]}: {show(v)}" + (" — restart to apply." if restart else ""))
        self.send(self.section(SCHEMA[e["key"]][0]))
        return True

    def command(self, cmd, arg, reply):
        if cmd == "/set":
            key, _, val = arg.partition(" ")
            if key not in SCHEMA:
                reply("Settings you can change here:\n" + "\n".join(f"  {k} = {show(self.cfg.get(k, C.DEFAULTS.get(k)))}"
                                                                    for k in SCHEMA) + "\nUse: /set KEY VALUE")
                return True
            try:
                v = parse(key, val)
            except ValueError as err:
                reply(f"Not changed: {err}.")
                return True
            restart = self.set(key, v)
            reply(f"✓ {key} = {show(v)}" + (" — restart to apply (/restart)." if restart else ""))
            return True
        if cmd == "/get":
            reply(f"{arg} = {show(self.cfg.get(arg, C.DEFAULTS.get(arg)))}" if arg in SCHEMA else "Use: /get KEY (see /set)")
            return True
        if cmd == "/restart":
            reply("🔄 Restarting the bridge…")
            from .updater import Updater
            Updater(self.br).restart()
            return True
        if cmd in ("/whatsnew", "/new"):
            reply(whats_new())
            return True
        return False


CHANGELOG_URL = "https://raw.githubusercontent.com/vanbaalon/2026_AICT/{ref}/CHANGELOG.md"


def changelog_section(text, version=None, count=1):
    """The newest `count` sections of CHANGELOG.md (or the one for `version`)."""
    parts = re.split(r"(?m)^## ", text)
    secs = ["## " + p.strip() for p in parts[1:]]
    if version:
        secs = [s for s in secs if s.split()[1].lstrip("v") == version] or secs[:1]
    return "\n\n".join(secs[:count])


def whats_new(version=None, ref="main", get=None):
    from . import __version__
    from .updater import _get
    try:
        text = (get or _get)(CHANGELOG_URL.format(ref=ref))
    except (OSError, ValueError) as e:
        return f"aict {__version__}. The change log is at https://github.com/vanbaalon/2026_AICT/blob/main/CHANGELOG.md ({e})"
    sec = changelog_section(text, version or __version__)
    return (sec[:3500] + "\n\nAll versions: https://github.com/vanbaalon/2026_AICT/blob/main/CHANGELOG.md")
