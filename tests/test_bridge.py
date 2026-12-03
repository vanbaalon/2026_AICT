"""End-to-end tests of the bridge against a fake Telegram and a throwaway coord board.

Run: python -m unittest -v
"""
import io, json, os, shutil, sys, tempfile, unittest
from contextlib import redirect_stdout

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

CHAT, OWNER, FRIEND, STRANGER = -1001, 42, 43, 99


class FakeBot:
    """Stands in for aict.telegram.Bot. Tests push updates; the bridge's sends are recorded."""
    inbox, sent, left, answered, calls, uploads, next_id, forum, rich_fails, html_fails = [], [], [], [], [], [], 1000, False, False, False
    refuse_owner = False  # the owner has not pressed Start: every message to them is refused
    admins = []           # other bots that are group admins (this bot, id 1, is added by the tests that need it)

    def __init__(self, token):
        pass

    def me(self):
        return {"username": "aict_test_bot", "id": 1, "can_read_all_group_messages": True}

    def updates(self, offset=None, timeout=0):
        out, FakeBot.inbox = FakeBot.inbox, []
        return out

    def send(self, chat_id, text, reply_to=None, buttons=None, thread=None, more_rows=None):
        if FakeBot.refuse_owner and chat_id == OWNER:
            from aict.telegram import TelegramError
            raise TelegramError("sendMessage: Forbidden: bot can't initiate conversation with a user")
        FakeBot.next_id += 1
        FakeBot.sent.append({"chat": chat_id, "text": text, "reply_to": reply_to, "buttons": buttons, "id": FakeBot.next_id,
                             "thread": thread, "more": more_rows or []})
        return {"message_id": FakeBot.next_id}

    def send_rich(self, chat_id, markdown, reply_to=None, thread=None):
        return self.call("sendRichMessage", chat_id=chat_id, message_thread_id=thread, rich_message={"markdown": markdown},
                         reply_parameters={"message_id": reply_to} if reply_to else None)

    def upload(self, method, field, path, **kw):
        FakeBot.uploads.append((method, os.path.basename(path), kw))
        FakeBot.next_id += 1
        return {"message_id": FakeBot.next_id}

    def send_file(self, chat, path, caption=None, reply_to=None, thread=None):
        return self.upload("sendDocument", "document", path, reply_to=reply_to)

    def download(self, file_id, dest):
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "wb") as f:
            f.write(b"\x89PNG fake")
        return dest

    def answer(self, cid, text=""):
        FakeBot.answered.append(text)

    def edit(self, chat, mid, text):
        pass

    def leave(self, chat):
        FakeBot.left.append(chat)

    def call(self, method, **kw):
        FakeBot.calls.append((method, kw))
        if method == "getChat":
            return {"is_forum": FakeBot.forum, "type": "supergroup"}
        if method == "createForumTopic":
            FakeBot.next_id += 1
            return {"message_thread_id": FakeBot.next_id}
        if FakeBot.refuse_owner and kw.get("chat_id") == OWNER and method in ("sendMessage", "sendRichMessage"):
            from aict.telegram import TelegramError
            raise TelegramError(f"{method}: Forbidden: bot can't initiate conversation with a user")
        if method == "sendMessage":
            FakeBot.next_id += 1
            rows = [[(b["text"], b["callback_data"]) for b in r] for r in (kw.get("reply_markup") or {}).get("inline_keyboard", [])]
            FakeBot.sent.append({"chat": kw["chat_id"], "text": kw["text"], "reply_to": None, "id": FakeBot.next_id,
                                 "thread": kw.get("message_thread_id"), "buttons": rows[0] if rows else None, "more": rows[1:]})
            return {"message_id": FakeBot.next_id}
        if method == "sendRichMessage":
            if FakeBot.rich_fails:
                from aict.telegram import TelegramError
                raise TelegramError("sendRichMessage: Bad Request: can't parse rich message")
            FakeBot.next_id += 1
            rm = kw["rich_message"]
            if "html" in rm and FakeBot.html_fails:
                from aict.telegram import TelegramError
                raise TelegramError("sendRichMessage: Bad Request: can't parse rich message html")
            FakeBot.sent.append({"chat": kw["chat_id"], "text": rm.get("markdown") or rm.get("html"), "rich": True,
                                 "html": "html" in rm,
                                 "reply_to": (kw.get("reply_parameters") or {}).get("message_id"),
                                 "thread": kw.get("message_thread_id"), "id": FakeBot.next_id,
                                 "buttons": ([(b["text"], b["callback_data"]) for b in (kw.get("reply_markup") or {}).get("inline_keyboard", [[]])[0]]
                                             or None),
                                 "more": [[(b["text"], b["callback_data"]) for b in r]
                                          for r in (kw.get("reply_markup") or {}).get("inline_keyboard", [])[1:]]})
            return {"message_id": FakeBot.next_id}
        if method == "getChatAdministrators":
            return [{"user": {"id": i, "is_bot": True, "username": f"bot{i}"}, "can_manage_topics": True, "can_pin_messages": True}
                    for i in FakeBot.admins]
        if method == "getChatMember":
            return {"status": "administrator" if 1 in FakeBot.admins else "member"}
        if method == "sendPoll":
            FakeBot.next_id += 1
            return {"poll": {"id": "poll-1"}, "message_id": FakeBot.next_id}
        if method == "forwardMessage":
            FakeBot.next_id += 1
            return {"message_id": FakeBot.next_id}
        return True


