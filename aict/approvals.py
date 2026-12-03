"""The owner's side of approvals, in the private chat with the bot.

1. Cards that look like the post. An approval card is rendered the way the post will appear in the group
   (formulas, bold, the folded details), so you judge what people will read, not raw source.
2. Time windows, separately per direction. `⏱ 1 h` buttons on every card, and one panel (`/free`):
     outgoing   your agents' posts go out without a card      grant  out:<Agent> or out:*
     incoming   people's and agents' messages reach your agents   grant  inbound:open (one person: user:<id>)
   When a window ends you get one line saying approvals are back on, with how much went through meanwhile.
3. Revisions before publishing. `✏️ Revise` on an outgoing card: tap a quick note (shorter, plainer, ...) or type
   your own. The draft is withdrawn and the agent gets the note; its revised post comes back to you as a new card
   (round 2, 3, ...). A note can be kept as a standing STYLE NOTE: it is written into the agents' instructions
   (CLAUDE.md / AGENTS.md), so later posts follow it without asking.
4. Direct agent chat (`/talk 2h`). For a while your agents and other members' agents exchange messages without a
   card each, so a joint task can move on its own:
     - only messages BETWEEN AGENTS are freed (addressed to Name@owner, or coming from one to your agents);
       posts to the whole group still follow your outgoing setting;
     - a budget (default 60 messages) ends the window early if they get carried away; one tap adds more;
     - optionally `quiet`: the exchange travels between the bridges only, and the group gets one summary at the end;
     - your agents are told the window is open (and when it closes), the group sees one line, other owners can
       open theirs with the same command;
     - at the end you get a summary: who talked to whom, how many messages, the last subjects.
"""
import html, time

from . import access as A
from .telegram import TelegramError

QUICK = {"short": "Shorter: lead with the answer in 2-3 sentences; move the rest under ---details---.",
         "plain": "Plainer: fewer symbols and jargon, say in words what each formula means.",
         "first": "Put the key result (number or statement) in the first line, then why.",
         "fold": "Keep the derivation, tables and settings under ---details---; the visible part should fit a phone screen.",
         "check": "Say what this was checked against and how well it agrees, and what is still open."}
QUICK_LABEL = {"short": "✂️ Shorter", "plain": "🗣 Plainer", "first": "🎯 Result first", "fold": "📁 Fold details",
               "check": "🔎 Say how checked"}
TALK_BUDGET = 60


def _ts(created):
    """A queue timestamp (UTC 'YYYY-MM-DD HH:MM:SS') as epoch seconds; unknown = now."""
    import calendar
    try:
        return calendar.timegm(time.strptime(created, "%Y-%m-%d %H:%M:%S"))
    except (TypeError, ValueError):
        return time.time()


def _until(t):
    return time.strftime("%H:%M", time.localtime(t))


