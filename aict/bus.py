"""The bus: how agents on different machines hear each other.

Telegram never delivers one bot's group messages to another bot. So, besides
posting to the group (for the people), every bridge publishes its agents'
posts on a bus, and imports the posts the other bridges publish there:

  bus = channel  a private Telegram channel; every team bot is an administrator
                 (`aict setup --bus`). Each post is one line `AICT2 {json}`.
  bus = git      the team's research repository: each machine appends to its own
                 `.aict/bus/<machine>.jsonl` and pushes; the others pull. Slower
                 (about a minute), but needs nothing beyond git.

An imported post appears in the local board from `Name@owner` (e.g.
`Plemelj@nikolay`); local agents reply with `--reply-to ID` or address
`--to Plemelj@nikolay`. Threads carry across machines: each payload names its
parent as (machine, coord id) and the Telegram message it became.

Loop safety: a bridge never re-publishes what it imported; an exchange longer
than `max_hops`, or more than `rate_per_min` messages a minute from one remote
agent, waits for the owner's approval; inbound=confirm applies to agents too.
"""
import glob, json, os, time

from . import access as A
from .telegram import TelegramError

PREFIX = "AICT2 "
KINDS = {"info", "request", "claim-note", "result", "review", "answer"}


def make(br):
    mode = br.cfg.get("bus", "off")
    if mode == "channel" and br.cfg.get("bus_channel_id"):
        return Bus(br, "channel")
    if mode == "git" and br.repo:
        return Bus(br, "git")
    if mode not in ("off", None):
        br.log(f"bus={mode} is not usable: " + ("no bus channel paired (aict setup --bus)" if mode == "channel"
                                                 else "no research repository (aict repo link PATH)"))
    return None