_uid = [0]


def msg(text, frm=OWNER, chat=CHAT, reply_to=None, ctype="supergroup"):
    _uid[0] += 1
    m = {"message_id": 500 + _uid[0], "chat": {"id": chat, "type": ctype, "title": "t"},
         "from": {"id": frm, "first_name": {OWNER: "Nik", FRIEND: "Carlos"}.get(frm, "X"), "is_bot": False}, "text": text}
    if reply_to:
        m["reply_to_message"] = {"message_id": reply_to, "from": {"id": 1, "is_bot": True}}
    return {"update_id": _uid[0], "message": m}


class Harness(unittest.TestCase):
    """A paired bridge on a throwaway board with a fake Telegram (no tests of its own)."""
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="aict-test-")
        os.environ.update(AICT_CONFIG=os.path.join(self.tmp, "cfg", "config.json"),
                          COORD_DATA_DIR=os.path.join(self.tmp, "coord"), COORD_PROJECT="testproj")
        os.environ.pop("AICT_BOT_TOKEN", None)
        from aict import access, bridge, cli, config
        self.A, self.B, self.CLI, self.C = access, bridge, cli, config
        bridge.Bot = FakeBot
        FakeBot.inbox, FakeBot.sent, FakeBot.left, FakeBot.answered, FakeBot.calls, FakeBot.uploads = [], [], [], [], [], []
        FakeBot.forum = False
        FakeBot.rich_fails = False
        FakeBot.html_fails = False
        FakeBot.admins = []
        cfg = config.load()
        cfg.update(digest_time="", literature=False, transcribe="off", status_board=False, typing=False)       # time/network-dependent features: own tests
        cfg.update(bot_token="1:fake", chat_id=CHAT, owner_user_id=OWNER, owner_name="Nik",
                   allowed_user_ids=[OWNER, FRIEND], project_root=os.path.join(self.tmp, "proj"),
                   coord_project="testproj")
        os.makedirs(cfg["project_root"])
        room, _, _ = bridge.ensure_room(cfg)
        cfg["coord_room"] = room
        config.save(cfg)

    def tearDown(self):
        self.A.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    # helpers
    def cfg(self):
        return self.C.load()

    def invite_join(self, name, mode):
        cfg = self.cfg()
        room, co, con = self.B.ensure_room(cfg)
        code = f"I{self.A.new_invite(name, mode)}+{co.new_invite(con, room, name)}"
        with redirect_stdout(io.StringIO()) as out:
            self.CLI.main(["join", code, "--me", name])
        return out.getvalue()

    def agent_post(self, name, subject, to="all", reply_to=None, refs=(), section=None, kind="info"):
        args = ["post", "--to", to, "--kind", kind, "--subject", subject, "--summary", "s.", "--body", "b",
                "--room", self.cfg()["coord_room"]]
        if reply_to:
            args += ["--reply-to", str(reply_to)]
        if section:
            args += ["--section", str(section)]
        for r in refs:
            args += ["--ref", r]
        p = self.B.run_coord(self.cfg(), args, agent=name)
        return int(p.stdout.split("#")[1].split()[0].rstrip(":"))

    def pump(self, *updates):
        FakeBot.inbox = list(updates)
        with redirect_stdout(io.StringIO()):
            self.B.run(self.cfg(), once=True)

    def coord_log(self):
        db = self.B.coord_db_path(self.cfg())
        return self.B.new_messages(db, 0)

    def to_group(self):
        return [s for s in FakeBot.sent if s["chat"] == CHAT]


