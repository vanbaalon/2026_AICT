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
    inbox, sent, left, answered, next_id = [], [], [], [], 1000

    def __init__(self, token):
        pass

    def me(self):
        return {"username": "aict_test_bot", "id": 1, "can_read_all_group_messages": True}

    def updates(self, offset=None, timeout=0):
        out, FakeBot.inbox = FakeBot.inbox, []
        return out

    def send(self, chat_id, text, reply_to=None, buttons=None):
        FakeBot.next_id += 1
        FakeBot.sent.append({"chat": chat_id, "text": text, "reply_to": reply_to, "buttons": buttons, "id": FakeBot.next_id})
        return {"message_id": FakeBot.next_id}

    def answer(self, cid, text=""):
        FakeBot.answered.append(text)

    def edit(self, chat, mid, text):
        pass

    def leave(self, chat):
        FakeBot.left.append(chat)

    def call(self, method, **kw):
        return True


_uid = [0]


def msg(text, frm=OWNER, chat=CHAT, reply_to=None, ctype="supergroup"):
    _uid[0] += 1
    m = {"message_id": 500 + _uid[0], "chat": {"id": chat, "type": ctype, "title": "t"},
         "from": {"id": frm, "first_name": {OWNER: "Nik", FRIEND: "Carlos"}.get(frm, "X"), "is_bot": False}, "text": text}
    if reply_to:
        m["reply_to_message"] = {"message_id": reply_to, "from": {"id": 1, "is_bot": True}}
    return {"update_id": _uid[0], "message": m}


class BridgeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="aict-test-")
        os.environ.update(AICT_CONFIG=os.path.join(self.tmp, "cfg", "config.json"),
                          COORD_DATA_DIR=os.path.join(self.tmp, "coord"), COORD_PROJECT="testproj")
        os.environ.pop("AICT_BOT_TOKEN", None)
        from aict import access, bridge, cli, config
        self.A, self.B, self.CLI, self.C = access, bridge, cli, config
        bridge.Bot = FakeBot
        FakeBot.inbox, FakeBot.sent, FakeBot.left, FakeBot.answered = [], [], [], []
        cfg = config.load()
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
        code = f"{self.A.new_invite(name, mode)}+{co.new_invite(con, room, name)}"
        with redirect_stdout(io.StringIO()) as out:
            self.CLI.main(["join", code, "--me", name])
        return out.getvalue()

    def agent_post(self, name, subject, to="all", reply_to=None):
        args = ["post", "--to", to, "--subject", subject, "--summary", "s.", "--body", "b", "--room", self.cfg()["coord_room"]]
        if reply_to:
            args += ["--reply-to", str(reply_to)]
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

    # tests
    def test_auto_agent_reaches_group_with_identity(self):
        self.invite_join("Plemelj", "auto")
        self.pump()                                  # first pass: start after existing history
        self.agent_post("Plemelj", "scan done")
        self.pump()
        g = self.to_group()
        self.assertEqual(len(g), 1)
        self.assertTrue(g[0]["text"].startswith("🤖 Plemelj · Nik's agent"), g[0]["text"])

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
        self.pump(msg("hello all"), msg("@Nobody are you there"), msg("@Plemelj run the scan", frm=FRIEND),
                  msg("let me in", frm=STRANGER))
        log = self.coord_log()
        mine = [m for m in log if m["sender"] == "telegram"]
        self.assertEqual([m["recipients"] for m in mine], [["all"], ["Plemelj"]])
        self.assertFalse(any("let me in" in m["body"] for m in log))
        self.assertTrue(any("not delivered" in s["text"] for s in self.to_group()))   # @Nobody: sender is told

    def test_inbound_confirm(self):
        cfg = self.cfg(); cfg["inbound"] = "confirm"; self.C.save(cfg)
        self.pump(msg("from carlos", frm=FRIEND), msg("from owner"))
        bodies = [m["body"] for m in self.coord_log()]
        self.assertIn("from owner", bodies)          # the owner's own messages always pass
        self.assertNotIn("from carlos", bodies)
        pid = self.A.items()[0]["id"]
        self.A.decide(pid, "approved")
        self.pump()
        self.assertIn("from carlos", [m["body"] for m in self.coord_log()])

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


if __name__ == "__main__":
    unittest.main()