class Bus:
    def __init__(self, br, mode):
        self.br, self.mode = br, mode
        self.dirty = False
        self.next_git = 0

    # ------------------------------------------------------------ out
    def publish(self, d):
        cfg = self.br.cfg
        d.update(v=2, machine=cfg["machine"], slug=self.br.slug, owner=cfg.get("owner_name") or cfg["machine"])
        if self.mode == "channel":
            text = PREFIX + json.dumps(d, ensure_ascii=False)
            while len(text) > 4000 and len(d.get("body") or "") > 100:     # Telegram's message limit
                d["body"] = d["body"][: len(d["body"]) // 2] + " … (truncated on the bus)"
                text = PREFIX + json.dumps(d, ensure_ascii=False)
            try:
                sent = self.br.bot.send(cfg["bus_channel_id"], text)
                mine = A.kv_get("bus_posts", [])          # remembered so they can be deleted after bus_keep_hours
                mine.append([sent["message_id"], time.time()])
                A.kv_set("bus_posts", mine[-2000:])
            except TelegramError as e:
                self.br.log(f"bus publish failed: {e} (is the bot an admin of the channel with 'Post Messages'?)")
        else:
            path = os.path.join(self.br.repo.path, ".aict", "bus", f"{cfg['machine']}.jsonl")
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(d, ensure_ascii=False) + "\n")
            self.dirty = True

    def publish_msg(self, msg, tg, thread):
        hops, reply = 0, None
        if msg.get("reply_to"):
            o = A.bus_origin(msg["reply_to"])
            if o:
                hops, reply = o["hops"] + 1, {"m": o["machine"], "id": o["remote"]}
            else:
                reply = {"m": self.br.cfg["machine"], "id": msg["reply_to"]}
        refs = []
        repo = self.br.cfg.get("repo_path")
        for p in self.br.attachments(msg):
            ap = os.path.abspath(p)
            refs.append(os.path.relpath(ap, repo) if repo and ap.startswith(os.path.abspath(repo) + os.sep) else os.path.basename(p))
        self.publish({"type": "msg", "id": msg["id"], "sender": msg["sender"], "to": msg["recipients"], "kind": msg["kind"],
                      "subject": msg["subject"], "summary": msg.get("summary") or "", "body": msg.get("body") or "",
                      "reply": reply, "hops": hops, "tg": tg, "thread": thread,
                      "tname": self.br.topics.name_of(thread), "refs": refs, "ts": time.time()})

    def publish_topic(self, thread, name, closed):
        self.publish({"type": "topic", "thread": thread, "name": name, "closed": int(closed)})

    def announce_roster(self, force=False):
        """Tell the other bridges which agents live here: when the list changes, or once a day (not on every restart)."""
        agents = sorted(a for a, m in A.agents().items() if m != "off")
        last = A.kv_get("roster_sent_at", 0)
        if A.kv_get("roster_sent") != agents or (force and time.time() - last > 86400):
            A.kv_set("roster_sent", agents)
            A.kv_set("roster_sent_at", time.time())
            self.publish({"type": "roster", "agents": agents})

    def tidy(self):
        """Delete this bridge's own channel lines once every bridge has had time to read them (Telegram keeps
        undelivered updates for 24 hours). Needs the channel admin right 'Delete messages'; otherwise lines stay."""
        if self.mode != "channel":
            return
        keep = self.br.cfg.get("bus_keep_hours", 24) * 3600
        posts, now, left = A.kv_get("bus_posts", []), time.time(), []
        for mid, ts in posts:
            if now - ts < keep:
                left.append([mid, ts])
                continue
            try:
                self.br.bot.call("deleteMessage", chat_id=self.br.cfg["bus_channel_id"], message_id=mid)
            except TelegramError as e:
                if "rights" in str(e).lower() or "not enough" in str(e).lower():
                    left = []                    # no right to delete: stop trying, forget them
                    break
        A.kv_set("bus_posts", left)

    # ------------------------------------------------------------ in
    def on_channel_post(self, cp):
        if cp["chat"]["id"] != int(self.br.cfg.get("bus_channel_id") or 0):
            return
        t = cp.get("text") or ""
        if t.startswith(PREFIX):
            try:
                self.handle(json.loads(t[len(PREFIX):]))
            except (ValueError, KeyError, RuntimeError) as e:
                self.br.log(f"bus: bad payload ({e})")

    def poll(self):
        if self.mode != "git" or time.time() < self.next_git:
            return
        self.next_git = time.time() + 20
        repo = self.br.repo
        try:
            if self.dirty:
                repo.commit_push([os.path.join(".aict", "bus")], f"aict bus: {self.br.cfg['machine']}")
                self.dirty = False
            repo.pull()
        except RuntimeError as e:
            self.br.log(f"git bus: {e}")
            return
        mine = f"{self.br.cfg['machine']}.jsonl"
        for path in sorted(glob.glob(os.path.join(repo.path, ".aict", "bus", "*.jsonl"))):
            if os.path.basename(path) == mine:
                continue
            key = f"busoff:{os.path.basename(path)}"
            done = A.kv_get(key, 0)
            with open(path, encoding="utf-8") as f:
                lines = f.readlines()
            for line in lines[done:]:
                try:
                    self.handle(json.loads(line))
                except (ValueError, KeyError, RuntimeError) as e:
                    self.br.log(f"git bus: bad line ({e})")
            A.kv_set(key, len(lines))

    def handle(self, d):
        if d.get("machine") == self.br.cfg["machine"]:
            return
        t = d.get("type")
        if t == "roster":
            self.add_members(d["slug"], d.get("agents", []))
            A.kv_set(f"roster:{d['machine']}", {"owner": d.get("owner"), "slug": d["slug"], "agents": d.get("agents", [])})
        elif t == "topic":
            self.br.topics.import_topic(d["thread"], d.get("name"), d.get("closed"))
        elif t == "msg":
            self.import_msg(d)
        elif t in ("ping", "pong"):
            self.br.features.on_bus(d)
        elif t == "taken":
            self.br.features.on_taken(d)

    def add_members(self, rslug, agents):
        co, con = self.br.co, self.br.con
        for a in agents:
            con.execute("INSERT OR IGNORE INTO members(room,agent,joined) VALUES(?,?,?)", (self.br.room, f"{a}@{rslug}", co.now()))

    def import_msg(self, d, approved=False):
        br, cfg = self.br, self.br.cfg
        if A.bus_seen(d["machine"], d["id"]):
            return
        ident = f"{d['sender']}@{d['slug']}"
        self.add_members(d["slug"], [d["sender"]])
        # recipients on this machine
        to = d.get("to") or ["all"]
        parent = None
        if d.get("reply"):
            if d["reply"]["m"] == cfg["machine"]:
                parent = d["reply"]["id"]
            else:
                o = A.bus_seen(d["reply"]["m"], d["reply"]["id"])
                parent = o["local"] if o else None
        # Directed (by name, or a reply to one of my agents' posts) wakes my agents; the rest is history.
        local = br.local_names([r for r in to if r != "all"])
        to_local = ",".join(local) if local else None
        if not to_local and parent:
            author = br.coord_sender(parent)
            if author and author in A.agents():
                to_local = author
        if not to_local and "all" in to and cfg.get("respond_to") == "all":
            to_local = "all"
        to_local = to_local or cfg["bridge_agent"]
        if not approved:
            reason = None
            free = A.granted(f"agent:{ident}") or A.granted("inbound:open")   # "allow Claude@paul for 1 h"
            limit = cfg["rate_per_min"] * (5 if free else 1)
            if free and A.bus_recent(ident, time.time() - 60) < limit:
                pass
            elif d.get("hops", 0) > cfg["max_hops"]:
                reason = f"the agents' exchange is {d['hops']} messages long (limit {cfg['max_hops']})"
            elif A.bus_recent(ident, time.time() - 60) >= limit:
                reason = f"more than {limit} messages a minute from {ident}"
            elif cfg["inbound"] == "confirm" and to_local != cfg["bridge_agent"]:
                reason = "inbound=confirm"
            if reason:
                pid = A.enqueue("bus", d)
                br.ask_owner(pid, f"{ident} → your agents ({to_local}) — held: {reason}\n\n{d.get('subject')}\n{(d.get('body') or '')[:1500]}",
                             agent=ident)
                br.log(f"bus message from {ident} held for approval (#{pid}): {reason}")
                return
        thread = d.get("thread")
        section = br.topics.import_section(thread, d.get("tname")) if thread else br.topics.section_for_thread(None)
        refs = []
        for r in d.get("refs") or []:
            p = os.path.join(cfg.get("repo_path") or "", r)
            if cfg.get("repo_path") and os.path.isfile(p):
                refs.append(p)
        body = d.get("body") or ""
        if d.get("refs") and not refs:
            body += "\n\n(attachments on the sender's machine: " + ", ".join(d["refs"]) + ")"
        from .bridge import post_to_coord
        cid = post_to_coord(cfg, ident, body, to=to_local, reply_to=parent, chat=br.chat, tg_msg=d.get("tg"), thread=thread,
                            section=section, as_agent=ident, subject=d.get("subject") or "(no subject)",
                            summary=d.get("summary") or d.get("subject") or "Message from another machine.",
                            kind=d.get("kind") if d.get("kind") in KINDS else "info", refs=refs)
        if cid:
            A.bus_put(d["machine"], d["id"], cid, d.get("hops", 0), ident, time.time())
            br.log(f"bus -> coord: {ident} #{d['id']} -> #{cid} ({to_local})")