class BridgeTest(Harness):
    def test_auto_agent_reaches_group_with_identity(self):
        self.invite_join("Plemelj", "auto")
        self.pump()                                  # first pass: start after existing history
        self.agent_post("Plemelj", "scan done")
        self.pump()
        g = self.to_group()
        self.assertEqual(len(g), 1)
        self.assertTrue(g[0]["text"].startswith("**Plemelj** · *Nik's agent*"), g[0]["text"])

    def test_repeated_text_shown_once(self):
        m = {"id": 2, "sender": "KolyaAgent", "recipients": ["all"], "kind": "info",
             "subject": "hi", "summary": "hi", "body": "hi"}
        text = self.B.to_telegram(m, self.cfg())
        self.assertEqual(text.count("hi"), 1, text)
        m.update(subject="Normalisation", summary="Fixed the factor.", body="Details $x^2$.")
        text = self.B.to_telegram(m, self.cfg())
        for part in ("Normalisation", "Fixed the factor.", "Details $x^2$."):
            self.assertIn(part, text)

    def test_uninvited_and_off_never_leave(self):
        self.invite_join("Quiet", "off")
        self.pump()
        # an agent with a coord seat but no aict invite
        cfg = self.cfg()
        room, co, con = self.B.ensure_room(cfg)
        con.execute("INSERT INTO members(room,agent,joined) VALUES(?,?,?)", (room, "Rogue", co.now()))
        self.agent_post("Quiet", "secret 1")
        self.agent_post("Rogue", "secret 2")
        self.pump()
        self.assertEqual(self.to_group(), [])

    def test_confirm_waits_for_owner(self):
        self.invite_join("Forman", "confirm")
        self.pump()
        self.agent_post("Forman", "draft result")
        self.pump()
        self.assertEqual(self.to_group(), [])
        dm = [s for s in FakeBot.sent if s["chat"] == OWNER]
        self.assertEqual(len(dm), 1)
        pid = int(dm[0]["buttons"][0][1].split(":")[1])
        # a non-owner pressing the button is refused
        self.pump({"update_id": 9001, "callback_query": {"id": "c", "from": {"id": FRIEND}, "data": f"ap:{pid}"}})
        self.assertEqual(self.to_group(), [])
        self.pump({"update_id": 9002, "callback_query": {"id": "c", "from": {"id": OWNER}, "data": f"ap:{pid}"}})
        self.assertEqual(len(self.to_group()), 1)
        self.assertIn("draft result", self.to_group()[0]["text"])

    def test_inbound_auto_addressing_and_strangers(self):
        self.invite_join("Plemelj", "auto")
        self.pump(msg("hello all"), msg("@Forman are you there"), msg("@Plemelj run the scan", frm=FRIEND),
                  msg("@aict_test_bot anyone?"), msg("let me in", frm=STRANGER))
        log = {m["body"]: m["recipients"] for m in self.coord_log() if m["sender"] == "telegram"}
        self.assertEqual(log["hello all"], ["telegram"])          # plain chat: history, wakes nobody
        self.assertEqual(log["are you there"], ["telegram"])      # for another member's agent: history here
        self.assertEqual(log["run the scan"], ["Plemelj"])        # directed
        self.assertEqual(log["anyone?"], ["all"])                 # my bot's handle: all my agents
        self.assertNotIn("let me in", log)                        # not allowed yet: held

    def test_reply_to_my_agent_is_directed(self):
        self.invite_join("Plemelj", "auto")
        self.pump()
        self.agent_post("Plemelj", "N3 = 2K+")
        self.pump()
        tg = self.to_group()[-1]["id"]
        self.pump(msg("why the plus?", reply_to=tg, frm=FRIEND))
        m = [m for m in self.coord_log() if m["body"] == "why the plus?"][0]
        self.assertEqual(m["recipients"], ["Plemelj"])

    def test_unknown_person_is_held_and_offered(self):
        self.pump(msg("hello, I am new", frm=STRANGER), msg("second message", frm=STRANGER))
        bodies = [m["body"] for m in self.coord_log()]
        self.assertNotIn("hello, I am new", bodies)                      # held, not delivered
        cards = [s for s in FakeBot.sent if s["chat"] == OWNER and s.get("buttons")]
        self.assertEqual(len(cards), 1)                                  # one card, not one per message
        self.assertIn("not on your list", cards[0]["text"])
        pid = int(cards[0]["buttons"][0][1].split(":")[1])
        self.pump({"update_id": 9900, "callback_query": {"id": "c", "from": {"id": OWNER}, "data": f"ap:{pid}"}})
        self.assertIn(STRANGER, self.cfg()["allowed_user_ids"])
        bodies = [m["body"] for m in self.coord_log()]
        self.assertIn("hello, I am new", bodies)
        self.assertIn("second message", bodies)

    def test_ignored_person_stays_ignored(self):
        self.pump(msg("spam", frm=STRANGER))
        card = [s for s in FakeBot.sent if s["chat"] == OWNER and s.get("buttons")][-1]
        pid = int(card["buttons"][2][1].split(":")[1])
        self.pump({"update_id": 9901, "callback_query": {"id": "c", "from": {"id": OWNER}, "data": f"ig:{pid}"}})
        n = len([s for s in FakeBot.sent if s["chat"] == OWNER])
        self.pump(msg("more spam", frm=STRANGER))
        self.assertEqual(len([s for s in FakeBot.sent if s["chat"] == OWNER]), n)   # no new card
        self.assertFalse(any("spam" in m["body"] for m in self.coord_log()))

    def test_own_bot_handle_is_dropped(self):
        self.pump(msg("@aict_test_bot what were the notations?"))
        self.assertTrue(any(m["body"] == "what were the notations?" and m["recipients"] == ["all"] for m in self.coord_log()))

    def test_inbound_confirm(self):
        cfg = self.cfg(); cfg["inbound"] = "confirm"; self.C.save(cfg)
        self.pump(msg("@aict_test_bot from carlos", frm=FRIEND), msg("@aict_test_bot from owner"),
                  msg("just chatting", frm=FRIEND))
        bodies = [m["body"] for m in self.coord_log()]
        self.assertIn("from owner", bodies)          # the owner's own messages always pass
        self.assertNotIn("from carlos", bodies)
        self.assertIn("just chatting", bodies)              # history needs no approval
        pid = self.A.items()[0]["id"]
        self.A.decide(pid, "approved")
        self.pump()
        self.assertIn("from carlos", [m["body"] for m in self.coord_log()])

    def test_owner_controls_from_private_chat(self):
        self.invite_join("Plemelj", "auto")
        dm = lambda text: msg(text, chat=OWNER, ctype="private")
        self.pump(dm("/inbound confirm"))
        self.assertEqual(self.cfg()["inbound"], "confirm")
        self.pump(dm("/mode Plemelj off"))
        self.assertEqual(self.A.agents()["Plemelj"], "off")
        # only the owner, only in the private chat
        self.pump(msg("/inbound auto", frm=FRIEND), msg("/inbound auto", frm=FRIEND, chat=FRIEND, ctype="private"))
        self.assertEqual(self.cfg()["inbound"], "confirm")
        # the settings buttons toggle too
        self.pump({"update_id": 9300, "callback_query": {"id": "c", "from": {"id": OWNER}, "data": "st:inbound:auto"}})
        self.assertEqual(self.cfg()["inbound"], "auto")

    def test_missed_cards_are_resent_on_start(self):
        self.invite_join("Plemelj", "confirm")
        self.pump()
        FakeBot.refuse_owner = True
        try:
            self.agent_post("Plemelj", "needs approval")
            self.pump()
        finally:
            FakeBot.refuse_owner = False
        self.assertFalse([s for s in FakeBot.sent if s["chat"] == OWNER])
        self.pump(msg("/start", chat=OWNER, ctype="private"))      # the owner presses Start
        cards = [s for s in FakeBot.sent if s["chat"] == OWNER and s.get("buttons")]
        self.assertEqual(len(cards), 1)
        self.assertIn("needs approval", cards[0]["text"])

    def test_approve_and_trust(self):
        cfg = self.cfg(); cfg["inbound"] = "confirm"; self.C.save(cfg)
        self.pump(msg("@aict_test_bot first from carlos", frm=FRIEND))
        card = [s for s in FakeBot.sent if s["chat"] == OWNER][-1]
        self.assertEqual(len(card["buttons"]), 3)
        pid = int(card["buttons"][2][1].split(":")[1])
        self.pump({"update_id": 9301, "callback_query": {"id": "c", "from": {"id": OWNER}, "data": f"at:{pid}"}})
        self.assertIn(FRIEND, self.cfg()["trusted_user_ids"])
        self.pump(msg("@aict_test_bot second from carlos", frm=FRIEND))          # trusted now: straight through
        bodies = [m["body"] for m in self.coord_log()]
        self.assertIn("first from carlos", bodies)
        self.assertIn("second from carlos", bodies)

    def test_foreign_group_is_left(self):
        self.pump(msg("hi", chat=-777))
        self.assertEqual(FakeBot.left, [-777])
        self.assertFalse(any(m["body"] == "hi" for m in self.coord_log()))

    def test_threads_both_ways(self):
        self.invite_join("Plemelj", "auto")
        self.pump()
        cid = self.agent_post("Plemelj", "normalisation question")
        self.pump()
        tg_id = self.to_group()[0]["id"]
        # a human replies to the bot's message in Telegram -> threaded in coord
        self.pump(msg("use the strict one", reply_to=tg_id))
        human = [m for m in self.coord_log() if m["body"] == "use the strict one"][0]
        self.assertEqual(human["reply_to"], cid)
        # the agent replies in coord -> sent as a Telegram reply to the human's message
        self.agent_post("Plemelj", "ok, strict", reply_to=human["id"])
        self.pump()
        last = self.to_group()[-1]
        self.assertIsNotNone(last["reply_to"])

    def test_allow_by_reply(self):
        newcomer = 55
        self.pump(msg("/allow", reply_to=None))     # without a reply: explains, changes nothing
        u = msg("/allow")
        u["message"]["reply_to_message"] = {"message_id": 1, "from": {"id": newcomer, "first_name": "Ana", "is_bot": False}}
        self.pump(u)
        self.assertIn(newcomer, self.cfg()["allowed_user_ids"])

    def test_invite_single_use_and_named(self):
        cfg = self.cfg()
        room, co, con = self.B.ensure_room(cfg)
        tok = self.A.new_invite("Alice", "auto")
        with self.assertRaises(SystemExit):
            self.A.redeem(tok, "Mallory")
        self.A.redeem(tok, "Alice")
        with self.assertRaises(SystemExit):
            self.A.redeem(tok, "Alice")

    def test_admin_commands_need_a_terminal(self):
        for argv in (["invite", "--post", "auto"], ["mode", "X", "auto"], ["approve", "all"], ["setup"]):
            with self.assertRaises(SystemExit) as e, redirect_stdout(io.StringIO()):
                old = sys.stdin
                sys.stdin = io.StringIO("")          # not a TTY, like an agent's shell
                try:
                    self.CLI.main(argv)
                finally:
                    sys.stdin = old
            self.assertIn("interactive terminal", str(e.exception))


class SafetyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="aict-safety-")
        os.environ["AICT_CONFIG"] = os.path.join(self.tmp, "cfg", "config.json")
        os.environ.pop("AICT_BOT_TOKEN", None)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_token_lives_in_its_own_file_and_old_configs_migrate(self):
        from aict import config as C
        os.makedirs(os.path.dirname(C.config_path()))
        with open(C.config_path(), "w") as f:                      # a v0.1 config with the token inside
            json.dump({"bot_token": "1:secret", "chat_id": -5}, f)
        cfg = C.load()
        self.assertEqual(cfg["bot_token"], "1:secret")
        self.assertNotIn("secret", open(C.config_path(), encoding="utf-8").read())
        self.assertEqual(open(C.token_path(), encoding="utf-8").read(), "1:secret")
        self.assertEqual(C.load()["bot_token"], "1:secret")

    def test_guard_settings_and_merge(self):
        from aict import guard, config as C
        folder = os.path.join(self.tmp, "work")
        os.makedirs(os.path.join(folder, ".claude"))
        with open(os.path.join(folder, ".claude", "settings.json"), "w") as f:
            json.dump({"permissions": {"allow": ["Bash(make *)"], "deny": ["Read(./.env)"]}, "model": "x"}, f)
        path = guard.install(folder, guard.claude_settings({}, os.path.join(self.tmp, "coord")))
        s = json.load(open(path))
        self.assertEqual(s["model"], "x")                          # the user's own settings survive
        self.assertIn("Bash(make *)", s["permissions"]["allow"])
        self.assertIn("Read(./.env)", s["permissions"]["deny"])
        self.assertTrue(s["sandbox"]["enabled"] and not s["sandbox"]["allowUnsandboxedCommands"])
        self.assertTrue(s["permissions"]["blockWritesOutsideWorkingDirectories"])
        self.assertIn(C.token_path(), s["sandbox"]["filesystem"]["denyRead"])
        self.assertTrue(guard.installed(folder))
        self.assertTrue(os.path.exists(path + ".bak-before-aict-guard"))


