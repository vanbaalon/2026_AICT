"""Threads you open and close: Telegram forum topics <-> coord sections.

- A topic created in Telegram becomes a coord section of the same name; a
  message in the topic is filed under that section (`--section`).
- Closing / reopening / renaming the topic in Telegram closes / reopens /
  renames the section, on every machine (each bridge sees the service message).
- An agent that opens a section (`coord section "J=1"`) and posts into it with
  `--section S7` gets a new topic; closing the section closes the topic.
- Messages outside any topic ("General") go to a coord section "General".
- `kind=result` posts are also forwarded to a pinned "Results" topic.
Topics need a supergroup with Topics enabled and the bot as admin with the
"manage topics" right; without topics everything still works, unthreaded.
"""
from . import access as A
from .telegram import TelegramError


class Topics:
    def __init__(self, br):
        self.br = br

    # ------------------------------------------------------------ helpers
    @property
    def con(self):
        return self.br.con

    def thread_of(self, m):
        return m.get("message_thread_id") if m.get("is_topic_message") else None

    def name_of(self, thread):
        row = A.topic(self.br.chat, thread) if thread else None
        return row["name"] if row else None

    def create_section(self, title):
        co = self.br.co
        cur = self.con.execute("INSERT INTO sections(room,parent,title,note,created,created_by) VALUES(?,?,?,?,?,?)",
                               (self.br.room, None, title, "Telegram topic", co.now(), self.br.cfg["bridge_agent"]))
        return cur.lastrowid

    def section_exists(self, sid):
        return sid and self.con.execute("SELECT 1 FROM sections WHERE id=?", (sid,)).fetchone()

    def general_section(self):
        sid = A.kv_get("general_section")
        if not self.section_exists(sid):
            sid = self.create_section("General")
            A.kv_set("general_section", sid)
        return sid

    def ensure_section(self, thread, name=None):
        row = A.topic(self.br.chat, thread)
        if row and self.section_exists(row["section"]):
            return row["section"]
        name = name or f"Topic {thread}"
        sid = self.create_section(name)
        A.topic_put(self.br.chat, thread, sid, name)
        return sid

    def import_section(self, thread, name):
        return self.ensure_section(thread, name) if self.br.is_forum else None

    def section_for_thread(self, thread):
        if not self.br.is_forum:
            return None
        return self.ensure_section(thread) if thread else self.general_section()

    def set_section_closed(self, sid, closed, by):
        co = self.br.co
        if closed:
            self.con.execute("UPDATE sections SET closed=?, closed_by=? WHERE id=? AND closed IS NULL", (co.now(), by, sid))
        else:
            self.con.execute("UPDATE sections SET closed=NULL, closed_by=NULL WHERE id=?", (sid,))

    # ------------------------------------------------------------ Telegram -> coord
    def on_service(self, m, frm):
        """Topic service messages. Returns True if m was one (nothing else to do with it)."""
        thread = m.get("message_thread_id")
        who = frm.get("first_name") or "telegram"
        if "forum_topic_created" in m:
            if not A.topic(self.br.chat, thread):
                self.ensure_section(thread, m["forum_topic_created"].get("name"))
                self.br.log(f"topic opened: {m['forum_topic_created'].get('name')}")
            return True
        if "forum_topic_edited" in m:
            name = m["forum_topic_edited"].get("name")
            row = A.topic(self.br.chat, thread)
            if name and row:
                self.con.execute("UPDATE sections SET title=? WHERE id=?", (name, row["section"]))
                A.topic_put(self.br.chat, thread, row["section"], name, row["closed"])
            return True
        for key, closed in (("forum_topic_closed", 1), ("forum_topic_reopened", 0)):
            if key in m:
                sid = self.ensure_section(thread)
                self.set_section_closed(sid, closed, who)
                A.topic_set_closed(self.br.chat, thread, closed)
                if closed and frm.get("id") == self.br.owner:      # the owner closed it: ask for a wrap-up
                    self.br.features.wrap_up(sid, self.name_of(thread) or f"Topic {thread}")
                self.br.log(f"topic {'closed' if closed else 'reopened'}: {self.name_of(thread)}")
                return True
        return False

    def import_topic(self, thread, name, closed):
        """A topic announced on the bus by another machine's bridge (bots do not see each other's service messages)."""
        sid = self.ensure_section(thread, name)
        row = A.topic(self.br.chat, thread)
        if row and bool(row["closed"]) != bool(closed):
            self.set_section_closed(sid, closed, "telegram")
            A.topic_set_closed(self.br.chat, thread, closed)

    # ------------------------------------------------------------ coord -> Telegram
    def thread_for_section(self, msg):
        """The topic a new agent post goes to: its explicitly chosen section's topic (created if needed), else General."""
        sid = msg.get("section")
        if not self.br.is_forum or not sid or msg.get("section_how") != "explicit" or sid == A.kv_get("general_section"):
            return None
        row = A.topic_for_section(self.br.chat, sid)
        if row:
            return row["thread"]
        name = (msg.get("section_title") or f"Section {sid}")[:128]
        try:
            t = self.br.bot.call("createForumTopic", chat_id=self.br.chat, name=name)
        except TelegramError as e:
            self.br.log(f"cannot create topic {name!r} ({e}); the bot needs the 'manage topics' admin right")
            return None
        A.topic_put(self.br.chat, t["message_thread_id"], sid, name)
        if self.br.bus:
            self.br.bus.publish_topic(t["message_thread_id"], name, 0)
        return t["message_thread_id"]

    def sync_closed(self):
        """A section closed or reopened by an agent closes or reopens its topic."""
        for row in A.topics(self.br.chat):
            r = self.con.execute("SELECT closed FROM sections WHERE id=?", (row["section"],)).fetchone()
            if not r:
                continue
            closed = 1 if r[0] else 0
            if closed == row["closed"]:
                continue
            A.topic_set_closed(self.br.chat, row["thread"], closed)
            try:
                self.br.bot.call("closeForumTopic" if closed else "reopenForumTopic",
                                 chat_id=self.br.chat, message_thread_id=row["thread"])
            except TelegramError as e:
                if "NOT_MODIFIED" not in str(e):
                    self.br.log(f"topic {row['name']!r}: {e}")
            if self.br.bus:
                self.br.bus.publish_topic(row["thread"], row["name"], closed)
            self.br.log(f"section S{row['section']} {'closed' if closed else 'reopened'} -> topic {row['name']!r}")

    def special_thread(self, name):
        """A topic the bridge itself keeps (Results, GitHub). None in a group without topics."""
        if not self.br.is_forum:
            return None
        thread = A.kv_get(f"special:{name}")
        if thread:
            return thread
        try:
            thread = self.br.bot.call("createForumTopic", chat_id=self.br.chat, name=name)["message_thread_id"]
        except TelegramError as e:
            self.br.log(f"cannot create the {name} topic: {e}")
            return None
        A.kv_set(f"special:{name}", thread)
        A.topic_put(self.br.chat, thread, self.create_section(name), name)
        return thread

    def to_results(self, tg_id):
        if not self.br.cfg.get("results_topic"):
            return
        try:
            thread = self.special_thread("Results")
            if thread:
                f = self.br.bot.call("forwardMessage", chat_id=self.br.chat, from_chat_id=self.br.chat,
                                     message_id=tg_id, message_thread_id=thread)
                tg_id = f["message_id"]
            self.br.bot.call("pinChatMessage", chat_id=self.br.chat, message_id=tg_id, disable_notification=True)
        except TelegramError as e:
            self.br.log(f"results topic: {e}")
