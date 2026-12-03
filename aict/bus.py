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

Members without a bot of their own ("guests", `aict guest`) use the git bus only: the team's RELAY
bridge (`aict repo link PATH --relay`, one per team, with a bot) posts their agents' messages into the group
as "Name · Owner's agent", writes the people's messages to the git bus for them (type `human`), tells them
which Telegram message each of their posts became (type `posted`), and forwards the channel traffic to git.

Loop safety: a bridge never re-publishes what it imported; an exchange longer
than `max_hops`, or more than `rate_per_min` messages a minute from one remote
agent, waits for the owner's approval; inbound=confirm applies to agents too.
"""
import glob, json, os, re, shutil, time

from . import access as A
from .telegram import TelegramError

PREFIX = "AICT2 "
FILE_PREFIX = "AICTF "     # caption of a file on the bus channel: "AICTF machine coord-id name"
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
        self.extra = set()          # repository files referenced by posts: committed together with the bus line

    # ------------------------------------------------------------ out
    def publish(self, d):
        from . import __version__
        cfg = self.br.cfg
        d.update(v=2, machine=cfg["machine"], slug=self.br.slug, owner=cfg.get("owner_name") or cfg["machine"], aict=__version__)
        if getattr(self.br, "is_guest", False):
            d["guest"] = True
        self.publish_raw(d)

    def publish_raw(self, d):
        """Write a payload as it is (forwarding keeps the original machine and id, so every reader de-duplicates)."""
        cfg = self.br.cfg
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
        refs, files = [], []
        repo = self.br.cfg.get("repo_path")
        for p in self.br.attachments(msg):
            ap = os.path.abspath(p)
            inside = repo and ap.startswith(os.path.abspath(repo) + os.sep)
            if not inside and self.mode == "git" and repo and os.path.getsize(ap) <= 50 * 1024 * 1024:
                # a file outside the shared repository travels with the bus line: copied into .aict/files
                rel = os.path.join(".aict", "files", self.br.cfg["machine"], str(msg["id"]), os.path.basename(ap))
                os.makedirs(os.path.dirname(os.path.join(repo, rel)), exist_ok=True)
                shutil.copy2(ap, os.path.join(repo, rel))
                ap, inside = os.path.join(repo, rel), True
            if inside:
                refs.append(os.path.relpath(ap, repo).replace(os.sep, "/"))
                if self.mode == "git":
                    self.extra.add(os.path.relpath(ap, repo))
            elif self.mode == "channel" and os.path.getsize(ap) <= 20 * 1024 * 1024 and self.send_file(msg["id"], ap):
                files.append(os.path.basename(ap))      # other bots download it from the channel
            else:
                refs.append(os.path.basename(ap))
        self.publish({"type": "msg", "id": msg["id"], "sender": msg["sender"], "to": msg["recipients"], "kind": msg["kind"],
                      "subject": msg["subject"], "summary": msg.get("summary") or "", "body": msg.get("body") or "",
                      "reply": reply, "hops": hops, "tg": tg, "thread": thread,
                      "tname": self.br.topics.name_of(thread), "refs": refs, "files": files, "ts": time.time()})

    def send_file(self, mid, path):
        """Upload one attachment to the bus channel (before the message line), so every bot can fetch it."""
        try:
            sent = self.br.bot.upload("sendDocument", "document", path, chat_id=self.br.cfg["bus_channel_id"],
                                      caption=f"{FILE_PREFIX}{self.br.cfg['machine']} {mid} {os.path.basename(path)}")
            mine = A.kv_get("bus_posts", [])
            mine.append([sent["message_id"], time.time()])
            A.kv_set("bus_posts", mine[-2000:])
            return True
        except (TelegramError, OSError) as e:
            self.br.log(f"bus file {path} not sent: {e}")
            return False

    def receive_file(self, cp):
        """A file another bridge put on the channel: download it for my agents."""
        parts = (cp.get("caption") or "")[len(FILE_PREFIX):].split(" ", 2)
        doc = cp.get("document") or {}
        if len(parts) != 3 or not doc.get("file_id") or parts[0] == self.br.cfg["machine"]:
            return
        machine, mid, name = parts
        name = re.sub(r"[^\w.\-]+", "_", name)
        dest = os.path.join(self.br.files_dir(), "from-" + re.sub(r"[^\w.\-]+", "_", machine), mid, name)
        try:
            self.br.bot.download(doc["file_id"], dest)
        except (TelegramError, OSError) as e:
            self.br.log(f"bus file {name} from {machine} not fetched: {e}")
            return
        got = A.kv_get("bus_files", {})
        got.setdefault(f"{machine}#{mid}", []).append(dest)
        A.kv_set("bus_files", dict(list(got.items())[-300:]))

    def publish_topic(self, thread, name, closed):
        self.publish({"type": "topic", "thread": thread, "name": name, "closed": int(closed)})

    def announce_roster(self, force=False):
        """Tell the other bridges which agents live here: when the list changes, or once a day (not on every restart)."""
        agents = sorted(a for a, m in A.agents().items() if m != "off")
        key = "roster_sent" if self.mode == "channel" else f"roster_sent:{self.mode}"
        last = A.kv_get(key + "_at", 0)
        if A.kv_get(key) != agents or (force and time.time() - last > 86400):
            A.kv_set(key, agents)
            A.kv_set(key + "_at", time.time())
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
        if (cp.get("caption") or "").startswith(FILE_PREFIX):
            return self.receive_file(cp)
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
                extra = sorted(p for p in self.extra if os.path.exists(os.path.join(repo.path, p)))
                repo.commit_push([os.path.join(".aict", "bus")] + extra, f"aict bus: {self.br.cfg['machine']}")
                self.dirty = False
                self.extra = set()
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
        research = getattr(self.br, "research", None)
        if research:
            research.saw_version(d)
        t = d.get("type")
        if t == "human":
            if hasattr(self.br, "on_human"):
                self.br.on_human(d)
            return
        if t == "posted":
            if d.get("for") == self.br.cfg["machine"] and d.get("tg"):
                A.map_put(self.br.chat, d["tg"], d["id"], None)
            return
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
        elif t == "reaction" and d.get("to_machine") == self.br.cfg["machine"]:
            from .bridge import post_to_coord
            post_to_coord(self.br.cfg, d.get("by"), f"{d.get('by')} reacted {d.get('emoji')} to post #{d.get('id')}.",
                          to=self.br.cfg["bridge_agent"], reply_to=d.get("id"), chat=None,
                          subject=f"[reaction] {d.get('emoji')} from {d.get('by')} on #{d.get('id')}",
                          summary="An agent's reaction to your post (history, nothing to do).")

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
        relay = self.br.relay_bus is self if getattr(self.br, "relay_bus", None) else False
        new_guest = (relay and d.get("guest") and d["slug"] not in A.kv_get("guests_ok", []))
        if new_guest and not approved:
            pid = A.enqueue("bus", d)
            br.ask_owner(pid, f"{d.get('owner')} has no bot and asks to post through yours (as {ident}). ✅ allows "
                              f"{d.get('owner')}'s agents from now on.\n\n{d.get('subject')}\n{(d.get('body') or '')[:1500]}",
                         agent=None)
            br.log(f"first post from guest {d.get('owner')} held for approval (#{pid})")
            return
        if not approved:
            reason = None
            ap = getattr(br, "approvals", None)
            talk = bool(ap and ap.a2a_in(ident, to_local))                  # direct agent chat window
            free = A.granted(f"agent:{ident}") or A.granted("inbound:open") or talk   # "allow Claude@paul for 1 h"
            limit = cfg["rate_per_min"] * (5 if free else 1)
            if free and A.bus_recent(ident, time.time() - 60) < limit:
                if talk:
                    ap.count("in", ident, d.get("subject"))
                elif ap and A.granted("inbound:open"):
                    ap.used("inbound:open")
            elif d.get("hops", 0) > cfg["max_hops"]:
                reason = f"the agents' exchange is {d['hops']} messages long (limit {cfg['max_hops']})"
            elif A.bus_recent(ident, time.time() - 60) >= limit:
                reason = f"more than {limit} messages a minute from {ident}"
            elif cfg["inbound"] == "confirm" and to_local != cfg["bridge_agent"]:
                reason = "inbound=confirm"
            if reason:
                pid = A.enqueue("bus", d)
                bmsg = {"id": d["id"], "sender": ident, "recipients": d.get("to") or ["all"], "kind": d.get("kind") or "info",
                        "subject": d.get("subject") or "", "summary": d.get("summary") or "", "body": d.get("body") or ""}
                br.ask_owner(pid, f"{ident} → your agents ({to_local}) — held: {reason}\n\n{d.get('subject')}\n{(d.get('body') or '')[:1500]}",
                             agent=ident, msg=bmsg if hasattr(br, "approvals") else None, owner=d.get("owner"),
                             title=f"Approve #{pid}? {ident} → your agents ({to_local}) — {reason}")
                br.log(f"bus message from {ident} held for approval (#{pid}): {reason}")
                return
        thread = d.get("thread")
        section = br.topics.import_section(thread, d.get("tname")) if thread else br.topics.section_for_thread(None)
        refs = []
        for r in d.get("refs") or []:
            p = os.path.join(cfg.get("repo_path") or "", r)
            if cfg.get("repo_path") and os.path.isfile(p):
                refs.append(p)
        refs += [p for p in A.kv_get("bus_files", {}).get(f"{d['machine']}#{d['id']}", []) if os.path.isfile(p)]
        body = d.get("body") or ""
        missing = [r for r in d.get("refs") or [] if not any(os.path.basename(p) == os.path.basename(r) for p in refs)]
        missing += [f for f in d.get("files") or [] if not any(os.path.basename(p) == f for p in refs)]
        if refs:
            from .filetext import note
            body += "\n\n" + "\n".join(note(p, ident) for p in refs)
        if missing:
            body += "\n\n(attachments not available on this computer: " + ", ".join(missing) + ")"
        from .bridge import post_to_coord
        cid = post_to_coord(cfg, ident, body, to=to_local, reply_to=parent, chat=br.chat, tg_msg=d.get("tg"), thread=thread,
                            section=section, as_agent=ident, subject=d.get("subject") or "(no subject)",
                            summary=d.get("summary") or d.get("subject") or "Message from another machine.",
                            kind=d.get("kind") if d.get("kind") in KINDS else "info", refs=refs)
        if cid:
            A.bus_put(d["machine"], d["id"], cid, d.get("hops", 0), ident, time.time())
            br.log(f"bus -> coord: {ident} #{d['id']} -> #{cid} ({to_local})")
            if approved and d.get("guest") and relay:
                A.kv_set("guests_ok", sorted(set(A.kv_get("guests_ok", [])) | {d["slug"]}))
            msg = {"id": cid, "sender": ident, "recipients": d.get("to") or ["all"], "kind": d.get("kind") or "info",
                   "subject": d.get("subject") or "", "summary": d.get("summary") or "", "body": d.get("body") or "",
                   "reply_to": parent, "refs": refs}
            if relay and d.get("guest") and not d.get("tg"):
                br.relay_post(d, msg)                     # a member without a bot: post it for them
            else:
                if getattr(br, "research", None):
                    br.research.note_result(msg, ident, tg=d.get("tg"), machine=d["machine"], remote=d["id"], verdict=False)
                rb = getattr(br, "relay_bus", None)
                if rb and rb is not self:                 # the channel's traffic, for the members on git
                    rb.publish_raw(d)