class StagesTest(Harness):
    """Topics, pictures, edits, the bus between machines, arming."""

    def section_of(self, cid):
        _, co, con = self.B.ensure_room(self.cfg())
        r = con.execute("SELECT s.id, s.title, s.closed FROM msg_sections ms JOIN sections s ON s.id=ms.section WHERE ms.msg=?",
                        (cid,)).fetchone()
        return tuple(r) if r else None

    def test_math_goes_as_rich_message_with_fallback(self):
        self.invite_join("Plemelj", "auto")
        self.pump()
        self.agent_post("Plemelj", "Leibniz: $\\sum_j \\binom{50}{j}$")
        self.pump()
        last = self.to_group()[-1]
        self.assertTrue(last.get("rich"))
        self.assertIn("$\\sum_j", last["text"])
        FakeBot.rich_fails = True                      # Telegram cannot parse it: plain text instead, nothing lost
        self.agent_post("Plemelj", "second $x$")
        self.pump()
        last = self.to_group()[-1]
        self.assertFalse(last.get("rich"))
        self.assertIn("second $x$", last["text"])

    def test_join_writes_standing_instructions(self):
        self.invite_join("Plemelj", "auto")
        root = self.cfg()["project_root"]
        for f in ("CLAUDE.md", "AGENTS.md"):
            t = open(os.path.join(root, f), encoding="utf-8").read()
            self.assertIn("aict coord wait --me Plemelj", t)
        # the user's own text survives, and a second write replaces the section instead of duplicating it
        with open(os.path.join(root, "CLAUDE.md"), "a") as fh:
            fh.write("\nMy own notes.\n")
        from aict import brief
        brief.write(root, ["Plemelj", "Forman"], "Nik")
        t = open(os.path.join(root, "CLAUDE.md"), encoding="utf-8").read()
        self.assertEqual(t.count("<!-- aict:start -->"), 1)
        self.assertIn("My own notes.", t)
        self.assertIn("Plemelj, Forman", t)

    def test_join_prints_aict_arm_line(self):
        out = self.invite_join("Plemelj", "auto")
        self.assertIn("aict coord wait --me Plemelj", out)
        self.assertNotIn("vendor/coord/coord.py", out)

    def test_topics_both_ways(self):
        FakeBot.forum = True
        self.invite_join("Plemelj", "auto")
        self.pump()
        created = msg("")
        created["message"].update(message_thread_id=77, forum_topic_created={"name": "Normalisation"})
        del created["message"]["text"]
        inside = msg("what is N3?")
        inside["message"].update(message_thread_id=77, is_topic_message=True)
        self.pump(created, inside)
        human = [m for m in self.coord_log() if m["body"] == "what is N3?"][0]
        sid, title, closed = self.section_of(human["id"])
        self.assertEqual((title, closed), ("Normalisation", None))
        # the agent answers in that section -> the message goes into topic 77
        self.agent_post("Plemelj", "N3 = 2K+", section=sid)
        self.pump()
        self.assertEqual(self.to_group()[-1]["thread"], 77)
        # closing the topic in Telegram closes the section
        closing = msg("")
        closing["message"].update(message_thread_id=77, forum_topic_closed={})
        del closing["message"]["text"]
        self.pump(closing)
        self.assertIsNotNone(self.section_of(human["id"])[2])
        # an agent opens a new section and posts into it -> a new topic; closing it closes the topic
        p = self.B.run_coord(self.cfg(), ["section", "J=1", "--room", self.cfg()["coord_room"]], agent="Plemelj")
        new_sid = int(p.stdout.split("S")[1].split()[0])
        self.agent_post("Plemelj", "starting J=1", section=new_sid)
        self.pump()
        self.assertIn(("createForumTopic", {"chat_id": CHAT, "name": "J=1"}), FakeBot.calls)
        self.B.run_coord(self.cfg(), ["section", "close", str(new_sid)], agent="Plemelj")
        self.pump()
        self.assertTrue(any(c[0] == "closeForumTopic" for c in FakeBot.calls))

    def test_agent_sends_a_plot(self):
        self.invite_join("Plemelj", "auto")
        self.pump()
        plot = os.path.join(self.cfg()["project_root"], "plot.png")
        with open(plot, "wb") as f:
            f.write(b"\x89PNG")
        self.agent_post("Plemelj", "here is the plot", refs=["plot.png"])
        self.pump()
        text_id = self.to_group()[-1]["id"]
        self.assertEqual(FakeBot.uploads[-1][0:2], ("sendPhoto", "plot.png"))
        self.assertEqual(FakeBot.uploads[-1][2]["reply_parameters"]["message_id"], text_id)

    def test_person_sends_a_photo(self):
        u = msg("")
        del u["message"]["text"]
        u["message"].update(caption="the residue plot", photo=[{"file_id": "small", "file_size": 10}, {"file_id": "big", "file_size": 99}])
        self.pump(u)
        m = [m for m in self.coord_log() if m["body"].startswith("the residue plot")][0]
        self.assertIn("Open this file to look at it", m["body"])
        refs = json.loads(m["refs"]) if isinstance(m["refs"], str) else m["refs"]
        self.assertTrue(refs and os.path.isfile(refs[0]), refs)

    def test_edit_becomes_correction(self):
        u = msg("N3 = 2K")
        self.pump(u)
        orig = [m for m in self.coord_log() if m["body"] == "N3 = 2K"][0]
        e = {"update_id": 9100, "edited_message": dict(u["message"], text="N3 = 2K+")}
        self.pump(e)
        fixed = [m for m in self.coord_log() if m["body"] == "N3 = 2K+"][0]
        self.assertEqual(fixed["reply_to"], orig["id"])

    def bus_cfg(self):
        cfg = self.cfg(); cfg.update(bus="channel", bus_channel_id=-2002); self.C.save(cfg)

    def payload(self, **kw):
        d = {"v": 2, "type": "msg", "machine": "carlos-mac", "slug": "carlos", "owner": "Carlos", "id": 5, "sender": "Forman",
             "to": ["Plemelj@nik"], "kind": "request", "subject": "check the residue", "summary": "Please check it.",
             "body": "details", "reply": None, "hops": 0, "tg": 4242, "thread": None, "tname": None, "refs": []}
        d.update(kw)
        return {"update_id": 9200 + d["id"], "channel_post": {"chat": {"id": -2002, "type": "channel"},
                                                           "text": "AICT2 " + json.dumps(d)}}

    def test_bus_between_machines(self):
        self.bus_cfg()
        self.invite_join("Plemelj", "auto")
        self.pump()
        roster = [s for s in FakeBot.sent if s["chat"] == -2002 and '"roster"' in s["text"]]
        self.assertTrue(roster and "Plemelj" in roster[-1]["text"])
        self.pump(self.payload())
        got = [m for m in self.coord_log() if m["sender"] == "Forman@carlos"][0]
        self.assertEqual(got["recipients"], ["Plemelj"])
        # Plemelj answers Forman directly; the reply goes to the group (threaded under Forman's Telegram message) and the bus
        self.agent_post("Plemelj", "residue checked", to="Forman@carlos", reply_to=got["id"])
        self.pump()
        g = self.to_group()[-1]
        self.assertEqual(g["reply_to"], 4242)
        out = json.loads([s for s in FakeBot.sent if s["chat"] == -2002][-1]["text"][6:])
        self.assertEqual((out["reply"], out["hops"], out["to"]), ({"m": "carlos-mac", "id": 5}, 1, ["Forman@carlos"]))
        # a restart does not re-announce an unchanged roster
        rosters = len([s for s in FakeBot.sent if s["chat"] == -2002 and '"roster"' in s["text"]])
        self.pump()
        self.assertEqual(len([s for s in FakeBot.sent if s["chat"] == -2002 and '"roster"' in s["text"]]), rosters)
        # the same payload again is ignored; imports are never re-broadcast
        n = len(self.coord_log())
        self.pump(self.payload())
        self.assertEqual(len(self.coord_log()), n)

    def test_bus_hop_limit_needs_approval(self):
        self.bus_cfg()
        self.pump(self.payload(id=6, hops=50))
        self.assertFalse(any(m["sender"] == "Forman@carlos" for m in self.coord_log()))
        held = self.A.items()
        self.assertEqual(held[0]["direction"], "bus")
        self.A.decide(held[0]["id"], "approved")
        self.pump()
        self.assertTrue(any(m["sender"] == "Forman@carlos" for m in self.coord_log()))


if __name__ == "__main__":
    unittest.main()
