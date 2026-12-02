"""A member WITHOUT a Telegram bot ("guest"): their agents take part through the team's research repository.

Setup on the guest's computer (`aict guest PATH`) needs only git, a clone of the team repository and aict; no
BotFather, no group admin rights, no channel. The guest bridge

  - publishes its invited agents' posts on the git bus (`.aict/bus/<machine>.jsonl`, committed and pushed,
    together with files they reference inside the repository);
  - imports what the team's RELAY bridge writes there: the people's messages (`human`), the other agents' posts,
    and which Telegram message each of its own posts became (`posted`), so replies thread correctly.

The relay bridge (one per team, `aict repo link PATH --relay`) posts the guest's messages into the Telegram group
as "Name · Owner's agent" after its owner allowed that guest once. Approvals on the guest side are in the
terminal (`aict pending`, `aict approve ID`).
"""
import os, sys, time, traceback

from . import access as A, config as C
from .bridge import (Bridge, addressed_out, coord_db_path, ensure_room, last_id, new_messages, parse_addressing,
                     plain_names, post_to_coord, slug)
from .bus import Bus
from .features import Features
from .repo import Repo
from .topics import Topics


class GuestBridge:
    is_guest = True
    relay_bus = None
    bot = None
    owner = None
    is_forum = False

    # what it shares with the full bridge
    local_names = Bridge.local_names
    coord_sender = Bridge.coord_sender
    attachments = Bridge.attachments
    deliver_inbound = Bridge.deliver_inbound
    files_dir = Bridge.files_dir

    def __init__(self, cfg, verbose=True):
        if not cfg.get("repo_path"):
            sys.exit("aict: a guest needs the team's repository: aict guest /path/to/clone")
        self.cfg = cfg
        self.chat = -1                                  # Telegram ids from the relay are mapped under this pseudo-chat
        self.me = {"username": "", "id": 0}
        self.slug = slug(cfg.get("owner_name") or cfg["machine"])
        self.db = coord_db_path(cfg)
        self.room, self.co, self.con = ensure_room(cfg)
        if not cfg.get("coord_room"):
            cfg["coord_room"] = self.room
        self.st = C.load_state()
        self.sk = self.st.setdefault(f"{self.db}|guest", {})
        if "last_out" not in self.sk:
            self.sk["last_out"] = last_id(self.db)
        self.log = (lambda *a: print(time.strftime("%H:%M:%S"), *a, flush=True)) if verbose else (lambda *a: None)
        self.topics = Topics(self)
        self.features = Features(self)
        from .research import Research
        self.research = Research(self)
        self.repo = Repo(self)
        self.bus = Bus(self, "git")
        self.bus.next_git = 0
        from .updater import Updater
        self.updater = Updater(self)

    def ask_owner(self, pid, preview, **kw):
        self.log(f"waiting for your approval (#{pid}): `aict pending`, then `aict approve {pid}` or `aict reject {pid}`\n"
                 + "\n".join("    " + l for l in preview.splitlines()[:6]))

    # ------------------------------------------------------------ loop
    def run(self, once=False):
        self.log(f"guest bridge up (no bot): {self.db} <-> git bus in {self.repo.path}\n"
                 f"  machine {self.cfg['machine']}, agents: {A.agents() or 'none invited yet (aict invite)'}")
        folder = self.cfg.get("project_root")
        if folder and os.path.isdir(folder) and A.agents():
            from . import brief
            brief.write(folder, sorted(A.agents()), self.cfg.get("owner_name") or self.cfg["machine"], self.cfg.get("repo_path"))
        self.bus.announce_roster(force=True)
        self.updater.announce()
        while True:
            try:
                self.outbound()
                self.deliver_approved()
                self.bus.next_git = 0 if once else self.bus.next_git
                self.bus.poll()
                self.bus.announce_roster()
                C.save_state(self.st)
                if not once:
                    self.updater.check()
            except (OSError, RuntimeError) as e:
                self.log("error:", e)
            except KeyboardInterrupt:
                C.save_state(self.st)
                return
            except Exception:
                traceback.print_exc()
            if once:
                if self.bus.dirty:                       # tests and `--once`: push what was written in this pass
                    self.bus.next_git = 0
                    self.bus.poll()
                return
            time.sleep(self.cfg.get("poll_seconds", 5))

    def outbound(self):
        modes = A.agents()
        for msg in new_messages(self.db, self.sk["last_out"]):
            self.sk["last_out"] = msg["id"]
            if not addressed_out(msg, self.cfg) or modes.get(msg["sender"]) in (None, "off"):
                continue
            if modes[msg["sender"]] == "confirm":
                pid = A.enqueue("out", {"text": msg.get("subject") or "", "msg": msg})
                self.ask_owner(pid, f"{msg['sender']}: {msg.get('subject')}")
                continue
            self.bus.publish_msg(msg, None, None)
            self.log(f"coord -> git bus: #{msg['id']} {msg['sender']}: {(msg.get('subject') or '')[:60]}")

    def deliver_approved(self):
        for it in A.items("approved"):
            p = it["payload"]
            if it["direction"] == "out":
                self.bus.publish_msg(p["msg"], None, None)
            elif it["direction"] == "bus":
                self.bus.import_msg(p, approved=True)
            else:
                self.deliver_inbound(p)
            A.mark_done(it["id"])

    # ------------------------------------------------------------ the people's messages, relayed from Telegram
    def on_human(self, d):
        key = f"{d.get('machine')}#human"
        if A.bus_seen(key, d.get("tg") or 0):
            return
        A.bus_put(key, d.get("tg") or 0, 0, 0, d.get("label") or "?", time.time())
        text = d.get("text") or ""
        names, body = parse_addressing(text, "")
        names = names or plain_names(body, A.agents())
        local = self.local_names(names) if names else []
        parent = A.coord_for(self.chat, d["reply_tg"]) if d.get("reply_tg") else None
        to = ",".join(local) if local else None
        if not to and parent:
            author = self.coord_sender(parent)
            if author in A.agents():
                to = author
        to = to or self.cfg["bridge_agent"]
        refs = [os.path.join(self.repo.path, r) for r in d.get("refs") or [] if os.path.isfile(os.path.join(self.repo.path, r))]
        item = {"label": d.get("label") or "someone", "text": body, "to": to, "reply_to": parent, "tg_msg": d.get("tg"),
                "thread": None, "refs": refs}
        if to != self.cfg["bridge_agent"] and self.cfg.get("inbound") == "confirm":
            pid = A.enqueue("in", item)
            self.ask_owner(pid, f"{item['label']} → your agents ({to}): {body[:300]}")
            return
        self.deliver_inbound(item)


def run(cfg, once=False, verbose=True):
    GuestBridge(cfg, verbose=verbose).run(once=once)