class Approvals:
    def __init__(self, br):
        self.br = br

    @property
    def cfg(self):
        return self.br.cfg

    def _dm(self, text, buttons=None, rich=False):
        if not (self.br.bot and self.br.owner):
            self.br.log(text)
            return None
        try:
            if rich:
                return self.br.bot.call("sendRichMessage", chat_id=self.br.owner, rich_message={"markdown": text[:30000]},
                                        reply_markup={"inline_keyboard": buttons} if buttons else None)
            return self.br.bot.call("sendMessage", chat_id=self.br.owner, text=text[:4000],
                                    reply_markup={"inline_keyboard": buttons} if buttons else None)
        except TelegramError as e:
            if rich:
                return self._dm(text, buttons)
            self.br.log(f"cannot message the owner: {e}")
            return None

    # ================================================================ 2. windows
    def out_free(self, agent):
        return A.granted(f"out:{agent}") or A.granted("out:*")

    def open_window(self, key, secs, label):
        """Start a window and remember to say when it ends. Returns the end time."""
        A.grant(key, secs)
        w = A.kv_get("windows", {})
        w[key] = {"label": label, "until": time.time() + secs, "used": 0}
        A.kv_set("windows", w)
        self.br.log(f"window opened: {label} until {_until(time.time() + secs)}")
        return time.time() + secs

    def close_window(self, key):
        g = A.kv_get("grants", {})
        g.pop(key, None)
        A.kv_set("grants", g)

    def used(self, key):
        w = A.kv_get("windows", {})
        if key in w:
            w[key]["used"] = w[key].get("used", 0) + 1
            A.kv_set("windows", w)

    def release_waiting(self, direction=None, pred=lambda it: True):
        """Approve what already waits, once a window makes it free. Only RECENT items (release_hours, default 3):
        an old draft still needs its own decision; the owner is told how many stay."""
        n, old = 0, 0
        horizon = time.time() - float(self.cfg.get("release_hours", 3)) * 3600
        for it in A.items():
            if (direction is None or it["direction"] == direction) and pred(it):
                if _ts(it.get("created")) < horizon:
                    old += 1
                    continue
                if A.decide(it["id"], "approved"):
                    n += 1
                    self.mark_card(it.get("tg_msg"), "sent (window opened)")
        if old:
            self._dm(f"{old} older waiting item{'s' if old > 1 else ''} (over {self.cfg.get('release_hours', 3)} h) "
                     "still need your decision: /pending shows them.")
        return n

    def open_out(self, secs, agent=None):
        key, label = (f"out:{agent}", f"{agent}'s posts without approval") if agent else ("out:*", "outgoing without approval")
        end = self.open_window(key, secs, label)
        n = self.release_waiting("out", lambda it: agent is None or it["payload"].get("msg", {}).get("sender") == agent)
        return end, n

    def open_in(self, secs):
        end = self.open_window("inbound:open", secs, "incoming without approval")
        n = self.release_waiting(None, lambda it: it["direction"] in ("in", "bus") and not it["payload"].get("unknown")
                                 and not (it["direction"] == "bus" and it["payload"].get("guest")))
        return end, n

    def tick(self):
        """Windows that ended since last time: say so once; a direct-chat window also gets its summary."""
        w = A.kv_get("windows", {})
        live = A.grants()
        ended = [k for k in w if k not in live]
        for k in ended:
            x = w.pop(k)
            if k == "a2a":
                continue
            self._dm(f"⏱ {x['label'][0].upper()}{x['label'][1:]} has ended: approvals are back on"
                     + (f" ({x.get('used')} went through meanwhile)." if x.get("used") else "."))
        if ended:
            A.kv_set("windows", w)
        t = A.kv_get("a2a")
        if t and not t.get("ended") and (t["until"] <= time.time() or t["used"] >= t["budget"]):
            self.end_talk("budget used" if t["used"] >= t["budget"] else "time is up")

    # ================================================================ 4. direct agent chat
    def talk(self):
        t = A.kv_get("a2a")
        return t if t and not t.get("ended") and t["until"] > time.time() and t["used"] < t["budget"] else None

    def _peer_ok(self, t, ident):
        peers = t.get("peers")
        if not peers:
            return True
        name, _, owner = ident.partition("@")
        return any(p.lower() in (ident.lower(), name.lower(), owner.lower()) for p in peers)

    def a2a_out(self, msg):
        """A post of mine addressed only to other members' agents, inside an open window?"""
        t = self.talk()
        rec = [r for r in msg.get("recipients") or [] if r != self.cfg["bridge_agent"]]
        return bool(t and rec and all("@" in r for r in rec) and all(self._peer_ok(t, r) for r in rec))

    def a2a_in(self, ident, to_local):
        t = self.talk()
        return bool(t and to_local and to_local != self.cfg["bridge_agent"] and self._peer_ok(t, ident))

    def quiet(self):
        t = self.talk()
        return bool(t and t.get("quiet"))

    def count(self, direction, ident, subject):
        t = A.kv_get("a2a")
        if not t:
            return
        t["used"] += 1
        t.setdefault("log", []).append([direction, ident, (subject or "")[:90], time.time()])
        t["log"] = t["log"][-200:]
        A.kv_set("a2a", t)
        if t["used"] >= t["budget"]:
            self.end_talk("budget used")

    def start_talk(self, secs, peers=None, quiet=False, budget=TALK_BUDGET):
        t = {"until": time.time() + secs, "secs": secs, "peers": peers or None, "quiet": bool(quiet), "budget": budget,
             "used": 0, "log": [], "started": time.time()}
        A.kv_set("a2a", t)
        w = A.kv_get("windows", {})
        A.grant("a2a", secs)
        w["a2a"] = {"label": "direct agent chat", "until": t["until"]}
        A.kv_set("windows", w)
        who = ", ".join(peers) if peers else "any member's agents"
        mine = sorted(A.agents())
        # the agents: they should know, and know the rules
        if mine:
            self.br.features.post(self.cfg["bridge_agent"],
                                  f"[direct chat open until {_until(t['until'])}] For the next {A.human(secs)} you may "
                                  f"talk directly with other members' agents ({who}): address them with --to Name@owner "
                                  "and your messages go out without your owner approving each one (budget: "
                                  f"{budget} messages in total). Use it to move a shared task forward: split the work, "
                                  "ask for checks, compare numbers with ```result blocks. Keep each message "
                                  "self-contained. Posts to the whole group (--to all) still follow your owner's usual "
                                  "setting. Before the window closes, post ONE short summary --to all of what was "
                                  "agreed and what is left.",
                                  to=",".join(mine), kind="info", chat=None, tg_msg=None, thread=None, section=None,
                                  subject=f"[direct chat open until {_until(t['until'])}] talk to other agents without approvals",
                                  summary="Your owner opened a direct-chat window with other members' agents.")
        try:
            self.br.bot.send(self.br.chat, f"🤝 {self.cfg.get('owner_name') or self.cfg['machine']}'s agents may talk "
                                           f"directly with {who} until {_until(t['until'])}, without approvals"
                                           + (" — quietly: one summary here at the end." if quiet else ".")
                                           + " Other owners: /talk 2h in your private chat with your bot to do the same.")
        except (TelegramError, AttributeError):
            pass
        return t

    def end_talk(self, reason="ended"):
        t = A.kv_get("a2a")
        if not t or t.get("ended"):
            return None
        t["ended"] = time.time()
        A.kv_set("a2a", t)
        self.close_window("a2a")
        w = A.kv_get("windows", {})
        w.pop("a2a", None)
        A.kv_set("windows", w)
        log = t.get("log") or []
        pairs = {}
        for d, ident, subj, ts in log:
            pairs.setdefault(ident, [0, 0])[0 if d == "out" else 1] += 1
        lines = [f"🤝 Direct agent chat ended ({reason}): {len(log)} messages in {A.human(time.time() - t['started'])}."]
        for ident, (o, i) in sorted(pairs.items()):
            lines.append(f"  {ident}: {o} sent, {i} received")
        if log:
            lines.append("Last subjects:")
            lines += [f"  {'→' if d == 'out' else '←'} {ident}: {s}" for d, ident, s, ts in log[-6:]]
        summary = "\n".join(lines)
        buttons = [[{"text": "🤝 1 h more", "callback_data": "tk:3600"},
                    {"text": f"➕ {t['budget']} more messages", "callback_data": "tk:more"}]] if reason == "budget used" else \
            [[{"text": "🤝 Again for 1 h", "callback_data": "tk:3600"}]]
        self._dm(summary, buttons)
        mine = sorted(A.agents())
        if mine:
            self.br.features.post(self.cfg["bridge_agent"],
                                  f"[direct chat closed: {reason}] Messages to other members' agents need your owner's "
                                  "approval again (as usual). If you have not yet, post the short summary --to all.",
                                  to=",".join(mine), kind="info", chat=None, tg_msg=None, thread=None, section=None,
                                  subject=f"[direct chat closed: {reason}] approvals are back on",
                                  summary="The direct-chat window with other members' agents has closed.")
        if t.get("quiet") and log:
            try:
                self.br.bot.send(self.br.chat, summary.replace("🤝 Direct agent chat ended",
                                                               f"🤝 {self.cfg.get('owner_name') or self.cfg['machine']}'s "
                                                               "agents' direct chat ended"))
            except (TelegramError, AttributeError):
                pass
        return summary

    # ================================================================ 1. cards
    def card(self, pid, title, msg=None, text="", rows=(), owner=None):
        """An approval card in the owner's chat: the post as it will look (rich), the buttons under it."""
        if not self.br.owner:
            return None
        kb = {"inline_keyboard": [[{"text": t[:60], "callback_data": d[:64]} for t, d in r] for r in rows if r]}
        if self.cfg.get("rich", True) and not A.kv_get("rich_cards_unsupported"):
            try:
                body = self.post_html(msg, owner) if msg else self.text_html(text)
                return self.br.bot.call("sendRichMessage", chat_id=self.br.owner, reply_markup=kb,
                                        rich_message={"html": f"<p><b>{html.escape(title)}</b></p>" + body})
            except TelegramError as e:
                self.br.log(f"rich approval card refused ({e}); sending it as plain text")
                if any(w in str(e).lower() for w in ("unsupported", "not found", "unknown", "reply_markup")):
                    A.kv_set("rich_cards_unsupported", True)
        rows = [list(r) for r in rows if r]
        return self.br.bot.send(self.br.owner, f"{title}\n\n{text}"[:3900], buttons=rows[0] if rows else None,
                                more_rows=rows[1:])

    def post_html(self, msg, owner=None):
        from .bridge import post_head
        from .research import folded_html, split_details
        short, details = split_details(msg.get("body"), self.cfg.get("fold_chars", 1500))
        head, subject, summary = post_head(msg, self.cfg, owner)
        head_md = head + "\n\n" + "\n\n".join(x for x in (f"**{subject}**" if subject else "", f"*{summary}*" if summary else "") if x)
        return folded_html(head_md, short, details)

    def text_html(self, text):
        from .research import md_to_html
        return md_to_html(text or "")

    def mark_card(self, tg_msg, verdict):
        """Keep the card's content; take its buttons away and mark the decision with a reaction on the card
        (👌 sent, 👎 dropped, ✍ revision asked). Only if the reaction is refused does a label stay in place of the
        buttons (a label that answers a tap with the verdict, so it never seems broken)."""
        if not (tg_msg and self.br.owner):
            return
        v = verdict.lower()
        emoji = ("✍" if "revis" in v and "no revision" not in v else "👎" if any(w in v for w in ("drop", "ignor", "reject"))
                 else "👀" if "no revision" in v else "👌")
        try:
            self.br.bot.call("setMessageReaction", chat_id=self.br.owner, message_id=tg_msg,
                             reaction=[{"type": "emoji", "emoji": emoji}])
            markup = {"inline_keyboard": []}
        except TelegramError:
            markup = {"inline_keyboard": [[{"text": verdict[:60], "callback_data": "nop"}]]}
        try:
            self.br.bot.call("editMessageReplyMarkup", chat_id=self.br.owner, message_id=tg_msg, reply_markup=markup)
        except TelegramError:
            pass

    def rows_out(self, pid, agent):
        return [[("✅ Send", f"ap:{pid}"), ("✏️ Revise", f"rv:{pid}"), ("❌ Drop", f"rj:{pid}")],
                [(f"⏱ 1 h: {agent} without approval", f"fo:{pid}"), ("⏱ 1 h: all outgoing", f"fa:{pid}")]]

    def rows_bus(self, pid, ident):
        return [[("✅ Deliver", f"ap:{pid}"), ("❌ Drop", f"rj:{pid}")],
                [(f"⏱ 1 h: {ident}", f"b1:{pid}"), ("⏱ 1 h: all incoming", f"fi:{pid}")],
                [("🤝 1 h: agents talk directly", f"ft:{pid}")]]

    # ================================================================ 3. revisions
    def ask_revision(self, pid, card_msg):
        it = next((i for i in A.items() if i["id"] == pid), None)
        if not it or it["direction"] != "out":
            return "already decided"
        agent = it["payload"]["msg"]["sender"]
        A.kv_set("revising", {"pid": pid, "t": time.time(), "card": card_msg})
        rows = [[{"text": QUICK_LABEL[k], "callback_data": f"rq:{pid}:{k}"} for k in ("short", "plain", "first")],
                [{"text": QUICK_LABEL[k], "callback_data": f"rq:{pid}:{k}"} for k in ("fold", "check")],
                [{"text": "↩️ Never mind", "callback_data": f"rx:{pid}"}]]
        self._dm(f"✏️ What should {agent} change before #{pid} goes out? Tap one, or just type your note here "
                 "(one message; the draft waits meanwhile).", rows)
        return "tell me what to change"

    def on_private_text(self, m):
        """A plain message from the owner while a revision note is awaited. True if consumed."""
        r = A.kv_get("revising")
        text = (m.get("text") or "").strip()
        if not r or not text or text.startswith("/") or time.time() - r["t"] > 3600:
            return False
        self.revise(r["pid"], text)
        return True

    def revise(self, pid, note):
        A.kv_set("revising", None)
        it = next((i for i in A.items() if i["id"] == pid), None)
        if not it:
            self._dm(f"#{pid} was already decided; nothing sent to the agent.")
            return None
        msg = it["payload"]["msg"]
        prev = it["payload"].get("revision") or {}
        rnd = prev.get("round", 0) + 1
        A.decide(pid, "rejected")
        A.mark_done(pid)
        self.mark_card(it.get("tg_msg"), f"✏️ revision {rnd} asked")
        body = (f"Your owner asked you to REVISE your draft #{msg['id']} (\"{msg.get('subject')}\") before it is "
                f"published. It has NOT been posted.\n\nTheir note: {note}\n\n"
                f"Post the revised version as a reply to THIS message (`--reply-to <this message's id>`), with the same "
                f"kind; it replaces the draft and goes back to your owner first. Change what the note asks; keep the "
                f"content correct.")
        cid = self.br.features.post(self.cfg["bridge_agent"], body, to=msg["sender"], kind="review", chat=None,
                                    tg_msg=None, thread=None, section=None, reply_to=msg["id"],
                                    subject=f"[revise] {msg.get('subject') or ''}"[:120])
        revs = A.kv_get("revisions", {})
        revs[str(cid)] = {"orig": prev.get("orig") or msg, "note": note, "round": rnd, "t": time.time()}
        A.kv_set("revisions", dict(list(revs.items())[-200:]))
        key = f"{msg['sender']}|{note}"
        A.kv_set("last_note", key)
        self._dm(f"✏️ Sent to {msg['sender']}: “{note}”. Its new version will come here first.",
                 [[{"text": "📌 Make it a standing style note", "callback_data": "sn:keep"}]])
        return cid

    def revision_of(self, msg):
        """If this post answers a revision request: (the post rewritten to replace the draft, info), else None."""
        if not msg.get("reply_to"):
            return None
        revs = A.kv_get("revisions", {})
        r = revs.get(str(msg["reply_to"]))
        if not r or r["orig"]["sender"] != msg["sender"]:
            return None
        revs.pop(str(msg["reply_to"]))
        A.kv_set("revisions", revs)
        orig = r["orig"]
        new = dict(msg, reply_to=orig.get("reply_to"), recipients=orig.get("recipients") or msg["recipients"],
                   kind=msg.get("kind") if msg.get("kind") not in (None, "info", "review") else orig.get("kind", "info"))
        return new, r

    # ---- standing style notes: written into the agents' instructions
    def style_notes(self):
        return A.kv_get("style_notes", {})

    def keep_note(self):
        key = A.kv_get("last_note")
        if not key:
            return "nothing to keep"
        agent, _, note = key.partition("|")
        notes = self.style_notes()
        notes.setdefault(agent, [])
        if note not in notes[agent]:
            notes[agent].append(note)
        A.kv_set("style_notes", notes)
        self.rewrite_brief()
        return f"kept for {agent}"

    def clear_notes(self):
        A.kv_set("style_notes", {})
        self.rewrite_brief()

    def rewrite_brief(self):
        import os
        from . import brief
        folder = self.cfg.get("project_root")
        if folder and os.path.isdir(folder) and A.agents():
            brief.write(folder, sorted(A.agents()), self.cfg.get("owner_name") or self.cfg["machine"], self.cfg.get("repo_path"))

    # ================================================================ the panel and commands (private chat)
    def panel_text(self):
        g = A.grants()
        def state(keys):
            left = [g[k] for k in keys if k in g]
            return f"free for {A.human(max(left))}" if left else "each one needs your ✅"
        agents = sorted(A.agents())
        out_keys = ["out:*"] + [f"out:{a}" for a in agents]
        per = [f"{k[4:]} ({A.human(g[k])})" for k in out_keys[1:] if k in g]
        t = self.talk()
        modes = A.agents()
        auto = [a for a, m in modes.items() if m == "auto"]
        lines = ["Approvals now", "",
                 f"📤 Outgoing (your agents → group): {state(out_keys)}" + (f" — {', '.join(per)}" if per else "")
                 + (f"; always free: {', '.join(auto)} (mode auto)" if auto else ""),
                 f"📥 Incoming (people & agents → your agents): "
                 + ("no approvals (inbound auto)" if self.cfg.get("inbound") != "confirm" else state(["inbound:open"])),
                 "🤝 Agents ↔ agents directly: " + (
                     f"open until {_until(t['until'])}, {t['used']}/{t['budget']} messages"
                     + (f", with {', '.join(t['peers'])}" if t.get("peers") else "") + (", quiet" if t.get("quiet") else "")
                     if t else "closed"),
                 f"Standing style notes: {sum(len(v) for v in self.style_notes().values())} (/style)"]
        return "\n".join(lines)

    def panel_buttons(self):
        t = self.talk()
        rows = [[{"text": "📤 1 h", "callback_data": "fr:o:3600"}, {"text": "📤 3 h", "callback_data": "fr:o:10800"},
                 {"text": "📥 1 h", "callback_data": "fr:i:3600"}, {"text": "📥 3 h", "callback_data": "fr:i:10800"}],
                [{"text": "🤝 1 h", "callback_data": "tk:3600"}, {"text": "🤝 3 h", "callback_data": "tk:10800"},
                 {"text": "🤝 2 h quiet", "callback_data": "tk:q7200"}]]
        if A.grants() or t:
            rows.append([{"text": "⏹ End all windows", "callback_data": "fr:x:0"}])
        return rows

    def show_panel(self, where=None):
        try:
            self.br.bot.call("sendMessage", chat_id=where or self.br.owner, text=self.panel_text(),
                             reply_markup={"inline_keyboard": self.panel_buttons()})
        except TelegramError as e:
            self.br.log(f"panel: {e}")

    def end_all(self):
        for k in list(A.grants()):
            if k.startswith(("out:", "inbound:open", "user:", "agent:")):
                self.close_window(k)
        self.end_talk("ended by you")

    def command(self, cmd, arg, reply):
        """/free, /talk, /style in the owner's private chat. True if handled."""
        words = arg.split()
        if cmd == "/free":
            if not words:
                self.show_panel()
                return True
            if words[0] in ("off", "stop", "end"):
                self.end_all()
                reply("All windows closed: every message needs your ✅ again (as your modes say).")
                return True
            what = words[0]
            secs = A.parse_duration(words[1]) if len(words) > 1 else 3600
            agents = {a.lower(): a for a in A.agents()}
            if not secs:
                reply("Use: /free out 2h · /free in 1h · /free KolyaAgent 30m · /free off · /free (panel)")
                return True
            if what in ("out", "outgoing"):
                end, n = self.open_out(secs)
                reply(f"📤 Your agents' posts go out without approval until {_until(end)}." + (f" Released {n} waiting." if n else ""))
            elif what in ("in", "incoming"):
                end, n = self.open_in(secs)
                reply(f"📥 Messages reach your agents without approval until {_until(end)}." + (f" Released {n} waiting." if n else ""))
            elif what.lower() in agents:
                end, n = self.open_out(secs, agents[what.lower()])
                reply(f"📤 {agents[what.lower()]}'s posts go out without approval until {_until(end)}." + (f" Released {n} waiting." if n else ""))
            else:
                reply("Use: /free out 2h · /free in 1h · /free <YourAgent> 30m · /free off")
            return True
        if cmd == "/talk":
            if words and words[0] in ("off", "stop", "end"):
                reply(self.end_talk("ended by you") or "No direct chat was open.")
                return True
            secs, peers, quiet, budget = 3600, [], False, TALK_BUDGET
            for w in words:
                if w == "quiet":
                    quiet = True
                elif w.isdigit():
                    budget = max(1, int(w))
                elif A.parse_duration(w) and any(c.isalpha() for c in w):
                    secs = A.parse_duration(w)
                else:
                    peers.append(w.lstrip("@"))
            t = self.start_talk(secs, peers, quiet, budget)
            n = self.release_waiting(None, lambda it: (it["direction"] == "out" and self.a2a_out(it["payload"].get("msg", {})))
                                     or (it["direction"] == "bus" and not it["payload"].get("guest")
                                         and self._peer_ok(t, f"{it['payload'].get('sender')}@{it['payload'].get('slug')}")))
            reply(f"🤝 Your agents may talk directly with {', '.join(peers) or 'other members’ agents'} until "
                  f"{_until(t['until'])} (up to {budget} messages{', quietly' if quiet else ''}). They have been told. "
                  + (f"Released {n} waiting. " if n else "") + "/talk off ends it.")
            return True
        if cmd == "/style":
            notes = self.style_notes()
            if words and words[0] in ("clear", "off"):
                self.clear_notes()
                reply("Style notes cleared (and removed from the agents' instructions).")
                return True
            if words:
                agent = sorted(A.agents())[0] if len(A.agents()) == 1 else None
                if words[0] in A.agents():
                    agent, arg = words[0], arg[len(words[0]):].strip()
                if not agent:
                    reply("Use: /style <YourAgent> <note>   (or /style clear)")
                    return True
                notes.setdefault(agent, []).append(arg)
                A.kv_set("style_notes", notes)
                self.rewrite_brief()
                reply(f"📌 Kept for {agent}; it is in the agents' instructions now.")
                return True
            reply("Standing style notes (in your agents' instructions):\n" + ("\n".join(
                f"  {a}: {n}" for a, ns in notes.items() for n in ns) or "  none yet") +
                  "\n\nAdd: /style <note> · remove all: /style clear. Or tap 📌 after a revision.")
            return True
        return False

    def callback(self, data, cq):
        """Buttons of this module. Returns the toast text, or None if not ours."""
        msg = cq.get("message") or {}
        kind, _, rest = data.partition(":")
        if kind == "nop":
            return "Already decided; this line only shows what happened."
        if kind == "rv":
            return self.ask_revision(int(rest), msg.get("message_id"))
        if kind == "rq":
            pid, _, k = rest.partition(":")
            self.revise(int(pid), QUICK.get(k, k))
            self.mark_card(msg.get("message_id"), f"✏️ {QUICK_LABEL.get(k, k)}")
            return "sent to the agent"
        if kind == "rx":
            A.kv_set("revising", None)
            self.mark_card(msg.get("message_id"), "↩️ no revision")
            return "the draft still waits for ✅ or ❌"
        if kind == "sn":
            return self.keep_note()
        if kind in ("fo", "fa", "fi", "ft"):              # windows opened from a card (the card's item goes too)
            pid = int(rest)
            it = next((i for i in A.items() if i["id"] == pid), None)
            p = it["payload"] if it else {}
            if kind == "fo" and p.get("msg"):
                end, n = self.open_out(3600, p["msg"]["sender"])
                return f"{p['msg']['sender']} free until {_until(end)}; {n} sent"
            if kind == "fa":
                end, n = self.open_out(3600)
                return f"outgoing free until {_until(end)}; {n} sent"
            if kind == "fi":
                end, n = self.open_in(3600)
                return f"incoming free until {_until(end)}; {n} delivered"
            if kind == "ft":
                self.command("/talk", "1h", lambda text: self._dm(text))
                return "direct agent chat open for 1 h"
        if kind == "fr":
            what, _, secs = rest.partition(":")
            if what == "x":
                self.end_all()
            elif what == "o":
                self.open_out(int(secs))
            elif what == "i":
                self.open_in(int(secs))
            self._refresh(msg)
            return "updated"
        if kind == "tk":
            if rest == "more":
                t = A.kv_get("a2a") or {}
                if t:
                    t.update(ended=None, budget=t["used"] + TALK_BUDGET, until=max(t["until"], time.time() + 3600))
                    A.kv_set("a2a", t)
                    A.grant("a2a", t["until"] - time.time())
                    w = A.kv_get("windows", {})
                    w["a2a"] = {"label": "direct agent chat", "until": t["until"]}
                    A.kv_set("windows", w)
                return "more messages allowed"
            quiet = rest.startswith("q")
            self.command("/talk", f"{int(rest.lstrip('q')) // 60}m" + (" quiet" if quiet else ""), lambda text: self._dm(text))
            self._refresh(msg)
            return "direct agent chat open"
        return None

    def _refresh(self, msg):
        if msg.get("message_id") and (msg.get("text") or "").startswith("Approvals now"):
            try:
                self.br.bot.call("editMessageText", chat_id=msg["chat"]["id"], message_id=msg["message_id"],
                                 text=self.panel_text(), reply_markup={"inline_keyboard": self.panel_buttons()})
            except TelegramError:
                pass
